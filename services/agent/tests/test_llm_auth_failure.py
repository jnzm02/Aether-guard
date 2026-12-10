"""
A rejected API key (401/403) can never succeed on retry. The agent must fail
fast (no retries, no second path), say why in the analysis a human sees, and
record a valid root-cause category.
"""
from unittest.mock import AsyncMock

import anthropic
import httpx
import openai
import pytest

import agent
import escalation

ALERT = {"id": "a1", "labels": {"alertname": "SLOLatencyP99Breach", "severity": "critical"},
         "annotations": {}, "metrics_snapshot": {}, "log_tail": []}


def _auth_error(sdk=anthropic, cls="AuthenticationError", status=401):
    req = httpx.Request("POST", "https://api.example.com/v1/messages")
    resp = httpx.Response(status, request=req, json={"error": {"message": "invalid x-api-key"}})
    return getattr(sdk, cls)("invalid x-api-key", response=resp, body=None)


@pytest.fixture
def no_rules(monkeypatch):
    monkeypatch.setattr(agent, "_rule_engine", None)          # force the LLM path
    monkeypatch.setattr(agent.asyncio, "sleep", AsyncMock())  # no real backoff


@pytest.mark.asyncio
@pytest.mark.parametrize("err", [
    _auth_error(),
    _auth_error(cls="PermissionDeniedError", status=403),
    _auth_error(sdk=openai),
], ids=["anthropic-401", "anthropic-403", "openai-401"])
async def test_rejected_key_is_not_retried(monkeypatch, no_rules, err):
    monkeypatch.setenv("RAG_ENABLED", "false")
    call = AsyncMock(side_effect=err)
    monkeypatch.setattr(agent, "call_llm", call)
    analysis = await agent._analyze_alert_inner(dict(ALERT))
    assert call.await_count == 1
    assert analysis["rca_method"] == "fallback-error"
    assert analysis["action"] == "IGNORE" and analysis["root_cause"] == "unknown"
    assert analysis["failure"] == "llm_auth"
    assert "rejected the API key" in analysis["reasoning"]


@pytest.mark.asyncio
async def test_rag_auth_failure_skips_the_single_call_path(monkeypatch, no_rules):
    monkeypatch.setenv("RAG_ENABLED", "true")
    import investigation_graph
    monkeypatch.setattr(investigation_graph, "run_investigation_graph",
                        AsyncMock(side_effect=_auth_error()))
    call = AsyncMock()
    monkeypatch.setattr(agent, "call_llm", call)
    analysis = await agent._analyze_alert_inner(dict(ALERT))
    call.assert_not_awaited()  # same key, same answer: don't spend 3 more calls
    assert analysis["failure"] == "llm_auth"


@pytest.mark.asyncio
async def test_transient_errors_are_still_retried(monkeypatch, no_rules):
    monkeypatch.setenv("RAG_ENABLED", "false")
    req = httpx.Request("POST", "https://api.example.com")
    call = AsyncMock(side_effect=anthropic.APIConnectionError(request=req))
    monkeypatch.setattr(agent, "call_llm", call)
    analysis = await agent._analyze_alert_inner(dict(ALERT))
    assert call.await_count == 3
    assert analysis["failure"] == "llm_error" and analysis["root_cause"] == "unknown"
    assert "All 3 LLM attempts failed" in analysis["reasoning"]


@pytest.mark.asyncio
async def test_escalation_message_says_why(monkeypatch, no_rules):
    monkeypatch.setenv("RAG_ENABLED", "false")
    monkeypatch.setattr(agent, "call_llm", AsyncMock(side_effect=_auth_error()))
    analysis = await agent._analyze_alert_inner(dict(ALERT))
    assert escalation.escalation_reason(analysis, confidence_threshold=0.6) == "analysis_failed"
    payload = escalation.build_payload(analysis, "analysis_failed", dry_run=True)
    assert "rejected the API key" in payload["alerts"][0]["annotations"]["description"]
    assert payload["alerts"][0]["labels"]["root_cause"] == "unknown"
