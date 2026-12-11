#!/usr/bin/env python3
"""
Aether-Guard AI SRE Agent — Phase 3

Architecture:
  - Background polling loop: GET /alerts?unprocessed_only=true from listener
  - For each pending alert: build context prompt → call Claude → validate JSON
  - POST /alerts/{id}/ack back to listener with analysis result
  - Write analysis to JSONL file (feeds Phase 4 post-mortem generation)
  - FastAPI interface for health, history, and manual trigger

Environment variables (all have defaults except ANTHROPIC_API_KEY):
  ANTHROPIC_API_KEY    required  Claude API key
  LISTENER_URL         http://listener:8081
  CLAUDE_MODEL         claude-3-5-sonnet-20241022
  POLL_INTERVAL        10   (seconds between listener polls)
  CONFIDENCE_THRESHOLD 0.60 (below this → override action to IGNORE)
  ANALYSIS_LOG_PATH    /app/data/analyses.jsonl
  DRY_RUN              false (set true to skip ACK + skip file write)
"""

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import anthropic
import httpx
from fastapi import FastAPI, HTTPException, BackgroundTasks
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.responses import Response

from prompt import SYSTEM_PROMPT, build_user_prompt
from postmortem import generate as generate_postmortem, save as save_postmortem
from remediation import execute_action
from incident_report import build_report
from incident_storage import get_storage
import metrics
import enrichment
import escalation
import platform_alerts
import fallbacks
import tracing  # OpenTelemetry setup
from opentelemetry import trace
from llm_provider import create_llm_provider, get_provider_info, validate_provider_config, LLMProvider

# ─────────────────────────────────────────────────────────────────────────────
# Pydantic response models (used by FastAPI for Swagger schema generation)
# ─────────────────────────────────────────────────────────────────────────────

class HealthResponse(BaseModel):
    status: str = Field(..., examples=["ok"])
    service: str = Field(..., examples=["aether-guard/agent"])
    version: str = Field(..., examples=["1.1.0"])
    model: str = Field(..., examples=["claude-sonnet-4-5-20250929"])
    listener_url: str = Field(..., examples=["http://listener:8081"])
    poll_interval_s: int = Field(..., examples=[10])
    dry_run: bool = Field(..., examples=[False])
    api_key_set: bool = Field(..., examples=[True])
    analyses_total: int = Field(..., examples=[42])
    polls: int = Field(..., examples=[100])
    alerts_processed: int = Field(..., examples=[7])
    api_errors: int = Field(..., examples=[0])
    started_at: str = Field(..., examples=["2026-04-02T08:00:00+00:00"])


class StatsResponse(BaseModel):
    polls: int = Field(..., examples=[100])
    alerts_processed: int = Field(..., examples=[7])
    api_errors: int = Field(..., examples=[0])
    started_at: str = Field(..., examples=["2026-04-02T08:00:00+00:00"])
    analyses_total: int = Field(..., examples=[7])


class PostmortemFile(BaseModel):
    filename: str = Field(..., examples=["20260402-100045-sloerrorbud-abc12345.md"])
    path: str = Field(..., examples=["/app/data/postmortems/20260402-100045-sloerrorbud-abc12345.md"])
    size_bytes: int = Field(..., examples=[4096])
    created_at: str = Field(..., examples=["2026-04-02T10:00:45+00:00"])


class PostmortemListResponse(BaseModel):
    postmortems: list[PostmortemFile]
    total: int = Field(..., examples=[3])


class PostmortemContentResponse(BaseModel):
    filename: str | None = Field(None, examples=["20260402-100045-sloerrorbud-abc12345.md"])
    path: str | None = Field(None, examples=["/app/data/postmortems/20260402-100045-sloerrorbud-abc12345.md"])
    content: str = Field(..., description="Full Markdown content of the post-mortem document.")


class AckRequest(BaseModel):
    analysis: str = Field(..., examples=["Error ratio reached 97% driven by chaos/error endpoint."])
    action: str = Field(..., examples=["RESTART"])
    confidence: float = Field(..., ge=0.0, le=1.0, examples=[0.92])


class IncidentReportResponse(BaseModel):
    incident_id: str = Field(..., examples=["abc123def456"])
    detected_at: str = Field(..., examples=["2026-07-07T10:23:45+00:00"])
    resolved_at: str = Field(..., examples=["2026-07-07T10:25:18+00:00"])
    duration_ms: int = Field(..., examples=[93000])
    trigger: str = Field(..., examples=["SLOErrorBudgetBurnCritical"])
    matched_pattern: str = Field(..., examples=["rule:oom_kill"])
    confidence: float = Field(..., examples=[0.95])
    action_taken: str = Field(..., examples=["RESTART"])
    outcome: str = Field(..., examples=["auto_resolved"])
    severity: str = Field(..., examples=["critical"])
    rca_method: str = Field("unknown", examples=["rag-investigation"])
    fallback_count: int = Field(0, examples=[0])


class IncidentListResponse(BaseModel):
    incidents: list[IncidentReportResponse]
    total: int = Field(..., examples=[42])


class OverrideRequest(BaseModel):
    override_status: str = Field(..., examples=["manual_reversal"], description="manual_reversal | manual_escalation")
    override_reason: str = Field(..., examples=["Agent restarted the wrong pod, manually rolled back"], description="Human explanation for the override")
    override_by: str = Field(default="api:unknown", examples=["api:sre_username", "slack:U12345"], description="Source:identifier tracking who triggered the override")


class AlertmanagerWebhookPayload(BaseModel):
    """Alertmanager webhook payload schema (Priority 3 — direct webhook integration)"""
    receiver: str = Field(default="", examples=["aether-guard"])
    status: str = Field(..., examples=["firing", "resolved"])
    alerts: list[dict[str, Any]] = Field(..., description="Array of alerts from Alertmanager")
    groupLabels: dict[str, str] = Field(default_factory=dict)
    commonLabels: dict[str, str] = Field(default_factory=dict)
    commonAnnotations: dict[str, str] = Field(default_factory=dict)
    externalURL: str = Field(default="", examples=["http://alertmanager:9093"])
    version: str = Field(default="4")
    groupKey: str = Field(default="")


# ─────────────────────────────────────────────────────────────────────────────
# Logging (must be before V2 imports)
# ─────────────────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s — %(message)s",
)
log = logging.getLogger("aether-guard.agent")

# ─────────────────────────────────────────────────────────────────────────────
# OpenTelemetry Tracing
# ─────────────────────────────────────────────────────────────────────────────
tracer = tracing.init_tracing()
tracing.instrument_httpx()  # Auto-instrument httpx for Listener/Prometheus calls
log.info("Distributed tracing initialized (Tempo backend)")

# ─────────────────────────────────────────────────────────────────────────────
# V2 Architecture: Load hybrid RCA components
# ─────────────────────────────────────────────────────────────────────────────
V2_ENABLED = False
_rule_engine = None
_incident_recorder = None

try:
    from rules import RuleEngine
    from policy import auto_rollback_decision, check_policy
    from verification import VerificationEngine
    V2_ENABLED = True
    _rule_engine = RuleEngine()
    log.info("✨ V2 components loaded: Hybrid RCA + Policy + Verification + Replay")
except ImportError as e:
    # V1 mode means no rule engine AND no policy gate — never let that be silent.
    fallbacks.record_fallback("v2_hybrid", "v1_llm_only", e,
                              detail="V2 components (rules/policy/verification) failed to import")

# ─────────────────────────────────────────────────────────────────────────────
# Configuration
# ─────────────────────────────────────────────────────────────────────────────
# LLM Provider configuration (supports Anthropic and OpenAI)
LLM_PROVIDER         = os.getenv("LLM_PROVIDER", "anthropic")
ANTHROPIC_API_KEY    = os.getenv("ANTHROPIC_API_KEY", "")
OPENAI_API_KEY       = os.getenv("OPENAI_API_KEY", "")
CLAUDE_MODEL         = os.getenv("CLAUDE_MODEL",         "claude-sonnet-4-5-20250929")
OPENAI_MODEL         = os.getenv("OPENAI_MODEL",         "gpt-4-turbo-2024-04-09")

LISTENER_URL         = os.getenv("LISTENER_URL",         "http://listener:8081")
POLL_INTERVAL        = int(os.getenv("POLL_INTERVAL",    "10"))
CONFIDENCE_THRESHOLD = float(os.getenv("CONFIDENCE_THRESHOLD", "0.60"))
ANALYSIS_LOG_PATH    = Path(os.getenv("ANALYSIS_LOG_PATH", "/app/data/analyses.jsonl"))
POSTMORTEM_DIR       = Path(os.getenv("POSTMORTEM_DIR",    "/app/data/postmortems"))
DRY_RUN              = os.getenv("DRY_RUN", "false").lower() == "true"

VALID_ACTIONS = {"RESTART", "SCALE", "ROLLBACK", "IGNORE"}

# Label value carried by alerts about the agent itself (infra/prometheus/rules).
SELF_ALERT_COMPONENT = "aether-guard-agent"

# Provider API errors retried by the single-call path. Before, only Anthropic's
# were caught, so with LLM_PROVIDER=openai an API error escaped analyze_alert
# instead of being retried and degrading to the safe IGNORE record.
import llm_provider as _llm_provider_mod  # noqa: E402

_RATE_LIMIT_ERRORS: tuple[type[BaseException], ...] = tuple(
    m.RateLimitError for m in (anthropic, _llm_provider_mod.openai) if m is not None
)
_PROVIDER_API_ERRORS: tuple[type[BaseException], ...] = tuple(
    m.APIError for m in (anthropic, _llm_provider_mod.openai) if m is not None
)
# Rejected credentials (401/403): retrying cannot succeed, so fail fast.
_AUTH_ERRORS: tuple[type[BaseException], ...] = tuple(
    cls for m in (anthropic, _llm_provider_mod.openai) if m is not None
    for cls in (m.AuthenticationError, m.PermissionDeniedError)
)

# ─────────────────────────────────────────────────────────────────────────────
# State
# ─────────────────────────────────────────────────────────────────────────────
analyses: list[dict[str, Any]] = []   # in-memory history (Phase 4 reads this)

# Priority 3: Webhook deduplication cache
# Maps fingerprint -> timestamp of last processing (for 5min dedup window)
# LIMITATION: In-memory cache resets on agent restart. This is acceptable for single-instance
# deployments. For multi-instance setups, consider migrating to Redis with TTL or using
# Postgres incident_id lookup with DISTINCT ON fingerprint + recent timestamp filter.
_webhook_dedup_cache: dict[str, datetime] = {}
_webhook_stats = {
    "webhooks_received": 0,
    "alerts_from_webhook": 0,
    "alerts_deduplicated": 0,
    "resolved_alerts_received": 0,
}

_stats = {
    "polls":           0,
    "alerts_processed": 0,
    "api_errors":      0,
    "started_at":      datetime.now(timezone.utc).isoformat(),
}

# ─────────────────────────────────────────────────────────────────────────────
# LLM Provider  (lazy init after startup validation)
# ─────────────────────────────────────────────────────────────────────────────
_llm_provider: LLMProvider | None = None


def get_llm_provider() -> LLMProvider:
    """Get or create the LLM provider instance (Anthropic or OpenAI)."""
    global _llm_provider
    if _llm_provider is None:
        # Validate configuration before creating provider
        is_valid, error_msg = validate_provider_config()
        if not is_valid:
            raise RuntimeError(error_msg)

        _llm_provider = create_llm_provider()
        provider_info = get_provider_info()
        log.info(
            f"LLM provider initialized: {provider_info['provider']} "
            f"(model: {provider_info['model']})"
        )
    return _llm_provider


# ─────────────────────────────────────────────────────────────────────────────
# LLM interaction (works with both Anthropic and OpenAI)
# ─────────────────────────────────────────────────────────────────────────────

async def call_llm(user_prompt: str, attempt: int = 1) -> dict[str, Any]:
    """
    Call the LLM API (Anthropic or OpenAI) and return the parsed JSON analysis.

    Retry strategy:
      Attempt 1: normal call
      Attempt 2: add explicit "return ONLY JSON" reminder (handles minor hallucinations)
      Attempt 3: raise → alert will be skipped this poll cycle

    Returns a validated dict matching the agent output schema.
    """
    provider = get_llm_provider()
    provider_info = get_provider_info()

    # For attempt 2, add JSON priming to the user prompt
    final_user_prompt = user_prompt
    if attempt == 2:
        final_user_prompt = user_prompt + "\n\nReturn ONLY the JSON object, starting with {. No other text."

    log.info("Calling %s  model=%s  attempt=%d",
             provider_info['provider'],
             provider_info['model'],
             attempt)
    t0 = time.monotonic()

    # Call the LLM provider (works for both Anthropic and OpenAI)
    raw_text = await provider.generate(
        system=SYSTEM_PROMPT,
        user=final_user_prompt,
        max_tokens=1024,
    )

    elapsed = time.monotonic() - t0
    log.info(
        "%s responded  elapsed=%.2fs",
        provider_info['provider'].capitalize(),
        elapsed,
    )

    return _parse_and_validate(raw_text)


class LLMAnswer(BaseModel):
    """
    The exact top-level schema of an LLM RCA answer (see prompt.SYSTEM_PROMPT).

    extra="forbid": an unknown key (e.g. a model-invented "verification" or
    "policy_blocked") is a rejected answer, never data that flows on into the
    analysis dict, where downstream code might read it. Value checks (action
    allowlist, root_cause contract, confidence gate) stay in _parse_and_validate.
    """
    model_config = ConfigDict(extra="forbid")

    # Fields that drive decisions or get string-concatenated are typed;
    # free-text fields keep their historical loose typing (models sometimes
    # return recommended_followup as a list, which existing records contain).
    analysis: Any
    root_cause: str
    confidence: Any          # numeric check below (keeps int → float, as before)
    action: str
    reasoning: str
    slo_impact: Any = None
    recommended_followup: Any = None


class ToolLoopAnswer(LLMAnswer):
    """Tool-loop final answer: the standard schema plus the evidence it relies on."""
    evidence_ids: list[str | int] = []


def _parse_and_validate(raw: str, schema: type[LLMAnswer] = LLMAnswer) -> dict[str, Any]:
    """
    Parse an LLM response as JSON and validate it against `schema` (strict:
    unknown top-level keys are rejected). Raises ValueError with a descriptive
    message on any failure; callers count that as a validation_error fallback
    and never act on a rejected answer.
    """
    # Strip markdown fences if present (defensive)
    if "```" in raw:
        lines = raw.splitlines()
        raw = "\n".join(
            line for line in lines
            if not line.strip().startswith("```")
        )

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Response is not valid JSON: {exc}\n---\n{raw[:500]}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"Response must be a JSON object, got {type(data).__name__}")

    required = ["analysis", "root_cause", "confidence", "action", "reasoning"]
    missing = [k for k in required if k not in data]
    if missing:
        raise ValueError(f"Response missing required fields: {missing}")

    allowed = set(schema.model_fields)
    unknown = sorted(k for k in data if k not in allowed)
    if unknown:
        raise ValueError(f"Response has unknown top-level fields: {unknown}")
    try:
        data = schema.model_validate(data).model_dump(exclude_unset=True)
    except ValidationError as exc:
        raise ValueError(f"Response failed schema validation: {exc}") from exc

    if not isinstance(data["confidence"], (int, float)):
        raise ValueError(f"confidence must be numeric, got {type(data['confidence'])}")
    data["confidence"] = float(data["confidence"])

    if data["action"] not in VALID_ACTIONS:
        raise ValueError(
            f"action must be one of {VALID_ACTIONS}, got {data['action']!r}"
        )

    # Normalize + validate root_cause against the policy vocabulary so the
    # policy engine (which calls RootCauseCategory(root_cause)) never receives
    # free-text prose. This closes the prompt↔policy contract gap: the prompt
    # asks for a category token, and here we enforce it. Anything unrecognized
    # (or genuine prose from an older/looser model) degrades to "unknown",
    # which the policy matrix only ever pairs with IGNORE — fail-safe, never a
    # fabricated action. The original text is preserved for the post-mortem.
    try:
        from policy import RootCauseCategory
        valid_causes = {c.value for c in RootCauseCategory}
    except Exception as exc:
        # V1 mode (no policy layer) — the root_cause contract cannot be enforced.
        fallbacks.record_fallback("root_cause_contract", "unenforced", exc)
        valid_causes = set()
    if valid_causes:
        normalized = str(data["root_cause"]).strip().lower().replace(" ", "_")
        if normalized not in valid_causes:
            log.warning(
                "root_cause %r is not a known category — normalizing to 'unknown'",
                data["root_cause"],
            )
            data["root_cause_detail"] = data["root_cause"]  # keep prose for the post-mortem
            data["root_cause"] = "unknown"
        else:
            data["root_cause"] = normalized

    # Safety gate: low confidence → force IGNORE regardless of model output
    if data["confidence"] < CONFIDENCE_THRESHOLD and data["action"] != "IGNORE":
        log.warning(
            "Confidence %.2f below threshold %.2f — overriding action %s → IGNORE",
            data["confidence"], CONFIDENCE_THRESHOLD, data["action"],
        )
        data["action"] = "IGNORE"
        data["reasoning"] += (
            f"  [Agent override: confidence {data['confidence']:.2f} < "
            f"threshold {CONFIDENCE_THRESHOLD:.2f} — action downgraded to IGNORE]"
        )

    return data


async def analyze_alert(alert: dict) -> dict[str, Any]:
    """
    Run the RCA pipeline and attach every fallback that happened along the way
    (`investigation_fallbacks`), so the analysis and its incident report say
    which path actually produced the result and what degraded.
    """
    with fallbacks.collect() as degraded:
        analysis = await _analyze_alert_inner(alert)
    analysis["investigation_fallbacks"] = degraded
    return analysis


async def _analyze_alert_inner(alert: dict) -> dict[str, Any]:
    """
    V2 Hybrid RCA pipeline for a single alert:
      1. Try rule-based triage first (fast, deterministic)
      2. If no rule matches or confidence <0.85 → LLM analysis
      3. Assemble enriched analysis record

    V1 compatibility: Falls back to pure LLM if V2 components not available.

    Priority 5: Creates child spans for RCA analysis within the trace started by Listener.
    """
    alert_id   = alert["id"]
    alertname  = alert.get("labels", {}).get("alertname", "unknown")
    trace_id_hex = alert.get("trace_id")  # W3C trace ID from Listener

    log.info("Analyzing alert  id=%s  alertname=%s", alert_id, alertname)

    # Alerts ABOUT the agent (e.g. AetherGuardInvestigationFallback) must never be
    # diagnosed or remediated BY the agent: RCA on them could pick an action
    # against the monitored service. Alertmanager routes them elsewhere; this is
    # the second line of defence if a config still sends them here.
    if alert.get("labels", {}).get("component") == SELF_ALERT_COMPONENT:
        log.warning("Alert %s (%s) is about the agent itself — not analysing it", alert_id, alertname)
        return {
            "analysis": "Alert concerns the Aether-Guard agent itself; it is not analysed or remediated by the agent.",
            "root_cause": "unknown",
            "confidence": 0.0,
            "action": "IGNORE",
            "reasoning": "Self-monitoring alert — handled by humans, never by automated remediation.",
            "slo_impact": "n/a",
            "recommended_followup": "Check aether_guard_investigation_fallback_total and the agent's ERROR logs.",
            "alert_id": alert_id,
            "alertname": alertname,
            "alert_status": alert.get("status"),
            "alert_labels": alert.get("labels", {}),
            "analyzed_at": datetime.now(timezone.utc).isoformat(),
            "model": CLAUDE_MODEL,
            "dry_run": DRY_RUN,
            "rca_method": "self-alert-skipped",
            "v2_enabled": V2_ENABLED,
        }

    # Priority 5: Link to trace started by Listener (or create new root span if missing)
    # Extract trace context from alert's trace_id
    parent_context = None
    if trace_id_hex:
        try:
            # Create a new context with the same trace ID (links this span to Listener's trace)
            parent_context = trace.set_span_in_context(
                trace.NonRecordingSpan(
                    tracing.create_span_context_from_trace_id(trace_id_hex) or trace.INVALID_SPAN_CONTEXT
                )
            )
        except Exception as exc:
            log.warning(
                "Failed to extract trace context from trace_id '%s': %s - creating new root span",
                trace_id_hex, exc
            )

    # Create parent span for RCA analysis
    with tracer.start_as_current_span(
        f"rca_analysis:{alertname}",
        context=parent_context,
        kind=trace.SpanKind.INTERNAL,
    ) as rca_span:
        rca_span.set_attribute("alert.id", alert_id)
        rca_span.set_attribute("alert.name", alertname)
        rca_span.set_attribute("v2.enabled", V2_ENABLED)

        raw_analysis: dict[str, Any] | None = None
        rca_method = "unknown"

        # ────────────────────────────────────────────────────────────────────────
        # V2: Try rule-based triage first
        # ────────────────────────────────────────────────────────────────────────
        if V2_ENABLED and _rule_engine:
            try:
                with tracer.start_as_current_span("rule_engine_check") as rule_span:
                    metrics = alert.get("metrics_snapshot", {})
                    logs = alert.get("log_tail", [])

                    rule_match = await _rule_engine.analyze(alert, metrics, logs)

                    if rule_match and rule_match.confidence >= 0.85:
                        rule_span.set_attribute("rule.matched", rule_match.rule_name)
                        rule_span.set_attribute("rule.confidence", rule_match.confidence)
                        log.info(
                            "✓ Rule matched: %s (confidence %.2f) → %s",
                            rule_match.rule_name,
                            rule_match.confidence,
                            rule_match.recommended_action,
                        )
                        raw_analysis = {
                            "analysis": f"Pattern matched: {rule_match.rule_name}",
                            "root_cause": rule_match.root_cause.value,
                            "confidence": rule_match.confidence,
                            "action": rule_match.recommended_action,
                            "reasoning": rule_match.reasoning,
                            "slo_impact": alert.get("annotations", {}).get("description", ""),
                            "recommended_followup": "Monitor metrics post-remediation",
                            "evidence": rule_match.evidence,
                            "rule_name": rule_match.rule_name,
                        }
                        rca_method = "rule-based"
                    elif rule_match:
                        log.info(
                            "⚠ Rule matched but confidence %.2f < 0.85: %s — escalating to LLM",
                            rule_match.confidence,
                            rule_match.rule_name,
                        )
            except Exception as exc:
                fallbacks.record_fallback("rules", "llm", exc, detail="rule engine raised")

        # ────────────────────────────────────────────────────────────────────────
        # V1/V2: LLM analysis (fallback or primary path)
        # Priority 8: RAG-augmented multi-step investigation (Phase B+C)
        # ────────────────────────────────────────────────────────────────────────
        if raw_analysis is None:
            with tracer.start_as_current_span("llm_analysis") as llm_span:
                if V2_ENABLED:
                    log.info("⚡ No high-confidence rule match — using LLM analysis")

                llm_span.set_attribute("llm.model", CLAUDE_MODEL)

                # Phase C: Try RAG investigation graph first, fall back to single-call LLM
                rag_enabled = os.getenv("RAG_ENABLED", "true").lower() == "true"

                # Set when the provider rejects our credentials: every further
                # call would fail the same way, so the remaining paths are skipped.
                auth_error: Exception | None = None

                if rag_enabled:
                    try:
                        from investigation_graph import run_investigation_graph
                        log.info("Starting RAG investigation (Priority 8)")
                        raw_analysis = await run_investigation_graph(alert)
                        rca_method = raw_analysis.get("rag_metadata", {}).get(
                            "investigation_path", "rag-investigation")
                        llm_span.set_attribute("rag.enabled", True)
                        llm_span.set_attribute("rag.success", True)
                        if "rag_metadata" in raw_analysis:
                            llm_span.set_attribute("rag.iterations", raw_analysis["rag_metadata"].get("iteration_count", 0))
                            llm_span.set_attribute("rag.similar_incidents", raw_analysis["rag_metadata"].get("similar_incidents_retrieved", 0))
                    except Exception as exc:
                        # This is the branch that hid the dead graph (ac78201): it must be loud.
                        reason = fallbacks.record_fallback(
                            "rag_investigation", "single_call_llm", exc,
                            detail=f"alert {alert_id}")
                        llm_span.set_attribute("rag.fallback_reason", reason)
                        llm_span.set_attribute("rag.enabled", True)
                        llm_span.set_attribute("rag.success", False)
                        llm_span.set_attribute("rag.fallback", True)
                        raw_analysis = None  # Fall through to single-call LLM below
                        if isinstance(exc, _AUTH_ERRORS):
                            auth_error = exc

                # Original single-call LLM fallback (V1 path or RAG failure fallback)
                if raw_analysis is None:
                    user_prompt = build_user_prompt(alert)
                    last_error: Exception | None = auth_error

                    for attempt in range(1, 4) if auth_error is None else ():
                        try:
                            raw_analysis = await call_llm(user_prompt, attempt=attempt)
                            rca_method = "llm-assisted"
                            llm_span.set_attribute("llm.attempts", attempt)
                            llm_span.set_attribute("llm.success", True)
                            break
                        except ValueError as exc:
                            last_error = exc
                            fallbacks.record_fallback(
                                "single_call_llm", "retry", exc,
                                detail=f"attempt {attempt}: answer rejected")
                            await asyncio.sleep(1)
                        except _AUTH_ERRORS as exc:
                            last_error = auth_error = exc
                            fallbacks.record_fallback(
                                "single_call_llm", "safe_ignore", exc, reason="llm_error",
                                detail=f"attempt {attempt}: credentials rejected — not retrying")
                            break
                        except _RATE_LIMIT_ERRORS as exc:
                            last_error = exc
                            wait = 30
                            fallbacks.record_fallback(
                                "single_call_llm", "retry", exc, reason="llm_error",
                                detail=f"attempt {attempt}: rate limited, waiting {wait}s")
                            await asyncio.sleep(wait)
                        except _PROVIDER_API_ERRORS as exc:
                            last_error = exc
                            fallbacks.record_fallback(
                                "single_call_llm", "retry", exc,
                                detail=f"attempt {attempt}: provider API error")
                            _stats["api_errors"] += 1
                            await asyncio.sleep(5)

                    if raw_analysis is None:
                        # All attempts failed — produce a safe fallback record
                        if auth_error is not None:
                            failure = (f"LLM provider rejected the API key ({type(auth_error).__name__}). "
                                       "Every LLM analysis fails until the key is fixed; "
                                       "only rule-matched alerts are diagnosed.")
                        else:
                            fallbacks.record_fallback(
                                "single_call_llm", "safe_ignore", last_error,
                                detail=f"all 3 attempts failed for alert {alert_id}")
                            failure = f"All 3 LLM attempts failed: {type(last_error).__name__}: {last_error}"
                        llm_span.set_attribute("llm.success", False)
                        llm_span.set_attribute("llm.error", str(last_error))
                        raw_analysis = {
                            "analysis":             f"Agent failed to produce analysis: {failure}",
                            "root_cause":           "unknown",  # a valid category, not prose
                            "root_cause_detail":    "analysis failed",
                            "confidence":           0.0,
                            "action":               "IGNORE",
                            "reasoning":            f"Defaulting to IGNORE due to analysis failure. {failure}",
                            "slo_impact":           "unknown",
                            "recommended_followup": "Investigate manually — agent could not complete RCA.",
                            "failure":              "llm_auth" if auth_error is not None else "llm_error",
                        }
                        rca_method = "fallback-error"

        rca_span.set_attribute("rca.method", rca_method)
        rca_span.set_attribute("rca.confidence", raw_analysis.get("confidence", 0.0))

        return {
            **raw_analysis,
            "alert_id":      alert_id,
            "alertname":     alertname,
            "alert_status":  alert.get("status"),
            "alert_labels":  alert.get("labels", {}),
            "analyzed_at":   datetime.now(timezone.utc).isoformat(),
            "model":         CLAUDE_MODEL,
            "dry_run":       DRY_RUN,
            "rca_method":    rca_method,  # NEW: Track which path was used
            "v2_enabled":    V2_ENABLED,
        }


# ─────────────────────────────────────────────────────────────────────────────
# Listener API client
# ─────────────────────────────────────────────────────────────────────────────

async def fetch_pending_alerts(client: httpx.AsyncClient) -> list[dict]:
    resp = await client.get(
        f"{LISTENER_URL}/alerts",
        params={"unprocessed_only": "true"},
        timeout=10.0,
    )
    resp.raise_for_status()
    return resp.json().get("alerts", [])


async def ack_alert(
    client: httpx.AsyncClient,
    alert_id: str,
    analysis: dict,
) -> None:
    payload = {
        "analysis": analysis.get("analysis"),
        "action":   analysis.get("action"),
        "confidence": analysis.get("confidence"),
    }
    resp = await client.post(
        f"{LISTENER_URL}/alerts/{alert_id}/ack",
        json=payload,
        timeout=10.0,
    )
    resp.raise_for_status()
    log.info("ACKed alert  id=%s  action=%s  confidence=%.2f",
             alert_id, analysis["action"], analysis["confidence"])


# ─────────────────────────────────────────────────────────────────────────────
# Persistence
# ─────────────────────────────────────────────────────────────────────────────

def persist_analysis(analysis: dict) -> None:
    """
    [DEPRECATED] Append analysis to JSONL file for Phase 4 post-mortem generation.

    This is kept as a belt-and-suspenders fallback in case Postgres write path fails.
    Will be removed once Postgres storage proves stable (Priority 1 implementation).
    """
    if DRY_RUN:
        return
    try:
        ANALYSIS_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with ANALYSIS_LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(analysis, ensure_ascii=False) + "\n")
    except OSError as exc:
        log.warning("Could not write analysis to %s: %s", ANALYSIS_LOG_PATH, exc)


def load_analyses_from_disk() -> list[dict]:
    """Reload persisted analyses from JSONL on startup."""
    if not ANALYSIS_LOG_PATH.exists():
        return []
    records = []
    try:
        with ANALYSIS_LOG_PATH.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    records.append(json.loads(line))
        log.info("Loaded %d analyses from %s", len(records), ANALYSIS_LOG_PATH)
    except Exception as exc:
        log.warning("Could not load analyses from disk: %s", exc)
    return records


# ─────────────────────────────────────────────────────────────────────────────
# Alert processing pipeline (shared by polling and webhook)
# ─────────────────────────────────────────────────────────────────────────────

async def _process_single_alert(alert: dict[str, Any], source: str = "poll") -> None:
    """
    Process a single alert through the full RCA → safety pipeline → incident report flow.

    This function is used by both:
      - Polling loop (source="poll")
      - Webhook handler (source="webhook")

    Args:
        alert: Enriched alert dict with metrics_snapshot, log_tail, etc.
        source: "poll" or "webhook" (for logging purposes)
    """
    alert_id = alert.get("id", "unknown")
    alertname = alert.get("labels", {}).get("alertname", "unknown")

    # Create parent span for entire alert processing pipeline
    with tracer.start_as_current_span(
        f"alert_processing:{alertname}",
        kind=trace.SpanKind.INTERNAL,
    ) as process_span:
        process_span.set_attribute("alert.id", alert_id)
        process_span.set_attribute("alert.name", alertname)
        process_span.set_attribute("processing.source", source)

        try:
            analysis = await analyze_alert(alert)

            # Platform alerts (capacity, broken autoscaler): no agent action fixes
            # them, whatever the RCA path concluded (rules, LLM, or a fallback
            # after the rule engine raised). Applied before the policy gate and
            # independent of V2_ENABLED.
            if platform_alerts.enforce(analysis, alertname):
                log.warning("Platform alert %s: forced %s/IGNORE", alertname, analysis["root_cause"])

            # ────────────────────────────────────────────────────────────
            # V2: Policy Gate - Check if action is allowed
            # ────────────────────────────────────────────────────────────
            if V2_ENABLED and analysis["action"] != "IGNORE":
                with tracer.start_as_current_span("policy_evaluation") as policy_span:
                    try:
                        severity = alert.get("labels", {}).get("severity", "warning")
                        root_cause = analysis.get("root_cause", "unknown")

                        policy_span.set_attribute("policy.action", analysis["action"])
                        policy_span.set_attribute("policy.severity", severity)
                        policy_span.set_attribute("policy.root_cause", root_cause)

                        policy_decision = check_policy(
                            action=analysis["action"],
                            alert_severity=severity,
                            root_cause=root_cause,
                        )

                        policy_span.set_attribute("policy.allowed", policy_decision.allowed)
                        policy_span.set_attribute("policy.risk_level", policy_decision.risk_level.name)

                        if not policy_decision.allowed:
                            log.warning(
                                "❌ Policy violation: %s — overriding %s → IGNORE",
                                policy_decision.reason,
                                analysis["action"],
                            )
                            analysis["action"] = "IGNORE"
                            analysis["reasoning"] += f"\n[Policy blocked: {policy_decision.reason}]"
                            analysis["policy_blocked"] = True

                        elif policy_decision.requires_approval:
                            log.warning(
                                "⏸️  High-risk action %s requires approval (%s) — proceeding in 5s for demo",
                                analysis["action"],
                                policy_decision.risk_level.name,
                            )
                            await asyncio.sleep(5)
                            analysis["approval_required"] = True
                            analysis["approval_status"] = "auto-approved-demo"

                        analysis["policy_decision"] = {
                            "allowed": policy_decision.allowed,
                            "risk_level": policy_decision.risk_level.name,
                            "requires_approval": policy_decision.requires_approval,
                            "reason": policy_decision.reason,
                        }

                    except Exception as policy_exc:
                        # Fail CLOSED: a policy-engine error must never allow an
                        # unvetted remediation. Force IGNORE (mirrors the not-allowed
                        # branch above). This path only became reachable once a valid
                        # LLM root_cause could satisfy the policy matrix.
                        log.error("Policy engine failed: %s — failing closed → IGNORE", policy_exc)
                        policy_span.set_attribute("policy.error", str(policy_exc))
                        analysis["action"] = "IGNORE"
                        analysis["reasoning"] += f"\n[Policy engine error — failed closed: {policy_exc}]"
                        analysis["policy_blocked"] = True

            # ────────────────────────────────────────────────────────────
            # V2: Capture metrics BEFORE remediation (for verification)
            # ────────────────────────────────────────────────────────────
            metrics_before = None
            if V2_ENABLED and analysis["action"] != "IGNORE":
                try:
                    async with VerificationEngine() as verifier:
                        metrics_before = await verifier.capture_snapshot()
                        log.info("📊 Captured metrics snapshot before remediation")
                except Exception as verify_exc:
                    log.warning("Metric capture failed: %s — proceeding without verification", verify_exc)

            # ────────────────────────────────────────────────────────────
            # Execute remediation action
            # ────────────────────────────────────────────────────────────
            with tracer.start_as_current_span("remediation_execution") as remediation_span:
                remediation_span.set_attribute("remediation.action", analysis["action"])

                remediation = execute_action(analysis["action"], analysis)
                analysis["remediation"] = remediation.as_dict()

                remediation_span.set_attribute("remediation.executed", remediation.executed)
                remediation_span.set_attribute("remediation.outcome", remediation.outcome)
                if remediation.container:
                    remediation_span.set_attribute("remediation.container", remediation.container)

                log.info(
                    "Remediation  action=%s  outcome=%s  container=%s",
                    remediation.action, remediation.outcome, remediation.container,
                )

            # ────────────────────────────────────────────────────────────
            # V2: Verify remediation outcome (did metrics improve?)
            # ────────────────────────────────────────────────────────────
            if V2_ENABLED and metrics_before and remediation.executed:
                with tracer.start_as_current_span("verification_check") as verification_span:
                    try:
                        async with VerificationEngine() as verifier:
                            alert_type = alert.get("labels", {}).get("alertname", "")
                            verification_span.set_attribute("verification.alert_type", alert_type)

                            verification = await verifier.verify(
                                metrics_before=metrics_before,
                                alert_type=alert_type,
                                wait_seconds=120,
                                root_cause=analysis.get("root_cause"),
                            )

                            verification_span.set_attribute("verification.success", verification.success)
                            verification_span.set_attribute("verification.improved", verification.improved)
                            verification_span.set_attribute("verification.should_rollback", verification.should_rollback)

                            analysis["verification"] = {
                                "success": verification.success,
                                "improved": verification.improved,
                                "reason": verification.reason,
                                "should_rollback": verification.should_rollback,
                                "metrics_before": {
                                    "error_rate": metrics_before.error_rate_5m,
                                    "p99_latency": metrics_before.latency_p99_5m,
                                    "heap_bytes": metrics_before.heap_bytes,
                                    "goroutines": metrics_before.goroutines,
                                },
                                "metrics_after": {
                                    "error_rate": verification.metrics_after.error_rate_5m,
                                    "p99_latency": verification.metrics_after.latency_p99_5m,
                                    "heap_bytes": verification.metrics_after.heap_bytes,
                                    "goroutines": verification.metrics_after.goroutines,
                                },
                            }

                            if verification.should_rollback:
                                # A rollback ships different code: same policy as a
                                # forward ROLLBACK, and never without approval.
                                rollback_policy = auto_rollback_decision(
                                    (alert.get("labels") or {}).get("severity", "warning"),
                                    analysis.get("root_cause", "unknown"),
                                )
                                if rollback_policy.allowed:
                                    log.error(
                                        "❌ Verification failed: %s — attempting auto-rollback",
                                        verification.reason,
                                    )
                                    rollback_result = execute_action("ROLLBACK", analysis)
                                    analysis["auto_rollback"] = {
                                        **rollback_result.as_dict(), "policy": rollback_policy.reason}
                                    log.info("🔄 Auto-rollback: %s (executed=%s)",
                                             rollback_result.outcome, rollback_result.executed)
                                else:
                                    log.error(
                                        "❌ Verification failed: %s — auto-rollback NOT allowed (%s); "
                                        "escalating to a human",
                                        verification.reason, rollback_policy.reason,
                                    )
                                    analysis["auto_rollback"] = {
                                        "action": "ROLLBACK", "executed": False, "outcome": "blocked",
                                        "reason": rollback_policy.reason,
                                    }
                            else:
                                log.info("✅ Verification successful: %s", verification.reason)

                    except Exception as verify_exc:
                        log.error("Verification failed: %s", verify_exc)
                        verification_span.set_attribute("verification.error", str(verify_exc))
                        analysis["verification_error"] = str(verify_exc)

            # ────────────────────────────────────────────────────────────
            # Escalation: tell a human when the agent hands the incident back
            # (reporting only — never changes the action or any safety gate)
            # ────────────────────────────────────────────────────────────
            escalation_record = await escalation.notify_if_escalated(
                {**analysis, "severity": (alert.get("labels") or {}).get("severity", "")},
                dry_run=DRY_RUN,
                confidence_threshold=CONFIDENCE_THRESHOLD,
                listener_url=LISTENER_URL,
            )
            if escalation_record is not None:
                analysis["escalation"] = escalation_record

            analyses.append(analysis)
            persist_analysis(analysis)

            # ────────────────────────────────────────────────────────────
            # Priority 1: Store structured incident report
            # ────────────────────────────────────────────────────────────
            if not DRY_RUN:
                with tracer.start_as_current_span("incident_report_write") as report_span:
                    try:
                        incident_report = build_report(analysis)
                        report_span.set_attribute("incident.id", incident_report.incident_id)
                        report_span.set_attribute("incident.outcome", incident_report.outcome)

                        async with get_storage() as storage:
                            await storage.save(incident_report)

                        log.info("📊 Incident report stored: %s → %s",
                                incident_report.incident_id[:12],
                                incident_report.outcome)
                    except Exception as storage_exc:
                        log.warning("Incident report storage failed: %s", storage_exc)
                        report_span.set_attribute("incident.error", str(storage_exc))

            # ────────────────────────────────────────────────────────────
            # Auto-generate blameless post-mortem
            # ────────────────────────────────────────────────────────────
            try:
                pm_text = generate_postmortem(analysis)
                pm_path = save_postmortem(pm_text, analysis, POSTMORTEM_DIR)
                if pm_path:
                    log.info("📄 Post-mortem written: %s", pm_path)
                    analysis["postmortem_path"] = str(pm_path)
            except Exception as pm_exc:
                log.warning("Post-mortem generation failed: %s", pm_exc)

            _stats["alerts_processed"] += 1

            process_span.set_attribute("processing.action", analysis["action"])
            process_span.set_attribute("processing.confidence", analysis["confidence"])
            process_span.set_attribute("processing.rca_method", analysis.get("rca_method", "unknown"))

            log.info(
                "✅ Analysis complete  source=%s  alertname=%s  action=%s  confidence=%.2f  rca_method=%s",
                source,
                analysis["alertname"],
                analysis["action"],
                analysis["confidence"],
                analysis.get("rca_method", "unknown"),
            )

        except Exception as exc:
            log.error("Failed to process alert %s from %s: %s", alert.get("id"), source, exc)
            raise


# ─────────────────────────────────────────────────────────────────────────────
# Polling loop
# ─────────────────────────────────────────────────────────────────────────────

async def _poll_once(client: httpx.AsyncClient) -> int:
    """Single poll iteration. Returns number of alerts processed."""
    pending = await fetch_pending_alerts(client)
    if not pending:
        return 0

    log.info("Found %d pending alert(s)", len(pending))
    processed = 0

    for alert in pending:
        try:
            # Process alert through the shared pipeline
            await _process_single_alert(alert, source="poll")
            processed += 1

            # ACK the alert back to listener
            if not DRY_RUN:
                await ack_alert(client, alert["id"], analyses[-1])

            # Brief pause between API calls to be kind to rate limits
            await asyncio.sleep(2)

        except Exception as exc:
            log.error("Failed to process alert %s: %s", alert.get("id"), exc)

    return processed


async def polling_loop() -> None:
    """
    Background daemon: polls the listener every POLL_INTERVAL seconds.
    Designed to run forever; errors are logged and the loop continues.
    """
    log.info(
        "Polling loop started  listener=%s  interval=%ds  model=%s  dry_run=%s",
        LISTENER_URL, POLL_INTERVAL, CLAUDE_MODEL, DRY_RUN,
    )
    async with httpx.AsyncClient() as client:
        while True:
            _stats["polls"] += 1
            try:
                count = await _poll_once(client)
                if count:
                    log.info("Poll #%d: processed %d alert(s)", _stats["polls"], count)
            except httpx.ConnectError:
                log.warning(
                    "Poll #%d: listener unreachable at %s — will retry",
                    _stats["polls"], LISTENER_URL,
                )
            except Exception as exc:
                log.error("Poll #%d: unexpected error: %s", _stats["polls"], exc)
            finally:
                await asyncio.sleep(POLL_INTERVAL)


# ─────────────────────────────────────────────────────────────────────────────
# FastAPI app
# ─────────────────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    if not ANTHROPIC_API_KEY:
        log.warning(
            "⚠️  ANTHROPIC_API_KEY is not set — agent will log errors on each poll. "
            "Set the env var and restart."
        )
    else:
        log.info("ANTHROPIC_API_KEY detected — Claude client will initialise on first call")

    if DRY_RUN:
        log.info("🧪 DRY_RUN=true — alerts will be analyzed but NOT ACKed or persisted")

    # Priority 2: Populate Prometheus metrics from Postgres on startup
    try:
        async with get_storage() as storage:
            await metrics.populate_metrics_from_storage(storage)
    except Exception as exc:
        log.error("Failed to populate Prometheus metrics on startup: %s", exc)

    asyncio.create_task(polling_loop())
    yield

_AGENT_DESCRIPTION = """
## Autonomous SRE AI Agent

Aether-Guard continuously monitors `aether-guard/target-service`, performs
AI-powered Root Cause Analysis using **Claude**, executes automated remediations
(restart / scale / rollback), and generates **blameless post-mortems** — all
without human intervention.

### Flow
```
Alertmanager webhook → Listener → Agent polls → Claude RCA → Remediation → Post-Mortem
```

### Golden Signals monitored
| Signal | Metric |
|--------|--------|
| Latency | `aether_guard_http_request_duration_seconds` p99 |
| Traffic | `aether_guard_http_requests_total` |
| Errors | error ratio (5m window) |
| Saturation | heap bytes, goroutine count |

### Safety gates
1. **Confidence threshold** — action only executes if confidence ≥ per-action minimum
2. **Cooldown** — same container cannot be actioned more than once per 5 minutes
3. **Dry-run** — `DRY_RUN=true` logs intent without touching Docker
"""

_TAGS_METADATA = [
    {
        "name": "observability",
        "description": "Health checks and runtime statistics for the agent itself.",
    },
    {
        "name": "analyses",
        "description": "AI Root Cause Analysis records produced by Claude for each alert.",
    },
    {
        "name": "incidents",
        "description": (
            "Structured incident reports with queryable outcomes, patterns, and verification results. "
            "Stored in Postgres for long-term analytics and trust metrics (Priority 1)."
        ),
    },
    {
        "name": "postmortems",
        "description": (
            "Auto-generated blameless post-mortem Markdown documents. "
            "Each remediation automatically triggers a post-mortem."
        ),
    },
    {
        "name": "admin",
        "description": "Manual triggers and operational controls.",
    },
]

app = FastAPI(
    title="Aether-Guard AI SRE Agent",
    description=_AGENT_DESCRIPTION,
    version="1.1.0",
    contact={
        "name": "Aether-Guard on GitHub",
        "url": "https://github.com/jnzm02/Aether-guard",
    },
    license_info={"name": "MIT"},
    openapi_tags=_TAGS_METADATA,
    lifespan=lifespan,
)

# Instrument FastAPI for automatic span creation (excludes health/metrics endpoints)
tracing.instrument_fastapi(app)


@app.get(
    "/health",
    tags=["observability"],
    summary="Agent health check",
    response_model=HealthResponse,
    responses={200: {"description": "Agent is running and configuration is valid"}},
)
async def health():
    provider_info = get_provider_info()
    return {
        "status":           "ok",
        "service":          "aether-guard/agent",
        "version":          "1.1.0",
        "model":            provider_info['model'],
        "llm_provider":     provider_info['provider'],
        "listener_url":     LISTENER_URL,
        "poll_interval_s":  POLL_INTERVAL,
        "dry_run":          DRY_RUN,
        "api_key_set":      provider_info['api_key_set'],
        "analyses_total":   len(analyses),
        **_stats,
    }


@app.get(
    "/analyses",
    tags=["analyses"],
    summary="List recent RCA analyses",
    responses={
        200: {
            "description": "Array of analysis records produced by Claude, newest last",
            "content": {
                "application/json": {
                    "example": {
                        "analyses": [
                            {
                                "alert_id": "abc12345",
                                "alertname": "SLOErrorBudgetBurnCritical",
                                "action": "RESTART",
                                "confidence": 0.92,
                                "analyzed_at": "2026-04-02T10:00:45+00:00",
                            }
                        ],
                        "total": 1,
                    }
                }
            },
        }
    },
)
async def list_analyses(limit: int = 50):
    """Return the most recent `limit` analyses produced by this agent."""
    return {
        "analyses": analyses[-limit:],
        "total":    len(analyses),
    }


@app.get(
    "/analyses/{alert_id}",
    tags=["analyses"],
    summary="Get analysis by alert ID",
    responses={
        200: {"description": "Full analysis record for the given alert"},
        404: {"description": "No analysis found for this alert ID"},
    },
)
async def get_analysis(alert_id: str):
    """Fetch the analysis for a specific alert ID."""
    for a in reversed(analyses):
        if a.get("alert_id") == alert_id:
            return a
    raise HTTPException(status_code=404, detail=f"No analysis found for alert {alert_id!r}")


@app.post(
    "/analyze/{alert_id}",
    tags=["admin"],
    summary="Manually trigger RCA for a specific alert",
    responses={
        200: {"description": "Analysis result including remediation outcome"},
        404: {"description": "Alert not found in listener queue"},
    },
)
async def manually_trigger(alert_id: str, background_tasks: BackgroundTasks):
    """
    Manually trigger analysis of a specific alert from the listener queue.
    Useful for testing individual alerts without waiting for the poll cycle.
    """
    async with httpx.AsyncClient() as client:
        resp = await client.get(f"{LISTENER_URL}/alerts/{alert_id}", timeout=10.0)
        if resp.status_code == 404:
            raise HTTPException(status_code=404, detail=f"Alert {alert_id!r} not in listener queue")
        resp.raise_for_status()
        alert = resp.json()

    analysis = await analyze_alert(alert)
    analyses.append(analysis)
    persist_analysis(analysis)
    _stats["alerts_processed"] += 1

    if not DRY_RUN:
        async with httpx.AsyncClient() as client:
            await ack_alert(client, alert_id, analysis)

    return analysis


@app.get(
    "/incidents",
    tags=["incidents"],
    summary="List recent incident reports",
    response_model=IncidentListResponse,
    responses={
        200: {
            "description": "Array of structured incident reports, ordered by detected_at DESC",
            "content": {
                "application/json": {
                    "example": {
                        "incidents": [
                            {
                                "incident_id": "abc123def456",
                                "detected_at": "2026-07-07T10:23:45+00:00",
                                "resolved_at": "2026-07-07T10:25:18+00:00",
                                "duration_ms": 93000,
                                "trigger": "SLOErrorBudgetBurnCritical",
                                "matched_pattern": "rule:oom_kill",
                                "confidence": 0.95,
                                "action_taken": "RESTART",
                                "outcome": "auto_resolved",
                                "severity": "critical",
                            }
                        ],
                        "total": 42,
                    }
                }
            },
        },
        503: {"description": "Postgres unavailable — incident storage not accessible"},
    },
)
async def list_incidents(limit: int = 50):
    """
    Return the most recent `limit` incident reports from Postgres.

    Incidents are ordered by detected_at descending (most recent first).
    Each incident includes outcome taxonomy, matched pattern, and verification result.
    """
    try:
        async with get_storage() as storage:
            reports = await storage.get_recent(limit=limit)
            return IncidentListResponse(
                incidents=[
                    IncidentReportResponse(
                        incident_id=r.incident_id,
                        detected_at=r.detected_at,
                        resolved_at=r.resolved_at,
                        duration_ms=r.duration_ms,
                        trigger=r.trigger,
                        matched_pattern=r.matched_pattern,
                        confidence=r.confidence,
                        action_taken=r.action_taken,
                        outcome=r.outcome,
                        severity=r.severity,
                        rca_method=r.rca_method,
                        fallback_count=len(r.investigation_fallbacks),
                    )
                    for r in reports
                ],
                total=len(reports),
            )
    except Exception as exc:
        log.error("Failed to retrieve incidents from storage: %s", exc)
        raise HTTPException(
            status_code=503,
            detail=f"Incident storage unavailable: {exc}",
        )


@app.get(
    "/incidents/{incident_id}",
    tags=["incidents"],
    summary="Get incident report by ID",
    responses={
        200: {"description": "Full incident report with all fields including full_analysis"},
        404: {"description": "No incident found for this ID"},
        503: {"description": "Postgres unavailable — incident storage not accessible"},
    },
)
async def get_incident(incident_id: str):
    """
    Fetch the full incident report for a specific incident ID.

    Returns the complete IncidentReport including full_analysis dict for deep inspection.
    """
    try:
        async with get_storage() as storage:
            report = await storage.get_by_id(incident_id)
            if not report:
                raise HTTPException(
                    status_code=404,
                    detail=f"No incident found for ID {incident_id!r}",
                )
            return report.as_dict()
    except HTTPException:
        raise
    except Exception as exc:
        log.error("Failed to retrieve incident %s from storage: %s", incident_id, exc)
        raise HTTPException(
            status_code=503,
            detail=f"Incident storage unavailable: {exc}",
        )


@app.post(
    "/incidents/{incident_id}/override",
    tags=["incidents"],
    summary="Record a human override for an incident",
    responses={
        200: {"description": "Override recorded successfully"},
        400: {"description": "Invalid override_status value"},
        404: {"description": "Incident not found"},
        409: {"description": "Incident already has an override — cannot overwrite"},
        503: {"description": "Postgres unavailable — cannot record override"},
    },
)
async def record_override(incident_id: str, request: OverrideRequest):
    """
    Record that a human operator overrode or escalated the agent's decision.

    This is used for Priority 2 trust metrics: tracking when humans intervene
    to reverse the agent's action (manual_reversal) or escalate even after
    the agent reported success (manual_escalation).

    **override_status values:**
    - `manual_reversal`: Human reversed the agent's action (e.g., agent restarted pod, human rolled it back)
    - `manual_escalation`: Human escalated after agent auto-resolved (e.g., agent said "fixed", human disagrees)

    **override_by format:** Unstructured "source:identifier" string (e.g. "slack:U12345", "api:username")

    **Note:** This endpoint rejects duplicate overrides (409 Conflict) to preserve audit trail.
    Query the incident first if you need to see the existing override.

    # TODO: Add authentication before any public exposure (currently assumes local/trusted access)
    """
    # Validate override_status
    valid_statuses = {"manual_reversal", "manual_escalation"}
    if request.override_status not in valid_statuses:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid override_status {request.override_status!r}. Must be one of: {valid_statuses}",
        )

    try:
        async with get_storage() as storage:
            # Check if incident exists
            report = await storage.get_by_id(incident_id)
            if not report:
                raise HTTPException(
                    status_code=404,
                    detail=f"Incident {incident_id!r} not found — cannot record override",
                )

            # Prevent overwriting existing overrides (preserves audit trail)
            if report.override_status != "none":
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Incident {incident_id!r} already has override_status={report.override_status!r} "
                        f"by {report.override_by!r}. Cannot overwrite existing override. "
                        f"Query GET /incidents/{incident_id} to see current override."
                    ),
                )

            # Update override fields
            success = await storage.update_override(
                incident_id=incident_id,
                override_status=request.override_status,
                override_reason=request.override_reason,
                override_by=request.override_by,
                matched_pattern=report.matched_pattern,  # For Prometheus metrics
            )

            if not success:
                raise HTTPException(
                    status_code=503,
                    detail=f"Failed to record override for incident {incident_id!r}",
                )

            return {
                "incident_id": incident_id,
                "override_status": request.override_status,
                "override_by": request.override_by,
                "message": "Override recorded successfully",
            }
    except HTTPException:
        raise
    except Exception as exc:
        log.error("Failed to record override for %s: %s", incident_id, exc)
        raise HTTPException(
            status_code=503,
            detail=f"Incident storage unavailable: {exc}",
        )


# ─────────────────────────────────────────────────────────────────────────────
# Priority 3: Alertmanager Webhook Integration
# ─────────────────────────────────────────────────────────────────────────────

def _should_deduplicate(fingerprint: str) -> bool:
    """
    Check if an alert should be deduplicated based on fingerprint.

    Returns True if the alert was processed within the last 5 minutes.
    """
    if not fingerprint:
        return False

    now = datetime.now(timezone.utc)
    last_processed = _webhook_dedup_cache.get(fingerprint)

    if last_processed:
        elapsed = (now - last_processed).total_seconds()
        if elapsed < 300:  # 5 minutes
            return True

    # Update cache with current timestamp
    _webhook_dedup_cache[fingerprint] = now
    return False


async def _handle_resolved_alert(alert: dict[str, Any]) -> None:
    """
    Handle a resolved alert (Priority 3 design: three scenarios).

    Scenarios:
      1. Alert resolves BEFORE remediation executes: Mark incident as ignored with remediation_outcome="alert_auto_resolved"
      2. Alert resolves AFTER remediation started but BEFORE verification completes: Let verification continue
         (we still need to know if our action helped/hurt, independent of the alert resolving)
      3. Alert resolves AFTER full pipeline completes: Treat as confirmation, no action needed
         (incident already has final outcome)

    Implementation:
      - Lookup incident by fingerprint
      - If incident found and outcome not yet final (not auto_resolved/rolled_back), mark as alert_auto_resolved
      - If incident already completed, log as confirmation but don't modify
      - If incident not found, log and continue (alert may have been deduplicated)
    """
    fingerprint = alert.get("fingerprint")
    if not fingerprint:
        log.warning("Resolved alert missing fingerprint — cannot match to incident")
        return

    alertname = alert.get("labels", {}).get("alertname", "unknown")
    resolved_at = alert.get("endsAt", datetime.now(timezone.utc).isoformat())

    try:
        async with get_storage() as storage:
            # Lookup incident by fingerprint
            incident = await storage.get_by_fingerprint(fingerprint)

            if not incident:
                log.info(
                    "Resolved alert received but no matching incident found  fingerprint=%s  alertname=%s "
                    "(may have been deduplicated or not yet created)",
                    fingerprint[:12],
                    alertname,
                )
                return

            # Scenario 3: Incident already completed (auto_resolved or rolled_back)
            if incident.outcome in ("auto_resolved", "rolled_back"):
                log.info(
                    "✅ Resolved alert confirms completed incident  incident=%s  outcome=%s  alertname=%s",
                    incident.incident_id[:12],
                    incident.outcome,
                    alertname,
                )
                return

            # Scenario 1: Alert resolved before remediation completed
            # Mark incident as alert_auto_resolved (don't execute unnecessary remediation)
            success = await storage.mark_alert_resolved(
                incident_id=incident.incident_id,
                resolved_at=resolved_at,
            )

            if success:
                log.info(
                    "⏭️  Alert auto-resolved before remediation completed  incident=%s  alertname=%s "
                    "→ outcome=ignored, remediation_outcome=alert_auto_resolved",
                    incident.incident_id[:12],
                    alertname,
                )
            else:
                # Scenario 2: Update failed because incident already completed during this function call
                # (race condition: verification finished between get_by_fingerprint and mark_alert_resolved)
                log.debug(
                    "Alert resolved update skipped for %s (incident completed concurrently)",
                    incident.incident_id[:12],
                )

    except Exception as exc:
        log.error("Failed to handle resolved alert %s: %s", fingerprint, exc)


@app.post(
    "/webhook/alertmanager",
    status_code=202,
    tags=["alertmanager"],
    summary="Receive Alertmanager webhook payload",
    responses={
        202: {"description": "Alerts received and processing started"},
        422: {"description": "Invalid payload structure"},
    },
)
async def receive_alertmanager_webhook(
    payload: AlertmanagerWebhookPayload,
    background_tasks: BackgroundTasks,
):
    """
    Alertmanager direct webhook endpoint (Priority 3).

    Receives Alertmanager webhook payloads and processes alerts through the full
    RCA → safety pipeline → incident report flow, bypassing the polling loop.

    **Benefits over polling:**
    - Zero latency (instant response to alert fires)
    - No 0-10s polling delay
    - Webhook path and polling path coexist (both funnel into same pipeline)

    **Deduplication:** 5-minute fingerprint-based cache prevents duplicate processing
    if the same alert arrives via both webhook and polling.

    **Resolved alerts:** Alerts with status="resolved" are handled per Priority 3 design:
    - If incident in-flight: mark as resolved, don't execute remediation
    - If incident complete: log and ignore

    **Payload schema:** https://prometheus.io/docs/alerting/latest/configuration/#webhook_config
    """
    _webhook_stats["webhooks_received"] += 1

    raw_alerts = payload.alerts
    if not raw_alerts:
        log.info("Webhook received with no alerts — returning 202")
        return {"status": "accepted", "enqueued": 0, "deduplicated": 0}

    log.info(
        "Webhook received  receiver=%s  status=%s  alerts=%d",
        payload.receiver,
        payload.status,
        len(raw_alerts),
    )

    enqueued = 0
    deduplicated = 0

    for raw_alert in raw_alerts:
        fingerprint = raw_alert.get("fingerprint", "")
        alert_status = raw_alert.get("status", "unknown")
        alertname = raw_alert.get("labels", {}).get("alertname", "unknown")

        # Handle resolved alerts
        if alert_status == "resolved":
            _webhook_stats["resolved_alerts_received"] += 1
            await _handle_resolved_alert(raw_alert)
            continue

        # Check for duplicates (5min window)
        if _should_deduplicate(fingerprint):
            log.info(
                "  ↳ deduplicated  alertname=%s  fingerprint=%s (processed within last 5min)",
                alertname,
                fingerprint[:12],
            )
            _webhook_stats["alerts_deduplicated"] += 1
            deduplicated += 1
            continue

        # Enrich alert and process in background
        async def process_webhook_alert(alert: dict[str, Any]):
            try:
                enriched = await enrichment.enrich_alert(alert, generate_id=True)
                await _process_single_alert(enriched, source="webhook")
            except Exception as exc:
                log.error("Failed to process webhook alert %s: %s", alertname, exc)

        background_tasks.add_task(process_webhook_alert, raw_alert)
        enqueued += 1
        _webhook_stats["alerts_from_webhook"] += 1

        log.info(
            "  ↳ enqueued  alertname=%s  fingerprint=%s  status=%s",
            alertname,
            fingerprint[:12] if fingerprint else "none",
            alert_status,
        )

    return {
        "status": "accepted",
        "enqueued": enqueued,
        "deduplicated": deduplicated,
        "resolved": _webhook_stats["resolved_alerts_received"],
    }


@app.get(
    "/stats",
    tags=["observability"],
    summary="Agent runtime statistics",
    response_model=StatsResponse,
)
async def get_stats():
    return {**_stats, "analyses_total": len(analyses)}


# ─────────────────────────────────────────────────────────────────────────────
# Phase 4: Post-Mortem endpoints
# ─────────────────────────────────────────────────────────────────────────────

@app.get(
    "/postmortems",
    tags=["postmortems"],
    summary="List all saved post-mortem documents",
    response_model=PostmortemListResponse,
    responses={200: {"description": "List of post-mortem Markdown files, newest first"}},
)
async def list_postmortems():
    """List all saved post-mortem files, newest first."""
    if not POSTMORTEM_DIR.exists():
        return {"postmortems": [], "total": 0}
    files = sorted(POSTMORTEM_DIR.glob("*.md"), reverse=True)
    return {
        "postmortems": [
            {
                "filename": f.name,
                "path":     str(f),
                "size_bytes": f.stat().st_size,
                "created_at": datetime.fromtimestamp(f.stat().st_ctime, tz=timezone.utc).isoformat(),
            }
            for f in files
        ],
        "total": len(files),
    }


@app.get(
    "/postmortems/{filename}",
    tags=["postmortems"],
    summary="Read a post-mortem document",
    response_model=PostmortemContentResponse,
    responses={
        200: {"description": "Post-mortem Markdown content"},
        404: {"description": "File not found"},
    },
)
async def get_postmortem(filename: str):
    """Read a saved post-mortem file by filename."""
    # Prevent path traversal
    safe = Path(filename).name
    path = POSTMORTEM_DIR / safe
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail=f"Post-mortem {safe!r} not found.")
    return {"filename": safe, "content": path.read_text(encoding="utf-8")}


@app.post(
    "/postmortems/generate/{alert_id}",
    tags=["postmortems"],
    summary="(Re-)generate post-mortem for an alert",
    response_model=PostmortemContentResponse,
    responses={
        200: {"description": "Freshly generated post-mortem content"},
        404: {"description": "No analysis found for this alert ID"},
    },
)
async def generate_postmortem_endpoint(alert_id: str):
    """
    (Re-)generate a blameless post-mortem for a specific alert ID.
    Uses the deterministic generator — no extra LLM call required.
    """
    incident = [a for a in analyses if a.get("alert_id") == alert_id]
    if not incident:
        raise HTTPException(status_code=404, detail=f"No analysis found for alert {alert_id!r}")

    analysis = incident[-1]
    pm_text  = generate_postmortem(analysis)
    pm_path  = save_postmortem(pm_text, analysis, POSTMORTEM_DIR)

    return {
        "filename": pm_path.name if pm_path else None,
        "path":     str(pm_path) if pm_path else None,
        "content":  pm_text,
    }


@app.get(
    "/postmortems/latest/raw",
    tags=["postmortems"],
    summary="Get the most recent post-mortem",
    responses={
        200: {"description": "Post-mortem content for the most recent analysis"},
        404: {"description": "No analyses processed yet"},
    },
)
async def latest_postmortem_raw():
    """Return the most recently generated post-mortem, or generate one on demand."""
    if not analyses:
        raise HTTPException(status_code=404, detail="No analyses available yet.")
    analysis = analyses[-1]
    pm_text  = generate_postmortem(analysis)
    return {"content": pm_text, "alert_id": analysis.get("alert_id")}


@app.get(
    "/metrics",
    tags=["observability"],
    summary="Prometheus metrics endpoint",
    responses={
        200: {
            "description": "Prometheus metrics in text exposition format",
            "content": {"text/plain; version=0.0.4": {}},
        }
    },
)
async def prometheus_metrics():
    """
    Expose Prometheus metrics for scraping by Prometheus server.

    Provides trust metrics for agent reliability:
      - aether_guard_incidents_total{matched_pattern, outcome}
      - aether_guard_overrides_total{matched_pattern, override_status}

    These metrics are used to compute override rates and identify which RCA
    patterns need improvement (Priority 2 trust metrics).
    """
    return Response(
        content=metrics.get_metrics_text(),
        media_type=metrics.get_metrics_content_type(),
    )
