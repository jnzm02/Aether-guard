"""
/notify/humans: alerts about Aether-Guard itself go to a human, never to the agent.
"""
import os
import pathlib
import sys
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import alert_summary  # noqa: E402
import listener  # noqa: E402

REPO = pathlib.Path(__file__).resolve().parents[3]


def self_alert(status="firing") -> dict:
    return {
        "receiver": "aether-guard-humans",
        "status": status,
        "alerts": [{
            "status": status,
            "labels": {
                "alertname": "AetherGuardInvestigationFallback", "severity": "warning",
                "component": "aether-guard-agent", "from_path": "rag_investigation",
                "to_path": "single_call_llm", "reason": "import_error",
                "instance": "agent:8082",
            },
            "annotations": {"summary": "Agent is running on a fallback path"},
        }],
    }


@pytest.fixture
def client(monkeypatch):
    listener.alert_queue.clear()
    monkeypatch.setattr(listener, "TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setattr(listener, "TELEGRAM_CHAT_ID", "42")
    return TestClient(listener.app)


def test_delivers_to_telegram_and_never_enqueues(client, monkeypatch):
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(listener, "send_telegram_message", send)

    resp = client.post("/notify/humans", json=self_alert())

    assert resp.status_code == 200
    assert listener.alert_queue == []  # never reaches the agent
    message, token, chat = send.call_args.args
    assert (token, chat) == ("123:abc", "42")
    assert send.call_args.kwargs["parse_mode"] is None  # label underscores break Markdown
    assert "AetherGuardInvestigationFallback" in message
    assert "reason=import_error" in message
    assert "instance=" not in message  # only the curated labels are shown


def test_unconfigured_returns_503_so_alertmanager_counts_a_failure(client, monkeypatch):
    monkeypatch.setattr(listener, "TELEGRAM_CHAT_ID", "")
    send = AsyncMock()
    monkeypatch.setattr(listener, "send_telegram_message", send)

    resp = client.post("/notify/humans", json=self_alert())

    assert resp.status_code == 503
    send.assert_not_called()
    assert listener.alert_queue == []


def test_delivery_failure_returns_503(client, monkeypatch):
    monkeypatch.setattr(listener, "send_telegram_message", AsyncMock(return_value=False))
    assert client.post("/notify/humans", json=self_alert()).status_code == 503


def test_message_is_bounded():
    payload = self_alert()
    payload["alerts"] = payload["alerts"] * 25
    text = listener.format_human_notification(payload)
    assert "25 alerts" in text
    assert "and 15 more" in text


@pytest.mark.asyncio
async def test_telegram_error_log_never_contains_the_bot_token(monkeypatch, caplog):
    request = httpx.Request("POST", "https://api.telegram.org/botSECRET-TOKEN/sendMessage")
    response = httpx.Response(400, request=request)

    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.post = AsyncMock(return_value=response)
    monkeypatch.setattr(alert_summary.httpx, "AsyncClient", MagicMock(return_value=client))

    ok = await alert_summary.send_telegram_message("hi", "SECRET-TOKEN", "42", parse_mode=None)

    assert ok is False
    assert "SECRET-TOKEN" not in caplog.text
    assert "parse_mode" not in client.post.call_args.kwargs["json"]


@pytest.mark.parametrize("config", ["alertmanager.yml", "alertmanager-direct-webhook.yml"])
def test_self_alerts_route_to_humans_endpoint_not_the_agent(config):
    cfg = yaml.safe_load((REPO / "infra" / "alertmanager" / config).read_text())
    routes = cfg["route"]["routes"]
    idx = next(i for i, r in enumerate(routes) if any("aether-guard-agent" in m for m in r["matchers"]))
    # Only the Watchdog heartbeat may come before it (nothing that could catch
    # a self-alert, like a severity route, may precede it).
    assert all(r["matchers"] == ['alertname="Watchdog"'] for r in routes[:idx])
    first = routes[idx]
    assert first["matchers"] in (['component="aether-guard-agent"'],
                                 ['component=~"aether-guard-agent|aether-guard-platform"'])
    assert first["receiver"] == "aether-guard-humans"
    assert first.get("continue", False) is False

    humans = next(r for r in cfg["receivers"] if r["name"] == "aether-guard-humans")
    urls = [w["url"] for w in humans.get("webhook_configs", [])]
    assert urls == ["http://listener:8081/notify/humans"]


def test_escalation_payload_from_the_agent_is_formatted_with_its_title(client, monkeypatch):
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(listener, "send_telegram_message", send)
    payload = {
        "title": "Aether-Guard escalation [DRY_RUN]",
        "status": "firing",
        "alerts": [{
            "status": "firing",
            "labels": {"alertname": "HighCPU", "severity": "warning", "escalation": "dry_run_recommendation",
                       "action": "RESTART", "root_cause": "cpu_saturation", "rca_method": "rule-based"},
            "annotations": {"summary": "confidence 0.90; remediation dry_run: would restart",
                            "description": "CPU pinned at 98% with normal traffic"},
        }],
    }

    assert client.post("/notify/humans", json=payload).status_code == 200
    assert listener.alert_queue == []  # escalations never reach the agent queue either
    message = send.call_args.args[0]
    lines = message.splitlines()
    assert lines[0] == "🟠 WARNING · HighCPU"  # what a phone preview shows
    assert lines[1] == "Aether-Guard escalation [DRY_RUN]"
    assert "⚠️ Why: confidence 0.90; remediation dry_run: would restart" in message
    assert "📝 Details: CPU pinned at 98% with normal traffic" in message


def test_default_title_is_unchanged_for_alertmanager_payloads():
    assert "Aether-Guard self-monitoring" in listener.format_human_notification(self_alert())


def test_message_fits_telegram_limit_even_with_huge_values():
    alert = {"status": "firing", "labels": {k: "x" * 5000 for k in listener._HUMAN_LABELS},
             "annotations": {"summary": "y" * 5000, "description": "z" * 5000}}
    text = listener.format_human_notification({"title": "t" * 500, "status": "firing",
                                               "alerts": [alert] * 10})
    assert len(text) <= 4000
    assert text.endswith("(truncated, see Alertmanager)")
    assert len(listener.format_human_notification({"status": "firing", "alerts": [alert]})) < 4096


def test_structured_escalation_card():
    payload = {"title": "Aether-Guard escalation", "status": "firing", "alerts": [{
        "status": "firing",
        "labels": {"alertname": "SLOLatencyP99Breach", "severity": "critical",
                   "escalation": "analysis_failed", "action": "IGNORE"},
        "annotations": {"summary": "The agent could not diagnose this alert",
                        "diagnosis": "not available (analysis failed)", "agent_action": "None",
                        "description": "LLM provider rejected the API key",
                        "next_step": "Investigate the alert manually"}}]}
    assert listener.format_human_notification(payload).splitlines() == [
        "🔴 CRITICAL · SLOLatencyP99Breach",
        "Aether-Guard escalation",
        "",
        "⚠️ Why: The agent could not diagnose this alert",
        "🔍 Diagnosis: not available (analysis failed)",
        "🛠 Agent action: None",
        "📝 Details: LLM provider rejected the API key",
        "👉 Next: Investigate the alert manually",
    ]


def test_self_alert_card_shows_summary_and_context_labels():
    text = listener.format_human_notification(self_alert())
    assert text.splitlines()[1] == "Aether-Guard self-monitoring"
    assert "🏷 " in text and "component=aether-guard-agent" in text
    assert "⚠️ Why" not in text  # not an escalation


def test_resolved_alert_is_marked():
    payload = self_alert()
    payload["alerts"][0]["status"] = "resolved"
    assert listener.format_human_notification(payload).splitlines()[0].startswith("✅ ")
    assert "RESOLVED" in listener.format_human_notification(payload).splitlines()[0]
