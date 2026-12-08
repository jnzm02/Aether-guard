"""
Aether-Guard — read-only investigation tools for the LLM.

Design principle: **the LLM can look, but never touch.** Every tool here only
READS (container logs, Prometheus queries, Docker inspect/events, the incident
store). Write actions (RESTART / SCALE / ROLLBACK) stay exclusively behind
policy.py → remediation.py → verification.py; this module must never import
remediation or call a Docker mutating method. tests/test_investigation_tools.py
enforces that with an AST scan of this file.

Guardrails enforced in code (not only in the prompt):
  - Service names are checked against an allowlist (see monitored_services()).
  - PromQL is never written by the LLM: it picks a template NAME from a fixed table.
  - Every result is passed through secret redaction, then capped at
    TOOL_MAX_OUTPUT_BYTES with an explicit "truncated": true flag.
  - Every call runs under a TOOL_TIMEOUT_S timeout; log filters are literal
    terms, never model-supplied regex (no catastrophic backtracking).
  - Failures come back as {"error": "..."} — a tool never raises into the loop.

Environment variables:
  MONITORED_SERVICES       Extra allowlisted services, comma-separated. Each entry
                           is "name" (container == Prometheus job) or "name=job".
                           TARGET_CONTAINER (with MONITORED_JOB) is always included.
  TOOL_TIMEOUT_S           Per-call timeout in seconds (default 5).
  TOOL_MAX_OUTPUT_BYTES    Per-call output cap in bytes (default 8192).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import httpx
from opentelemetry import trace

import enrichment
import fallbacks
import metrics as agent_metrics
from metric_profiles import metric_expr

log = logging.getLogger("aether-guard.agent.investigation_tools")
tracer = trace.get_tracer("aether-guard.agent.investigation_tools")

TOOL_TIMEOUT_S = float(os.getenv("TOOL_TIMEOUT_S", "5"))
TOOL_MAX_OUTPUT_BYTES = int(os.getenv("TOOL_MAX_OUTPUT_BYTES", "8192"))

MAX_WINDOW_MINUTES = 180
MAX_LOG_LINES = 500
MAX_LOG_LINE_CHARS = 500
MAX_PATTERN_CHARS = 200
MAX_SIMILAR_K = 10
MAX_QUERY_TEXT_CHARS = 2000


class ToolInputError(ValueError):
    """The LLM passed arguments the tool refuses (bad service, template, range …)."""


# ─────────────────────────────────────────────────────────────────────────────
# Allowlist
# ─────────────────────────────────────────────────────────────────────────────

def monitored_services() -> dict[str, str]:
    """
    Return the allowlist as {service/container name: Prometheus job}.

    Reuses the existing single-service config (TARGET_CONTAINER / MONITORED_JOB)
    and extends it with MONITORED_SERVICES. Read at call time so tests and
    reconfiguration take effect without a reload.
    """
    services = {
        os.getenv("TARGET_CONTAINER", "target-service"):
            os.getenv("MONITORED_JOB", "target-service"),
    }
    for entry in os.getenv("MONITORED_SERVICES", "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        name, _, job = entry.partition("=")
        services[name.strip()] = (job or name).strip()
    return services


def _check_service(service: Any) -> str:
    allowed = monitored_services()
    if not isinstance(service, str) or service not in allowed:
        raise ToolInputError(
            f"service {service!r} is not monitored; allowed: {sorted(allowed)}"
        )
    return service


def _check_window(window_minutes: Any) -> int:
    if isinstance(window_minutes, bool) or not isinstance(window_minutes, (int, float)):
        raise ToolInputError("window_minutes must be a number")
    window = int(window_minutes)
    if not 1 <= window <= MAX_WINDOW_MINUTES:
        raise ToolInputError(f"window_minutes must be between 1 and {MAX_WINDOW_MINUTES}")
    return window


# ─────────────────────────────────────────────────────────────────────────────
# Secret redaction
# ─────────────────────────────────────────────────────────────────────────────

_REDACTIONS: list[tuple[re.Pattern[str], str]] = [
    # scheme://user:password@host  → keep user, hide password
    (re.compile(r"(\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s:/@]+:)[^\s@/]+@"), r"\1[REDACTED]@"),
    # Authorization: Bearer xxx / Basic xxx
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 [REDACTED]"),
    # key=value / key: value for secret-looking keys
    (re.compile(
        r"(?i)\b([a-z0-9_-]*(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key"
        r"|private[_-]?key|credentials?|auth)[a-z0-9_-]*)(\"?\s*[=:]\s*\"?)([^\s\"',;&]+)"
    ), r"\1\2[REDACTED]"),
    # Well-known token shapes
    (re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{16,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), "[REDACTED_SLACK_TOKEN]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]+"), "[REDACTED_JWT]"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
]


def redact(text: str) -> str:
    """Mask obvious secrets (tokens, passwords, connection-string credentials)."""
    for pattern, repl in _REDACTIONS:
        text = pattern.sub(repl, text)
    return text


def _redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, list):
        return [_redact_obj(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _redact_obj(v) for k, v in obj.items()}
    return obj


# ─────────────────────────────────────────────────────────────────────────────
# Output size cap
# ─────────────────────────────────────────────────────────────────────────────

def _size(obj: Any) -> int:
    return len(json.dumps(obj, default=str).encode("utf-8"))


def _cap_output(result: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    """
    Shrink `result` to fit max_bytes, setting "truncated": true if anything was cut.

    The largest list in the result is trimmed from the end (tools order their
    lists most-relevant-first, e.g. newest log lines first). If no list can be
    trimmed enough, the whole result is replaced by a truncated JSON preview.
    """
    if _size(result) <= max_bytes:
        return result
    result = dict(result)
    result["truncated"] = True
    while _size(result) > max_bytes:
        list_keys = [k for k, v in result.items() if isinstance(v, list) and v]
        if not list_keys:
            break
        key = max(list_keys, key=lambda k: _size(result[k]))
        result[key] = result[key][: len(result[key]) // 2]
    if _size(result) > max_bytes:
        preview = json.dumps(result, default=str)[: max_bytes // 2]
        result = {"truncated": True, "preview": preview}
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Tool: search_logs
# ─────────────────────────────────────────────────────────────────────────────

def _compile_pattern(pattern: Any) -> list[str] | None:
    """
    Parse the filter into lowercase literal terms ("error|panic" → any of them).

    Deliberately NOT a regex: a model-chosen regex can backtrack catastrophically
    (e.g. "(a|aa)+$") and Python's re cannot be interrupted by a timeout, which
    would freeze the agent's event loop. Substring matching is linear.
    """
    if pattern is None or pattern == "":
        return None
    if not isinstance(pattern, str) or len(pattern) > MAX_PATTERN_CHARS:
        raise ToolInputError(f"pattern must be a string of at most {MAX_PATTERN_CHARS} chars")
    terms = [t.strip().lower() for t in pattern.split("|") if t.strip()]
    if not terms:
        raise ToolInputError("pattern has no search terms")
    return terms


def _filter_lines(lines: list[str], terms: list[str] | None) -> list[str]:
    """Cap line length, keep lines containing any term (case-insensitive), newest first."""
    out = []
    for ln in reversed(lines):
        ln = ln[:MAX_LOG_LINE_CHARS]
        if terms is None or any(t in ln.lower() for t in terms):
            out.append(ln)
    return out


async def search_logs(
    service: str,
    window_minutes: int,
    pattern: str | None = None,
    max_lines: int = 200,
) -> dict[str, Any]:
    """Container logs for an allowlisted service, optional term filter, newest first."""
    container = _check_service(service)
    window = _check_window(window_minutes)
    terms = _compile_pattern(pattern)
    if isinstance(max_lines, bool) or not isinstance(max_lines, int) or max_lines < 1:
        raise ToolInputError("max_lines must be a positive integer")
    max_lines = min(max_lines, MAX_LOG_LINES)

    # Read a bounded tail of the window, filter, then return newest first.
    lines = await asyncio.get_running_loop().run_in_executor(
        None, enrichment.read_container_logs, container, window, MAX_LOG_LINES * 4
    )
    newest_first = await asyncio.get_running_loop().run_in_executor(
        None, _filter_lines, lines, terms
    )
    return {
        "service": service,
        "window_minutes": window,
        "pattern": pattern,
        "lines_scanned": len(lines),
        "lines_matched": len(newest_first),
        "lines": newest_first[:max_lines],
    }


# ─────────────────────────────────────────────────────────────────────────────
# Tool: query_metric
# ─────────────────────────────────────────────────────────────────────────────

def _metric_templates(job: str) -> dict[str, str | None]:
    """
    The ONLY PromQL the LLM can cause to run. {job} is substituted from the
    allowlist, never from model output.
    """
    return {
        "error_rate": (
            f'sum(rate(aether_guard_http_requests_total{{job="{job}",status_code=~"5.."}}[1m]))'
            f' / clamp_min(sum(rate(aether_guard_http_requests_total{{job="{job}"}}[1m])), 1e-9)'
        ),
        "latency_p99": (
            "histogram_quantile(0.99, sum(rate("
            f'aether_guard_http_request_duration_seconds_bucket{{job="{job}"}}[1m])) by (le))'
        ),
        "memory_bytes": metric_expr("heap_inuse_bytes", job),
        "restarts": f'changes(process_start_time_seconds{{job="{job}"}}[5m])',
        "goroutines": metric_expr("goroutine_count", job),
    }


METRIC_TEMPLATE_NAMES = ("error_rate", "latency_p99", "memory_bytes", "restarts", "goroutines")
_MAX_POINTS_RETURNED = 30


async def query_metric(template: str, service: str, window_minutes: int) -> dict[str, Any]:
    """Run one allowlisted PromQL template over a window; return a trend summary."""
    _check_service(service)
    window = _check_window(window_minutes)
    if template not in METRIC_TEMPLATE_NAMES:
        raise ToolInputError(f"unknown template {template!r}; allowed: {list(METRIC_TEMPLATE_NAMES)}")
    job = monitored_services()[service]
    expr = _metric_templates(job)[template]
    if expr is None:
        return {"service": service, "template": template,
                "error": f"template {template!r} is not available for this runtime"}

    end = time.time()
    start = end - window * 60
    step = max(15, (window * 60) // 120)  # ≤ ~120 points from Prometheus
    async with httpx.AsyncClient(timeout=TOOL_TIMEOUT_S) as client:
        resp = await client.get(
            f"{enrichment.PROMETHEUS_URL}/api/v1/query_range",
            params={"query": expr, "start": start, "end": end, "step": step},
        )
        resp.raise_for_status()
        data = resp.json().get("data", {}).get("result", [])

    points: list[tuple[float, float]] = []
    if data:
        for ts, val in data[0].get("values", []):
            try:
                v = float(val)
            except (TypeError, ValueError):
                continue
            if v == v:  # drop NaN
                points.append((float(ts), v))

    if not points:
        return {"service": service, "template": template, "window_minutes": window,
                "points": [], "summary": "no data"}

    values = [v for _, v in points]
    stride = max(1, len(points) // _MAX_POINTS_RETURNED)
    sampled = points[::stride][-_MAX_POINTS_RETURNED:]
    if sampled[-1] != points[-1]:
        sampled.append(points[-1])
    return {
        "service": service,
        "template": template,
        "window_minutes": window,
        "first": values[0],
        "last": values[-1],
        "min": min(values),
        "max": max(values),
        "change": values[-1] - values[0],
        "points": [
            [datetime.fromtimestamp(ts, timezone.utc).strftime("%H:%M:%S"), round(v, 6)]
            for ts, v in sampled
        ],
    }


# ─────────────────────────────────────────────────────────────────────────────
# Tool: recent_changes
# ─────────────────────────────────────────────────────────────────────────────

_INTERESTING_EVENTS = {"create", "start", "restart", "die", "oom", "kill", "stop", "destroy"}


def _read_recent_changes(container: str, window: int) -> dict[str, Any]:
    """Docker inspect + events (both read-only API calls)."""
    client = enrichment._docker_client
    if client is None:
        raise enrichment.LogSourceUnavailable("Docker socket unavailable")

    c = client.containers.get(container)
    attrs = c.attrs or {}
    state = attrs.get("State", {})
    current_image = attrs.get("Config", {}).get("Image")

    now = int(time.time())
    events = client.events(
        since=now - window * 60,
        until=now,
        filters={"type": "container", "container": container},
        decode=True,
    )
    timeline: list[dict[str, Any]] = []
    images_seen: list[str] = []
    for ev in events:
        action = ev.get("Action") or ev.get("status") or ""
        action = action.split(":")[0]
        if action not in _INTERESTING_EVENTS:
            continue
        ev_attrs = ev.get("Actor", {}).get("Attributes", {})
        image = ev_attrs.get("image") or ev.get("from")
        if image and image not in images_seen:
            images_seen.append(image)
        item: dict[str, Any] = {
            "time": datetime.fromtimestamp(ev.get("time", now), timezone.utc).isoformat(),
            "action": action,
            "image": image,
        }
        if "exitCode" in ev_attrs:
            item["exit_code"] = ev_attrs["exitCode"]
        timeline.append(item)

    return {
        "service": container,
        "window_minutes": window,
        "current_image": current_image,
        "image_changed_in_window": len(images_seen) > 1
            or bool(images_seen and current_image and images_seen[-1] != current_image),
        "images_seen": images_seen,
        "restart_count": attrs.get("RestartCount"),
        "started_at": state.get("StartedAt"),
        "oom_killed": state.get("OOMKilled"),
        "status": state.get("Status"),
        "events": list(reversed(timeline)),  # newest first
    }


async def recent_changes(service: str, window_minutes: int) -> dict[str, Any]:
    """Recent container lifecycle events and image changes from the Docker SDK."""
    container = _check_service(service)
    window = _check_window(window_minutes)
    return await asyncio.get_running_loop().run_in_executor(
        None, _read_recent_changes, container, window
    )


# ─────────────────────────────────────────────────────────────────────────────
# Tool: similar_incidents
# ─────────────────────────────────────────────────────────────────────────────

async def similar_incidents(query_text: str, k: int = 5) -> dict[str, Any]:
    """pgvector similarity search over past incidents, including override status."""
    from embedding import generate_embedding
    from incident_storage import get_storage

    if not isinstance(query_text, str) or not query_text.strip():
        raise ToolInputError("query_text must be a non-empty string")
    if isinstance(k, bool) or not isinstance(k, int) or k < 1:
        raise ToolInputError("k must be a positive integer")
    k = min(k, MAX_SIMILAR_K)

    embedding = await generate_embedding(query_text[:MAX_QUERY_TEXT_CHARS])
    async with get_storage() as storage:
        rows = await storage.find_similar_incidents(query_embedding=embedding, limit=k)

    return {
        "k": k,
        "incidents": [
            {
                "incident_id": r.get("incident_id"),
                "trigger": r.get("trigger"),
                "root_cause": r.get("root_cause"),
                "action_taken": r.get("action_taken"),
                "outcome": r.get("outcome"),
                "confidence": r.get("confidence"),
                "override_status": r.get("override_status"),
                "override_reason": r.get("override_reason"),
                "similarity": round(1 - float(r.get("distance", 1.0)), 3),
                "reasoning": (r.get("reasoning") or "")[:300],
            }
            for r in rows
        ],
    }


# ─────────────────────────────────────────────────────────────────────────────
# Registry + guarded executor
# ─────────────────────────────────────────────────────────────────────────────

ToolFn = Callable[..., Awaitable[dict[str, Any]]]

TOOLS: dict[str, ToolFn] = {
    "search_logs": search_logs,
    "query_metric": query_metric,
    "recent_changes": recent_changes,
    "similar_incidents": similar_incidents,
}


def tool_specs() -> list[dict[str, Any]]:
    """Provider-neutral tool definitions (name, description, JSON schema)."""
    services = sorted(monitored_services())
    service_prop = {"type": "string", "enum": services,
                    "description": "Monitored service (container) name."}
    window_prop = {"type": "integer", "minimum": 1, "maximum": MAX_WINDOW_MINUTES,
                   "description": "How many minutes back from now to look."}
    return [
        {
            "name": "search_logs",
            "description": (
                "Read recent container log lines for a monitored service, newest first. "
                "Optionally filter by case-insensitive literal terms separated by '|' "
                "(e.g. 'error|panic|timeout'); this is not a regex. Read-only."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "service": service_prop,
                    "window_minutes": window_prop,
                    "pattern": {"type": "string",
                                "description": "Optional literal terms, '|'-separated (not a regex)."},
                    "max_lines": {"type": "integer", "minimum": 1, "maximum": MAX_LOG_LINES},
                },
                "required": ["service", "window_minutes"],
            },
        },
        {
            "name": "query_metric",
            "description": (
                "Get a time series summary (first/last/min/max + sampled points) for one "
                "predefined metric of a monitored service. You choose a template name; "
                "you cannot write PromQL. Read-only."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "template": {"type": "string", "enum": list(METRIC_TEMPLATE_NAMES)},
                    "service": service_prop,
                    "window_minutes": window_prop,
                },
                "required": ["template", "service", "window_minutes"],
            },
        },
        {
            "name": "recent_changes",
            "description": (
                "List recent container lifecycle events (create/start/restart/die/oom/kill) "
                "and image changes for a monitored service. Use it to spot a recent deploy "
                "or crash loop. Read-only."
            ),
            "input_schema": {
                "type": "object",
                "properties": {"service": service_prop, "window_minutes": window_prop},
                "required": ["service", "window_minutes"],
            },
        },
        {
            "name": "similar_incidents",
            "description": (
                "Semantic search over past incidents. Results include whether a human "
                "overrode the agent's diagnosis (override_status/override_reason). Read-only."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "query_text": {"type": "string", "description": "Describe the symptoms."},
                    "k": {"type": "integer", "minimum": 1, "maximum": MAX_SIMILAR_K},
                },
                "required": ["query_text"],
            },
        },
    ]


async def run_tool(
    name: str,
    arguments: dict[str, Any],
    *,
    timeout_s: float | None = None,
    max_output_bytes: int | None = None,
) -> dict[str, Any]:
    """
    Execute one tool call with every guardrail applied. Never raises.

    Outcomes (metric label): ok | invalid_input | timeout | io_error | internal_error.
    internal_error means a bug in this module; it is logged at ERROR with a
    traceback so it is not silently swallowed, but the investigation continues.
    """
    timeout_s = TOOL_TIMEOUT_S if timeout_s is None else timeout_s
    max_output_bytes = TOOL_MAX_OUTPUT_BYTES if max_output_bytes is None else max_output_bytes
    t0 = time.monotonic()
    outcome = "ok"

    with tracer.start_as_current_span(f"investigation_tool:{name}") as span:
        span.set_attribute("tool.name", name)
        span.set_attribute("tool.arguments", json.dumps(arguments, default=str)[:500])
        try:
            fn = TOOLS.get(name)
            if fn is None:
                raise ToolInputError(f"unknown tool {name!r}; available: {sorted(TOOLS)}")
            if not isinstance(arguments, dict):
                raise ToolInputError("arguments must be a JSON object")
            try:
                coro = fn(**arguments)
            except TypeError as exc:  # unexpected/missing keyword arguments from the model
                raise ToolInputError(f"bad arguments for {name}: {exc}") from exc
            result = await asyncio.wait_for(coro, timeout=timeout_s)
        except ToolInputError as exc:
            outcome, result = "invalid_input", {"error": str(exc)}
        except asyncio.TimeoutError:
            outcome, result = "timeout", {"error": f"{name} timed out after {timeout_s:g}s"}
        except enrichment.SOURCE_IO_ERRORS as exc:
            outcome, result = "io_error", {"error": f"{type(exc).__name__}: {exc}"}
        except Exception as exc:
            # A bug in a tool, not an outage: loud, counted, but the loop continues.
            fallbacks.record_fallback("investigation_tool", "error_result", exc, reason="other",
                                      detail=f"tool {name} raised unexpectedly")
            outcome, result = "internal_error", {"error": f"internal tool error: {type(exc).__name__}"}

        result = _cap_output(_redact_obj(result), max_output_bytes)
        elapsed = time.monotonic() - t0

        span.set_attribute("tool.outcome", outcome)
        span.set_attribute("tool.truncated", bool(result.get("truncated")))
        span.set_attribute("tool.duration_ms", int(elapsed * 1000))
        agent_metrics.record_tool_call(name if name in TOOLS else "unknown", outcome, elapsed)

    return result
