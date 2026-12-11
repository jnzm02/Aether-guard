"""
Escalation: tell a human when the agent hands an incident back.

Before this module "escalated" was only a label in the incident report (and the
report is not even written under DRY_RUN), so nobody was told. Now, after each
alert is processed, the agent decides from the analysis itself whether a human
must look, and if so POSTs a short summary to the listener's /notify/humans
endpoint (which forwards to Telegram and never queues anything for the agent).

Guarantees:
  - Never raises (one guard around everything) and never waits longer than the
    total TIMEOUT deadline.
  - Never changes the analysis' action or any safety decision; it only reports.
  - Free text (LLM reasoning, exception messages) is redacted before it leaves.
  - A failed send is a counted fallback (escalation_notify → not_sent), so it
    shows up in aether_guard_investigation_fallback_total and its alert.
  - The same (alertname, reason) is sent at most once per cooldown; failures
    are not remembered, so the next occurrence retries.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any

import httpx

import fallbacks
import metrics as agent_metrics
from platform_alerts import HUMAN_ONLY_ROOT_CAUSES

log = logging.getLogger("aether-guard.escalation")

# Why a human must look, highest priority first. Fixed set → safe metric label.
REASONS = (
    "rollback_not_executed",         # acted, metrics got worse, undo blocked/skipped/failed
    "rolled_back",                   # acted, metrics did not improve, rolled back
    "verification_failed",           # acted, could not confirm the fix
    "unapproved_high_risk_action",   # approval gate is a demo stub: action ran unapproved
    "unverified_action",             # acted, but no "before" metrics → never verified
    "remediation_failed",            # chosen action could not be carried out (e.g. SCALE)
    "policy_blocked",                # agent wanted to act, policy stopped it
    "analysis_failed",               # RCA itself failed (LLM down, invalid answers)
    "requires_human",                # root cause only a human can fix (capacity, autoscaler)
    "dry_run_recommendation",        # DRY_RUN: agent would have acted; a human must decide
    "low_confidence",                # agent did not know what to do / was not sure enough to act
)

_last_sent: dict[tuple[str, str], float] = {}


def _env_float(name: str, default: float) -> float:
    """Malformed values fall back to the default instead of raising."""
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        log.error("Invalid %s=%r — using %s", name, os.getenv(name), default)
        return default


def _enabled() -> bool:
    return os.getenv("ESCALATION_NOTIFY_ENABLED", "true").lower() == "true"


def _confidence(analysis: dict[str, Any]) -> float:
    try:
        return float(analysis.get("confidence") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _below_action_threshold(analysis: dict[str, Any]) -> bool:
    """True when the remediation engine's per-action confidence gate skipped the action."""
    import remediation
    action = analysis.get("action")
    return _confidence(analysis) < remediation.THRESHOLDS.get(action, 1.0)


def escalation_reason(analysis: dict[str, Any], *, confidence_threshold: float) -> str | None:
    """Return why a human must look at this incident, or None if the agent handled it."""
    if analysis.get("rca_method") == "self-alert-skipped":
        return None  # Alertmanager already routes these to humans
    auto_rollback = analysis.get("auto_rollback")
    if auto_rollback:
        # Only a rollback that actually ran counts; a blocked or skipped one
        # means the change that made things worse is still in place.
        if (isinstance(auto_rollback, dict) and auto_rollback.get("executed")
                and auto_rollback.get("outcome") == "success"):
            return "rolled_back"
        return "rollback_not_executed"
    verification = analysis.get("verification")
    if (verification and not verification.get("success")) or analysis.get("verification_error"):
        return "verification_failed"
    remediation = analysis.get("remediation") or {}
    action = analysis.get("action")
    if analysis.get("approval_status") == "auto-approved-demo" and remediation.get("executed"):
        return "unapproved_high_risk_action"
    if remediation.get("executed") and action != "IGNORE" and not verification:
        return "unverified_action"
    if remediation.get("outcome") == "failed":
        return "remediation_failed"
    if analysis.get("policy_blocked"):
        return "policy_blocked"
    if analysis.get("rca_method") == "fallback-error":
        return "analysis_failed"
    # Platform problems the agent cannot fix: a human must act even when the
    # diagnosis is certain (a confident IGNORE would otherwise stay silent).
    if analysis.get("root_cause") in HUMAN_ONLY_ROOT_CAUSES:
        return "requires_human"
    # A real action the confidence gate refused (cooldown skips stay quiet: the
    # previous action on this container is already in flight).
    if (remediation.get("outcome") == "skipped" and action not in (None, "IGNORE")
            and _below_action_threshold(analysis)):
        return "low_confidence"
    # The engine reports outcome="dry_run" for IGNORE too: only a real action is a recommendation.
    if remediation.get("outcome") == "dry_run" and action != "IGNORE":
        return "dry_run_recommendation"
    if action == "IGNORE" and _confidence(analysis) < confidence_threshold:
        return "low_confidence"
    return None


def _clean(value: Any, limit: int) -> str:
    """Redact secrets, collapse whitespace, truncate."""
    from investigation_tools import redact
    text = " ".join(redact(str(value or "")).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def build_payload(analysis: dict[str, Any], reason: str, *, dry_run: bool) -> dict[str, Any]:
    """Alertmanager-shaped payload understood by the listener's /notify/humans."""
    remediation = analysis.get("remediation") or {}
    policy = analysis.get("policy_decision") or {}
    summary = (f"confidence {_confidence(analysis):.2f}; "
               f"remediation {remediation.get('outcome', 'n/a')}: {remediation.get('reason', '')}")
    if analysis.get("policy_blocked") and policy.get("reason"):
        summary = f"policy: {policy['reason']}; " + summary
    return {
        "title": "Aether-Guard escalation" + (" [DRY_RUN]" if dry_run else ""),
        "status": "firing",
        "alerts": [{
            "status": "firing",
            "labels": {
                "alertname": _clean(analysis.get("alertname", "unknown"), 80),
                "severity": _clean(analysis.get("severity") or "unknown", 20),
                "escalation": reason,
                "action": _clean(analysis.get("action", ""), 20),
                "root_cause": _clean(analysis.get("root_cause", ""), 60),
                "rca_method": _clean(analysis.get("rca_method", ""), 40),
            },
            "annotations": {
                "summary": _clean(summary, 300),
                "description": _clean(analysis.get("reasoning", ""), 400),
            },
        }],
    }


async def _post(url: str, payload: dict[str, Any], timeout_s: float) -> None:
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        response = await client.post(url, json=payload)
        response.raise_for_status()


async def notify_if_escalated(
    analysis: dict[str, Any],
    *,
    dry_run: bool,
    confidence_threshold: float,
    listener_url: str,
) -> dict[str, Any] | None:
    """Notify a human if this analysis needs one. Returns a record, or None. Never raises."""
    reason = None
    try:
        reason = escalation_reason(analysis, confidence_threshold=confidence_threshold)
        if reason is None:
            return None

        record: dict[str, Any] = {"reason": reason, "notified": False}
        if not _enabled():
            record["skipped"] = "disabled"
            agent_metrics.record_escalation(reason, "disabled")
            return record

        key = (str(analysis.get("alertname", "unknown")), reason)
        now = time.monotonic()
        last = _last_sent.get(key)
        if last is not None and now - last < _env_float("ESCALATION_NOTIFY_COOLDOWN_S", 3600):
            record["deduplicated"] = True
            agent_metrics.record_escalation(reason, "deduplicated")
            return record

        timeout_s = _env_float("ESCALATION_NOTIFY_TIMEOUT_S", 5)
        payload = build_payload(analysis, reason, dry_run=dry_run)
        # wait_for gives one total deadline (httpx timeouts are per phase).
        await asyncio.wait_for(
            _post(f"{listener_url.rstrip('/')}/notify/humans", payload, timeout_s), timeout_s)

        _last_sent[key] = now
        record["notified"] = True
        agent_metrics.record_escalation(reason, "sent")
        log.info("Escalated to a human: alert=%s reason=%s", key[0], reason)
        return record
    except Exception as exc:  # reporting must never break or drop the incident
        fallbacks.record_fallback("escalation_notify", "not_sent", exc, detail=reason or "")
        try:
            if reason:
                agent_metrics.record_escalation(reason, "failed")
        except Exception:  # pragma: no cover - metrics failure already logged by fallback
            pass
        return {"reason": reason, "notified": False} if reason else None
