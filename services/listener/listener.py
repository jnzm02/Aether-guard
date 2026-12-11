#!/usr/bin/env python3
"""
Aether-Guard Alert Listener — Phase 2

Responsibilities:
  1. Receive Alertmanager webhook POSTs at POST /webhook
  2. Enrich each alert with:
       - A snapshot of key Prometheus metrics at alert-fire time
       - The last 100 log lines from the target-service container
  3. Store enriched alerts in an in-memory queue
  4. Expose the queue at GET /alerts for the Phase 3 AI Agent to consume

Queue lifecycle:
  pending  → AI Agent picks it up  → processed_by_ai=True  → ACKed via POST /alerts/{id}/ack
"""

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

import docker
import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from alert_summary import send_daily_summary, send_telegram_message
from watchdog import Watchdog
import tracing  # OpenTelemetry setup
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

# ─────────────────────────────────────────────────────────────────────────────
# Logging
# ─────────────────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s — %(message)s",
)
log = logging.getLogger("aether-guard.listener")

# ─────────────────────────────────────────────────────────────────────────────
# OpenTelemetry Tracing
# ─────────────────────────────────────────────────────────────────────────────
tracer = tracing.init_tracing()
tracing.instrument_httpx()  # Auto-instrument httpx for Prometheus queries
log.info("Distributed tracing initialized (Tempo backend)")

# ─────────────────────────────────────────────────────────────────────────────
# Config (injectable via environment variables)
# ─────────────────────────────────────────────────────────────────────────────
PROMETHEUS_URL     = os.getenv("PROMETHEUS_URL",     "http://prometheus:9090")
TARGET_CONTAINER   = os.getenv("TARGET_CONTAINER",   "target-service")
MAX_QUEUE_SIZE     = int(os.getenv("MAX_QUEUE_SIZE", "500"))
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID   = os.getenv("TELEGRAM_CHAT_ID",   "")
# Dead man's switch for Prometheus → Alertmanager (see watchdog.py). Off unless
# set: only deployments that route the Watchdog alert to /watchdog enable it
# (docker compose does; the k8s manifests do not yet).
WATCHDOG_TIMEOUT_SECONDS = float(os.getenv("WATCHDOG_TIMEOUT_SECONDS", "0"))
watchdog = Watchdog(WATCHDOG_TIMEOUT_SECONDS)

# ────────────────────────────────────────────────────────────────────────────
# App
# ─────────────────────────────────────────────────────────────────────────────
_LISTENER_DESCRIPTION = """
## Alertmanager Webhook Receiver

The Listener is the ingestion layer of Aether-Guard. It:

1. Receives Alertmanager webhook payloads at **POST /webhook**
2. Enriches each alert with a **Prometheus metrics snapshot** and the last **100 log lines** from the target container
3. Queues enriched alerts for the AI Agent to poll

### Alert lifecycle
```
firing → enriched → queued → agent polls → ack'd (processed=true)
```
"""

_LISTENER_TAGS = [
    {
        "name": "alertmanager",
        "description": "Alertmanager webhook endpoint — receives firing/resolved alerts.",
    },
    {
        "name": "alerts",
        "description": "Alert queue management — list, retrieve, and acknowledge alerts.",
    },
    {
        "name": "observability",
        "description": "Health checks and Prometheus snapshot diagnostics.",
    },
]

# ─────────────────────────────────────────────────────────────────────────────
# Cron scheduler for daily alert summary
# 

scheduler: AsyncIOScheduler | None = None


async def send_daily_summary_job() -> None:
    """Background job: send daily alert summary at 12:00 UTC."""
    log.info("📊 Sending daily alert summary...")
    await send_daily_summary(alert_queue, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)


async def _tell_humans(message: str) -> bool:
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        log.error("Watchdog message NOT delivered (Telegram not configured):\n%s", message)
        return False
    return await send_telegram_message(message, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, parse_mode=None)


async def watchdog_check_job() -> None:
    """Every minute: report once if Watchdog heartbeats have stopped."""
    message = watchdog.check()
    if message is None:
        return
    log.error("Monitoring pipeline silent: no Watchdog heartbeat for %.0fs", WATCHDOG_TIMEOUT_SECONDS)
    # Retry next minute if Telegram is configured but the send failed; when it is
    # not configured, the ERROR log above is all we can do (don't repeat it).
    if not await _tell_humans(message) and TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        watchdog.delivery_failed()


@asynccontextmanager
async def lifespan(app_instance: FastAPI):
    """Manage application lifecycle — start/stop scheduler."""
    global scheduler

    # Startup
    scheduler = AsyncIOScheduler()
    # Schedule job for 12:00 UTC daily
    scheduler.add_job(send_daily_summary_job, "cron", hour=12, minute=0, second=0)
    scheduler.start()
    log.info("⏰ Daily summary scheduler started (12:00 UTC)")
    if watchdog.enabled:
        scheduler.add_job(watchdog_check_job, "interval", minutes=1)
        log.info("🐕 Watchdog armed: expecting a heartbeat at least every %.0fs", WATCHDOG_TIMEOUT_SECONDS)

    yield  # App is running

    # Shutdown
    if scheduler and scheduler.running:
        scheduler.shutdown()
        log.info("⏰ Scheduler shutdown")


app = FastAPI(
    title="Aether-Guard Alert Listener",
    description=_LISTENER_DESCRIPTION,
    version="1.1.0",
    contact={
        "name": "Aether-Guard on GitHub",
        "url": "https://github.com/jnzm02/Aether-guard",
    },
    license_info={"name": "MIT"},
    openapi_tags=_LISTENER_TAGS,
    lifespan=lifespan,
)

# Instrument FastAPI for automatic span creation (excludes health/metrics endpoints)
tracing.instrument_fastapi(app)

# ─────────────────────────────────────────────────────────────────────────────
# Pydantic models
# ─────────────────────────────────────────────────────────────────────────────

class AlertLabel(BaseModel):
    alertname: str = Field(..., examples=["SLOErrorBudgetBurnCritical"])
    severity: str = Field(..., examples=["critical"])
    slo: str | None = Field(None, examples=["availability"])


class WebhookAlertItem(BaseModel):
    status: str = Field(..., examples=["firing"])
    labels: dict = Field(default_factory=dict)
    annotations: dict = Field(default_factory=dict)
    startsAt: str = Field(..., examples=["2026-04-02T10:00:00Z"])
    endsAt: str = Field("0001-01-01T00:00:00Z", examples=["0001-01-01T00:00:00Z"])
    generatorURL: str = Field("", examples=["http://prometheus:9090/graph"])
    fingerprint: str = Field("", examples=["abc123def456"])


class WebhookPayload(BaseModel):
    version: str = Field("4", examples=["4"])
    groupKey: str = Field("", examples=["{alertname='SLOErrorBudgetBurnCritical'}"])
    receiver: str = Field("", examples=["aether-guard-webhook"])
    status: str = Field("", examples=["firing"])
    alerts: list[WebhookAlertItem] = Field(default_factory=list)
    groupLabels: dict = Field(default_factory=dict)
    commonLabels: dict = Field(default_factory=dict)
    commonAnnotations: dict = Field(default_factory=dict)
    externalURL: str = Field("", examples=["http://alertmanager:9093"])
    truncatedAlerts: int = Field(0, examples=[0])

    model_config = {"extra": "allow"}


class WebhookResponse(BaseModel):
    received: int = Field(..., examples=[1])
    queued: int = Field(..., examples=[1])
    skipped: int = Field(..., examples=[0])


class AckPayload(BaseModel):
    analysis: str = Field(..., examples=["Error ratio 97% caused by chaos/error injection."])
    action: str = Field(..., examples=["RESTART"])
    confidence: float = Field(..., ge=0.0, le=1.0, examples=[0.92])


class AckResponse(BaseModel):
    id: str = Field(..., examples=["abc12345-dead-beef-0000-000000000000"])
    status: str = Field(..., examples=["ack'd"])


class HealthResponse(BaseModel):
    status: str = Field(..., examples=["ok"])
    service: str = Field(..., examples=["aether-guard/listener"])
    version: str = Field(..., examples=["1.1.0"])
    queue_depth: int = Field(..., examples=[3])
    unprocessed: int = Field(..., examples=[1])
    docker_available: bool = Field(..., examples=[True])


# In-memory alert queue.  Phase 3 AI Agent reads from here.
alert_queue: list[dict[str, Any]] = []

# Docker client (used for log fetching). Fails gracefully if socket unavailable.
try:
    _docker_client = docker.from_env()
    _docker_client.ping()
    log.info("Docker socket connected — log fetching enabled")
except Exception as exc:
    _docker_client = None
    log.warning("Docker socket unavailable (%s) — log lines will be empty", exc)

# ─────────────────────────────────────────────────────────────────────────────
# Prometheus enrichment
# ─────────────────────────────────────────────────────────────────────────────

# Each entry: (human-readable key, PromQL expression)
_KEY_METRICS: list[tuple[str, str]] = [
    (
        "error_ratio_5m",
        'sum(rate(aether_guard_http_requests_total{status_code=~"5.."}[5m]))'
        " / sum(rate(aether_guard_http_requests_total[5m]))",
    ),
    (
        "latency_p99_5m_seconds",
        "histogram_quantile(0.99,"
        " sum(rate(aether_guard_http_request_duration_seconds_bucket[5m])) by (le))",
    ),
    (
        "latency_p50_5m_seconds",
        "histogram_quantile(0.50,"
        " sum(rate(aether_guard_http_request_duration_seconds_bucket[5m])) by (le))",
    ),
    (
        "request_rate_5m_rps",
        "sum(rate(aether_guard_http_requests_total[5m]))",
    ),
    (
        "memleak_bytes_allocated",
        "aether_guard_chaos_memleak_bytes_allocated",
    ),
    (
        "chaos_errors_injected_total",
        "sum(aether_guard_chaos_errors_injected_total)",
    ),
]


async def fetch_prometheus_snapshot() -> dict[str, Any]:
    """Query each golden-signal metric from Prometheus and return a snapshot dict."""
    snapshot: dict[str, Any] = {}
    async with httpx.AsyncClient(timeout=5.0) as client:
        for label, expr in _KEY_METRICS:
            try:
                resp = await client.get(
                    f"{PROMETHEUS_URL}/api/v1/query",
                    params={"query": expr},
                )
                resp.raise_for_status()
                result = resp.json().get("data", {}).get("result", [])
                snapshot[label] = float(result[0]["value"][1]) if result else None
            except Exception as exc:
                log.warning("Prometheus query failed [%s]: %s", label, exc)
                snapshot[label] = None
    return snapshot


# ─────────────────────────────────────────────────────────────────────────────
# Log enrichment
# ─────────────────────────────────────────────────────────────────────────────

def fetch_container_logs(container_name: str, tail: int = 100) -> list[str]:
    """
    Fetch the last `tail` log lines from the named Docker container.
    Returns a list of strings.  Fails gracefully — never raises.
    """
    if _docker_client is None:
        return ["[Docker socket unavailable — log fetching disabled]"]
    try:
        container = _docker_client.containers.get(container_name)
        raw: bytes = container.logs(tail=tail, timestamps=True)
        return raw.decode("utf-8", errors="replace").splitlines()
    except docker.errors.NotFound:
        return [f"[container '{container_name}' not found]"]
    except Exception as exc:
        log.warning("Log fetch failed for container '%s': %s", container_name, exc)
        return [f"[log fetch error: {exc}]"]


# ─────────────────────────────────────────────────────────────────────────────
# Alert enrichment pipeline
# ─────────────────────────────────────────────────────────────────────────────

async def enrich_alert(raw: dict, trace_id: str | None = None) -> dict:
    """
    Given a raw Alertmanager alert object, produce an enriched record that
    bundles the alert metadata with a live Prometheus snapshot and log tail.
    This is the data payload the Phase 3 AI Agent will reason over.

    Args:
        raw: Raw alert from Alertmanager webhook
        trace_id: W3C trace ID from current span (for trace correlation)
    """
    # Run Prometheus query and log fetch concurrently.
    metrics_snapshot, log_tail = await asyncio.gather(
        fetch_prometheus_snapshot(),
        asyncio.get_event_loop().run_in_executor(
            None, fetch_container_logs, TARGET_CONTAINER, 100
        ),
    )

    return {
        "id":              str(uuid4()),
        "received_at":     datetime.now(timezone.utc).isoformat(),
        "status":          raw.get("status", "unknown"),   # "firing" | "resolved"
        "labels":          raw.get("labels", {}),
        "annotations":     raw.get("annotations", {}),
        "starts_at":       raw.get("startsAt"),
        "ends_at":         raw.get("endsAt"),
        "generator_url":   raw.get("generatorURL", ""),
        "fingerprint":     raw.get("fingerprint", ""),
        # ── Enrichment ───────────────────────────────────────────────────────
        "metrics_snapshot": metrics_snapshot,
        "log_tail":         log_tail,
        # ── AI Agent state ────────────────────────────────────────────────────
        "processed_by_ai":  False,
        "ai_analysis":      None,
        "action_taken":     None,
        # ── Distributed Tracing (Priority 5) ─────────────────────────────────
        "trace_id":        trace_id,  # W3C trace ID for correlating with Tempo traces
    }


# ─────────────────────────────────────────────────────────────────────────────
# Routes
# ─────────────────────────────────────────────────────────────────────────────

@app.post(
    "/webhook",
    status_code=202,
    tags=["alertmanager"],
    summary="Receive Alertmanager webhook payload",
    responses={
        202: {"description": "Alerts received and queued for AI Agent processing"},
        422: {"description": "Invalid payload structure"},
    },
)
async def receive_webhook(request: Request):
    """
    Alertmanager webhook endpoint.
    Payload schema: https://prometheus.io/docs/alerting/latest/configuration/#webhook_config

    Alertmanager sends a single POST per group-interval with a batch of alerts.
    We enrich each alert concurrently and append to the queue.

    Priority 5: Creates root span for each incoming alert (trace starts here).
    """
    payload = await request.json()
    raw_alerts: list[dict] = payload.get("alerts", [])

    log.info(
        "Webhook received  receiver=%s  status=%s  alerts=%d",
        payload.get("receiver"),
        payload.get("status"),
        len(raw_alerts),
    )

    if not raw_alerts:
        return {"status": "accepted", "enqueued": 0}

    # Trim queue if it would exceed the cap (oldest entries dropped).
    overflow = (len(alert_queue) + len(raw_alerts)) - MAX_QUEUE_SIZE
    if overflow > 0:
        del alert_queue[:overflow]
        log.warning("Alert queue trimmed by %d entries to stay within cap", overflow)

    # Enrich each alert within its own root span for distributed tracing
    enriched = []
    for raw_alert in raw_alerts:
        alertname = raw_alert.get("labels", {}).get("alertname", "unknown")

        # Create ROOT SPAN for this alert (trace begins here)
        # No parent context from Alertmanager - we start the trace
        with tracer.start_as_current_span(
            f"alert_received:{alertname}",
            kind=trace.SpanKind.SERVER,
        ) as span:
            # Capture trace ID for storage
            span_context = span.get_span_context()
            trace_id = format(span_context.trace_id, '032x') if span_context.is_valid else None

            if trace_id:
                log.info("Creating root trace for alert %s: trace_id=%s", alertname, trace_id)

            # Add alert metadata to span
            span.set_attribute("alert.name", alertname)
            span.set_attribute("alert.status", raw_alert.get("status", "unknown"))
            span.set_attribute("alert.severity", raw_alert.get("labels", {}).get("severity", "unknown"))

            try:
                # Enrich alert (creates child spans automatically for httpx calls)
                alert = await enrich_alert(raw_alert, trace_id=trace_id)
                enriched.append(alert)
                span.set_status(Status(StatusCode.OK))
            except Exception as exc:
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                span.record_exception(exc)
                log.error("Failed to enrich alert %s: %s", alertname, exc)
                raise

    # Append enriched alerts to queue
    for alert in enriched:
        alert_queue.append(alert)
        log.info(
            "  ↳ enqueued  id=%s  alertname=%s  status=%s  trace_id=%s",
            alert["id"],
            alert["labels"].get("alertname", "?"),
            alert["status"],
            alert.get("trace_id", "none"),
        )

    return {"status": "accepted", "enqueued": len(enriched)}


# Labels worth showing a human; everything else stays in Alertmanager.
_HUMAN_LABELS = ("alertname", "severity", "escalation", "action", "root_cause", "rca_method",
                 "from_path", "to_path", "reason", "component")
_MAX_HUMAN_ALERTS = 10
_TELEGRAM_MAX_CHARS = 4000


_SEVERITY_ICON = {"critical": "🔴", "error": "🔴", "warning": "🟠", "info": "🔵"}
# Labels worth showing as context when an alert is not an agent escalation
# (Alertmanager self-monitoring alerts carry their facts in labels).
_CONTEXT_LABELS = ("component", "from_path", "to_path", "reason", "service", "namespace")


def _cap(value, limit: int) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _format_alert(alert: dict, subtitle: str | None = None) -> list[str]:
    labels = alert.get("labels", {}) or {}
    ann = alert.get("annotations", {}) or {}
    status = str(alert.get("status", "firing")).lower()
    severity = str(labels.get("severity") or "unknown").lower()
    icon = "✅" if status == "resolved" else _SEVERITY_ICON.get(severity, "⚪")
    head = f"{icon} {_cap(severity.upper(), 20)} · {_cap(labels.get('alertname', 'unknown alert'), 80)}"
    if status == "resolved":
        head += " · RESOLVED"
    lines = [head] + ([subtitle] if subtitle else []) + [""]

    is_escalation = "escalation" in labels
    rows = (
        ("⚠️" if is_escalation else "📋", "Why" if is_escalation else "Summary", ann.get("summary")),
        ("🔍", "Diagnosis", ann.get("diagnosis")),
        ("🛠", "Agent action", ann.get("agent_action")),
        ("📝", "Details", ann.get("description")),
        ("👉", "Next", ann.get("next_step")),
    )
    for icon_, name, value in rows:
        if value:
            lines.append(f"{icon_} {name}: {_cap(value, 400)}")
    if not is_escalation:
        context = ", ".join(f"{k}={_cap(labels[k], 80)}" for k in _CONTEXT_LABELS if labels.get(k))
        if context:
            lines.append(f"🏷 {context}")
    return lines


def format_human_notification(payload: dict) -> str:
    """
    Readable Telegram card(s) for an Alertmanager-shaped payload: a severity
    header per alert, then why a human is needed, the diagnosis, what the agent
    did, details and the next step (rows without data are omitted).
    """
    alerts = payload.get("alerts", []) or []
    title = _cap(payload.get("title") or "Aether-Guard self-monitoring", 80)
    if len(alerts) == 1:
        # The alert line goes first: it is what a phone notification preview shows.
        lines = _format_alert(alerts[0], subtitle=title)
    else:
        lines = [f"{title} · {len(alerts)} alerts"]
        for alert in alerts[:_MAX_HUMAN_ALERTS]:
            lines.append("")
            lines.extend(_format_alert(alert))
    if len(alerts) > _MAX_HUMAN_ALERTS:
        lines.append("")
        lines.append(f"… and {len(alerts) - _MAX_HUMAN_ALERTS} more (see Alertmanager)")
    text = "\n".join(lines)
    # Telegram rejects messages over 4096 chars (→ 503, nothing delivered).
    if len(text) > _TELEGRAM_MAX_CHARS:
        text = text[: _TELEGRAM_MAX_CHARS - 40] + "\n… (truncated, see Alertmanager)"
    return text


@app.post(
    "/notify/humans",
    tags=["alertmanager"],
    summary="Forward alerts about Aether-Guard itself to a human (Telegram)",
    responses={
        200: {"description": "Delivered to Telegram"},
        503: {"description": "Telegram not configured or delivery failed (Alertmanager will retry)"},
    },
)
async def notify_humans(request: Request):
    """
    Receiver for alerts about the agent itself (component="aether-guard-agent")
    and for the agent's own escalations (incidents it hands back to a human).

    These alerts must never reach the agent: this endpoint does NOT enqueue
    anything into alert_queue. It only forwards a plain-text summary to Telegram.
    On failure it returns 503 so Alertmanager records a failed notification
    (alertmanager_notifications_failed_total) instead of dropping it silently.
    """
    payload = await request.json()
    message = format_human_notification(payload)
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        log.error("Self-monitoring alert NOT delivered: TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID unset\n%s",
                  message)
        raise HTTPException(status_code=503, detail="human notifier not configured")
    if not await send_telegram_message(message, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, parse_mode=None):
        raise HTTPException(status_code=503, detail="human notification delivery failed")
    return {"status": "delivered", "alerts": len(payload.get("alerts", []) or [])}


@app.post(
    "/watchdog",
    tags=["alertmanager"],
    summary="Heartbeat from the always-firing Watchdog alert (dead man's switch)",
)
async def watchdog_heartbeat():
    """
    Alertmanager delivers the Watchdog alert here every 5 minutes. Nothing is
    enqueued. If heartbeats stop, the listener's 1-minute check tells a human
    that Prometheus/Alertmanager is down; the first heartbeat after that sends
    a recovery message.
    """
    recovery = watchdog.beat()
    if recovery:
        log.info("Watchdog heartbeats resumed")
        await _tell_humans(recovery)
    return {"status": "ok", "beats": watchdog.beats, "enabled": watchdog.enabled}


@app.get(
    "/alerts",
    tags=["alerts"],
    summary="List queued alerts",
    responses={
        200: {
            "description": "All alerts in the queue, optionally filtered to unprocessed only",
            "content": {
                "application/json": {
                    "example": {
                        "alerts": [
                            {
                                "id": "abc12345",
                                "alertname": "SLOErrorBudgetBurnCritical",
                                "status": "firing",
                                "processed": False,
                            }
                        ],
                        "total": 1,
                        "unprocessed": 1,
                    }
                }
            },
        }
    },
)
async def list_alerts(unprocessed_only: bool = False):
    """
    Return all enriched alerts.  Phase 3 AI Agent polls this endpoint.

    Query params:
      unprocessed_only=true — return only alerts not yet handled by the AI Agent
    """
    result = alert_queue if not unprocessed_only else [
        a for a in alert_queue if not a["processed_by_ai"]
    ]
    return {
        "alerts": result,
        "total":  len(alert_queue),
        "pending": sum(1 for a in alert_queue if not a["processed_by_ai"]),
    }


@app.get(
    "/alerts/{alert_id}",
    tags=["alerts"],
    summary="Get a specific alert by ID",
    responses={
        200: {"description": "Full enriched alert record including metrics snapshot and log tail"},
        404: {"description": "Alert not found"},
    },
)
async def get_alert(alert_id: str):
    """Fetch a single enriched alert by its UUID."""
    for alert in alert_queue:
        if alert["id"] == alert_id:
            return alert
    raise HTTPException(status_code=404, detail=f"Alert {alert_id!r} not found")


@app.post(
    "/alerts/{alert_id}/ack",
    tags=["alerts"],
    summary="Acknowledge an alert (mark as processed by agent)",
    response_model=AckResponse,
    responses={
        200: {"description": "Alert marked as processed"},
        404: {"description": "Alert not found"},
    },
)
async def acknowledge_alert(alert_id: str, request: Request):
    """
    Called by the Phase 3 AI Agent once it has processed an alert.
    Accepts a JSON body with the agent's analysis result.
    """
    body = await request.json()
    for alert in alert_queue:
        if alert["id"] == alert_id:
            alert["processed_by_ai"] = True
            alert["ai_analysis"]     = body.get("analysis")
            alert["action_taken"]    = body.get("action")
            log.info("Alert %s acknowledged — action=%s", alert_id, body.get("action"))
            return {"id": alert_id, "status": "ack'd"}
    raise HTTPException(status_code=404, detail=f"Alert {alert_id!r} not found")


@app.get(
    "/metrics-snapshot",
    tags=["observability"],
    summary="Fetch current Prometheus metrics snapshot",
    responses={
        200: {"description": "Latest Prometheus metrics for the target service"},
    },
)
async def current_metrics():
    """
    Convenience endpoint: live Prometheus metric snapshot without needing an alert.
    Useful for the AI Agent to get current state on demand.
    """
    return await fetch_prometheus_snapshot()


@app.get(
    "/health",
    tags=["observability"],
    summary="Listener health check",
    response_model=HealthResponse,
    responses={200: {"description": "Listener is running and ready to receive alerts"}},
)
async def health():
    return {
        "status":           "ok",
        "service":          "aether-guard/listener",
        "version":          "1.1.0",
        "queue_depth":      len(alert_queue),
        "unprocessed":      sum(1 for a in alert_queue if not a["processed_by_ai"]),
        "docker_available": _docker_client is not None,
    }
