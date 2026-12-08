"""
Tests for the RAG investigation graph (investigation_graph.py).

Phase 0 regression tests: the refine step's "extra context" must actually be
gathered when the log/metric sources have data, and the graph must be able to
reach the LLM at all. Docker and Prometheus are mocked at the client layer, so
these tests exercise the real enrichment functions.
"""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import enrichment
import investigation_graph as ig


# ─────────────────────────────────────────────────────────────────────────────
# Helpers: fake Docker + Prometheus layers
# ─────────────────────────────────────────────────────────────────────────────

def _fake_docker_client(log_bytes: bytes) -> MagicMock:
    container = MagicMock()
    container.logs.return_value = log_bytes
    client = MagicMock()
    client.containers.get.return_value = container
    return client


def _prometheus_transport(value: str = "0.42") -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"status": "success",
                  "data": {"resultType": "vector",
                           "result": [{"metric": {}, "value": [0, value]}]}},
        )
    return httpx.MockTransport(handler)


def _patched_async_client(transport: httpx.MockTransport):
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real(*args, **kwargs)
    return factory


SAMPLE_LOGS = (
    b"2026-12-04T10:00:00Z INFO request ok\n"
    b"2026-12-04T10:00:01Z ERROR panic: runtime error: index out of range\n"
    b"2026-12-04T10:00:02Z WARN slow response 2.3s\n"
)

ALERT = {
    "id": "alert-1",
    "labels": {"alertname": "HighErrorRate", "job": "target-service"},
    "annotations": {"description": "error ratio above 5%"},
    "metrics_snapshot": {"error_ratio_5m": 0.12},
    "log_tail": [],
}


# ─────────────────────────────────────────────────────────────────────────────
# Phase 0: extended context is really gathered
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_gather_more_context_returns_extended_logs_when_source_has_data():
    with patch.object(enrichment, "_docker_client", _fake_docker_client(SAMPLE_LOGS)):
        result = await ig.gather_more_context({"alert": ALERT})

    logs = result["additional_context"]["extended_logs"]
    assert logs, "extended_logs must be non-empty when the container has log lines"
    assert "panic: runtime error" in logs


@pytest.mark.asyncio
async def test_gather_more_context_returns_extended_metrics_when_source_has_data():
    with patch.object(enrichment.httpx, "AsyncClient",
                      _patched_async_client(_prometheus_transport("0.42"))):
        result = await ig.gather_more_context({"alert": ALERT})

    metrics = result["additional_context"]["extended_metrics"]
    assert metrics, "extended_metrics must be non-empty when Prometheus returns data"
    assert metrics.get("error_ratio_5m") == pytest.approx(0.42)


@pytest.mark.asyncio
async def test_extended_logs_use_configured_container_not_hardcoded():
    client = _fake_docker_client(SAMPLE_LOGS)
    with patch.object(enrichment, "_docker_client", client), \
         patch.object(enrichment, "TARGET_CONTAINER", "my-payments-api"):
        await ig.gather_more_context({"alert": ALERT})

    client.containers.get.assert_called_with("my-payments-api")


@pytest.mark.asyncio
async def test_extended_logs_degrade_to_none_on_docker_io_error():
    import docker
    client = MagicMock()
    client.containers.get.side_effect = docker.errors.APIError("socket closed")
    with patch.object(enrichment, "_docker_client", client):
        result = await ig.gather_more_context({"alert": ALERT})
    assert result["additional_context"]["extended_logs"] is None


@pytest.mark.asyncio
async def test_extended_metrics_degrade_to_none_when_prometheus_down():
    def handler(request):
        raise httpx.ConnectError("connection refused")
    with patch.object(enrichment.httpx, "AsyncClient",
                      _patched_async_client(httpx.MockTransport(handler))):
        result = await ig.gather_more_context({"alert": ALERT})
    assert result["additional_context"]["extended_metrics"] is None


@pytest.mark.asyncio
async def test_programming_errors_are_not_swallowed():
    """An AttributeError/TypeError is a bug, not an outage: it must surface."""
    with patch.object(ig, "_fetch_logs_since", side_effect=AttributeError("boom")):
        with pytest.raises(AttributeError):
            await ig._gather_extended_logs()


# ─────────────────────────────────────────────────────────────────────────────
# Phase 0: the graph can reach the LLM at all
# ─────────────────────────────────────────────────────────────────────────────

def _llm_result(confidence: float, root_cause: str = "bad_deployment") -> dict:
    return {
        "analysis": "a", "root_cause": root_cause, "confidence": confidence,
        "action": "IGNORE", "reasoning": "r",
    }


@asynccontextmanager
async def _fake_storage():
    storage = MagicMock()
    storage.find_similar_incidents = AsyncMock(return_value=[])
    yield storage


@pytest.mark.asyncio
async def test_graph_runs_end_to_end_with_refinement():
    """
    form_hypothesis/refine_hypothesis must call the agent's real LLM entry point.
    (Before the fix they imported `agent.call_claude`, which no longer exists, so
    every RAG investigation raised ImportError and silently fell back.)
    """
    llm = AsyncMock(side_effect=[_llm_result(0.5), _llm_result(0.9)])
    with patch("agent.call_llm", llm), \
         patch.object(ig, "generate_embedding", AsyncMock(return_value=[0.0] * 4)), \
         patch.object(ig, "get_storage", _fake_storage), \
         patch.object(enrichment, "_docker_client", _fake_docker_client(SAMPLE_LOGS)):
        result = await ig.run_investigation_graph(ALERT)

    assert llm.await_count == 2
    assert result["confidence"] == pytest.approx(0.9)
    assert result["rag_metadata"]["iteration_count"] == 2
    # The refine prompt actually contained the gathered logs.
    refine_prompt = llm.await_args_list[1].args[0]
    assert "panic: runtime error" in refine_prompt


# ─────────────────────────────────────────────────────────────────────────────
# Phase 0: log budget in the refine prompt (replaces 500-char truncation)
# ─────────────────────────────────────────────────────────────────────────────

def test_log_budget_keeps_error_lines_over_older_info_lines():
    lines = [f"INFO line {i} " + "x" * 50 for i in range(300)]
    lines.insert(10, "ERROR database connection refused")  # old error line
    out = ig._budget_log_lines("\n".join(lines), max_lines=20)

    kept = out.splitlines()
    assert len(kept) <= 21  # 20 lines + omission marker
    assert any("database connection refused" in ln for ln in kept)
    # Most recent INFO line kept as well.
    assert any("INFO line 299" in ln for ln in kept)


def test_log_budget_preserves_chronological_order():
    lines = ["INFO a", "ERROR b", "INFO c", "WARN d", "INFO e"]
    out = ig._budget_log_lines("\n".join(lines), max_lines=3)
    kept = [ln for ln in out.splitlines() if not ln.startswith("[")]
    assert kept == ["ERROR b", "WARN d", "INFO e"]


def test_log_budget_passthrough_when_small():
    text = "INFO a\nINFO b"
    assert ig._budget_log_lines(text, max_lines=10) == text


# ─────────────────────────────────────────────────────────────────────────────
# Phase 3: bounded read-only tool loop (INVESTIGATION_TOOLS_ENABLED=true)
# ─────────────────────────────────────────────────────────────────────────────

import json  # noqa: E402

import investigation_loop  # noqa: E402
import investigation_tools  # noqa: E402
from llm_provider import LLMProvider, ToolCall, ToolTurn  # noqa: E402


class FakeToolProvider(LLMProvider):
    """Scripted provider: each script entry is a list of (tool, args) calls or a final dict/str."""

    def __init__(self, script):
        super().__init__("fake")
        self.script = list(script)
        self.turns = 0
        self.seen_messages = []

    async def generate(self, system, user, max_tokens=1024):  # pragma: no cover
        raise AssertionError("tool loop must not use generate()")

    async def generate_with_tools(self, system, messages, tools, max_tokens=2048):
        self.turns += 1
        self.seen_messages = list(messages)
        step = self.script.pop(0) if self.script else [("search_logs", {})]
        if isinstance(step, list):
            calls = [ToolCall(id=f"c{self.turns}_{i}", name=n, arguments=a)
                     for i, (n, a) in enumerate(step)]
            return ToolTurn("", calls, "tool_use", {"role": "assistant", "calls": len(calls)},
                            {"input_tokens": 10, "output_tokens": 5})
        text = step if isinstance(step, str) else json.dumps(step)
        return ToolTurn(text, [], "end_turn", {"role": "assistant", "content": text},
                        {"input_tokens": 10, "output_tokens": 5})

    def user_message(self, text):
        return {"role": "user", "content": text}

    def tool_results_messages(self, results):
        return [{"role": "tool", "id": r.call_id, "content": r.content, "error": r.is_error}
                for r in results]

    def get_provider_name(self):
        return "fake"


def _final(confidence=0.9, action="ROLLBACK", root_cause="bad_deployment", ids=("E1",)):
    return {"analysis": "image changed right before errors", "root_cause": root_cause,
            "confidence": confidence, "action": action, "reasoning": "deploy regression",
            "slo_impact": "availability", "recommended_followup": "check release",
            "evidence_ids": list(ids)}


def _counting_tool(result):
    calls = []

    async def tool(**kwargs):
        calls.append(kwargs)
        return dict(result)
    return tool, calls


SVC = "test-container"


async def _run_with_tools(provider, monkeypatch, tools_patch, initial_conf=0.5):
    monkeypatch.setenv("INVESTIGATION_TOOLS_ENABLED", "true")
    monkeypatch.setenv("TARGET_CONTAINER", SVC)
    llm = AsyncMock(return_value=_llm_result(initial_conf))
    with patch("agent.call_llm", llm), \
         patch("agent.get_llm_provider", return_value=provider), \
         patch.object(ig, "generate_embedding", AsyncMock(return_value=[0.0])), \
         patch.object(ig, "get_storage", _fake_storage), \
         patch.object(ig, "gather_more_context", AsyncMock(side_effect=AssertionError(
             "old context path must not run when tools are enabled"))), \
         patch.dict(investigation_tools.TOOLS, tools_patch):
        return await ig.run_investigation_graph(ALERT), llm


@pytest.mark.asyncio
async def test_tool_loop_follows_lead_and_records_evidence(monkeypatch):
    changes, change_calls = _counting_tool({
        "service": SVC, "window_minutes": 15, "image_changed_in_window": True,
        "restart_count": 1, "oom_killed": False, "events": [{"action": "start"}]})
    logs, _ = _counting_tool({"lines": ["ERROR nil map"], "lines_matched": 1,
                              "lines_scanned": 50, "window_minutes": 10})
    provider = FakeToolProvider([
        [("recent_changes", {"service": SVC, "window_minutes": 15})],
        [("search_logs", {"service": SVC, "window_minutes": 10, "pattern": "error"})],
        _final(ids=["E1"]),
    ])
    result, llm = await _run_with_tools(
        provider, monkeypatch, {"recent_changes": changes, "search_logs": logs})

    assert llm.await_count == 1  # only the initial hypothesis used the single-call path
    assert result["action"] == "ROLLBACK" and result["confidence"] == pytest.approx(0.9)
    assert "evidence_ids" not in result

    # Evidence = what the tool returned (not model text), only the cited call.
    assert [e["evidence_id"] for e in result["evidence"]] == ["E1"]
    ev = result["evidence"][0]
    assert ev["tool"] == "recent_changes"
    assert ev["arguments"] == {"service": SVC, "window_minutes": 15}
    assert "image_changed=True" in ev["summary"]

    meta = result["rag_metadata"]
    assert meta["tools_enabled"] is True
    assert [c["tool"] for c in meta["tool_calls"]] == ["recent_changes", "search_logs"]
    assert meta["tool_calls_used"] == 2 and meta["tool_budget_exhausted"] is False
    assert meta["llm_usage"]["llm_calls"] == 3
    assert change_calls == [{"service": SVC, "window_minutes": 15}]


@pytest.mark.asyncio
async def test_tool_loop_stops_at_call_budget_and_finalizes(monkeypatch):
    monkeypatch.setattr(investigation_loop, "MAX_TOOL_CALLS", 6)
    tool, calls = _counting_tool({"lines": [], "lines_matched": 0, "lines_scanned": 0,
                                  "window_minutes": 5})
    args = {"service": SVC, "window_minutes": 5}
    # Two turns of 4 calls each (8 requested, budget 6), then the answer once told to stop.
    provider = FakeToolProvider([[("search_logs", args)] * 4, [("search_logs", args)] * 4,
                                 _final(0.8, ids=["E6", "E7"])])
    result, _ = await _run_with_tools(provider, monkeypatch, {"search_logs": tool})

    assert len(calls) == 6, "tool calls beyond the budget must not execute"
    meta = result["rag_metadata"]
    assert meta["tool_calls_used"] == 6 and meta["tool_budget_exhausted"] is True
    assert len(meta["tool_calls"]) == 6
    # E7 was never executed, so it cannot appear as evidence.
    assert [e["evidence_id"] for e in result["evidence"]] == ["E6"]
    # Over-budget calls got an explicit error result, and the model was told to stop.
    tool_msgs = [m for m in provider.seen_messages if m.get("role") == "tool"]
    assert sum(m["error"] for m in tool_msgs) == 2
    assert investigation_loop.BUDGET_EXHAUSTED_MSG in provider.seen_messages[-1]["content"]


@pytest.mark.asyncio
async def test_tool_loop_wall_clock_budget(monkeypatch):
    monkeypatch.setattr(investigation_loop, "TOOL_BUDGET_S", 0.3)

    async def slow(**kwargs):
        await asyncio.sleep(0.2)
        return {"lines": [], "lines_matched": 0, "lines_scanned": 0, "window_minutes": 5}
    args = {"service": SVC, "window_minutes": 5}
    # Call 1 takes 0.2s, call 2 hits the remaining-budget timeout, then the loop
    # stops and the model answers on its finalize turn.
    provider = FakeToolProvider([[("search_logs", args)], [("search_logs", args)],
                                 _final(0.8, ids=[])])
    result, _ = await _run_with_tools(provider, monkeypatch, {"search_logs": slow})

    meta = result["rag_metadata"]
    assert meta["tool_budget_exhausted"] is True
    assert meta["tool_calls_used"] == 2
    assert "timed out" in meta["tool_calls"][1]["summary"]
    assert result["confidence"] == pytest.approx(0.8)
    assert result["evidence"] == []


@pytest.mark.asyncio
async def test_tool_loop_keeps_previous_hypothesis_when_no_valid_answer(monkeypatch):
    provider = FakeToolProvider(["not json", "still not json", "nope"])
    result, _ = await _run_with_tools(provider, monkeypatch, {}, initial_conf=0.5)
    # Initial hypothesis (confidence 0.5, IGNORE) stands; nothing invented.
    assert result["confidence"] == pytest.approx(0.5)
    assert result["action"] == "IGNORE"
    assert result["evidence"] == []


@pytest.mark.asyncio
async def test_tool_loop_answer_still_passes_confidence_gate(monkeypatch):
    """A low-confidence RESTART from the tool loop is downgraded like any LLM answer."""
    provider = FakeToolProvider([_final(confidence=0.3, action="RESTART",
                                        root_cause="memory_leak", ids=[])])
    result, _ = await _run_with_tools(provider, monkeypatch, {})
    assert result["action"] == "IGNORE"
    assert "Agent override" in result["reasoning"]


@pytest.mark.asyncio
async def test_tool_loop_cannot_reach_write_actions(monkeypatch):
    """Unknown tools (e.g. a 'restart') are refused; remediation is never invoked."""
    provider = FakeToolProvider([
        [("restart_container", {"service": SVC}), ("execute_action", {"action": "RESTART"})],
        _final(0.9, action="IGNORE", root_cause="unknown", ids=["E1", "E2"]),
    ])
    with patch("remediation.execute_action", AsyncMock(
            side_effect=AssertionError("remediation reached from tool loop"))):
        result, _ = await _run_with_tools(provider, monkeypatch, {})
    calls = result["rag_metadata"]["tool_calls"]
    assert all(not c["ok"] and "unknown tool" in c["summary"] for c in calls)


@pytest.mark.asyncio
async def test_tools_disabled_uses_old_context_path(monkeypatch):
    monkeypatch.setenv("INVESTIGATION_TOOLS_ENABLED", "false")
    llm = AsyncMock(side_effect=[_llm_result(0.5), _llm_result(0.9)])
    with patch("agent.call_llm", llm), \
         patch("agent.get_llm_provider", side_effect=AssertionError("no tool loop")), \
         patch.object(ig, "generate_embedding", AsyncMock(return_value=[0.0])), \
         patch.object(ig, "get_storage", _fake_storage), \
         patch.object(enrichment, "_docker_client", _fake_docker_client(SAMPLE_LOGS)):
        result = await ig.run_investigation_graph(ALERT)
    assert result["rag_metadata"]["tools_enabled"] is False
    assert "evidence" not in result
    assert llm.await_count == 2


def test_postmortem_renders_investigation_evidence():
    import postmortem
    analysis = {
        "alert_id": "a1", "alertname": "HighErrorRate", "analysis": "x",
        "root_cause": "bad_deployment", "confidence": 0.9, "action": "ROLLBACK",
        "reasoning": "r", "rca_method": "rag-investigation", "analyzed_at": "2026-12-04T10:00:00+00:00",
        "evidence": [{"evidence_id": "E1", "tool": "recent_changes",
                      "arguments": {"service": SVC}, "summary": "image_changed=True | x"}],
        "rag_metadata": {"tools_enabled": True, "tool_calls": [{}, {}],
                         "tool_budget_exhausted": False},
    }
    md = postmortem.generate(analysis)
    assert "## Investigation Evidence" in md
    assert "1 cited of 2 made" in md
    assert "image_changed=True \\| x" in md

    analysis["rag_metadata"] = {}
    assert "Investigation Evidence" not in postmortem.generate(analysis)


def test_similar_incidents_prompt_labels_follow_outcome():
    """Rolled-back or failed precedents must not be presented as successful fixes."""
    base = {"trigger": "HighErrorRate", "root_cause": "memory_leak", "confidence": 0.9,
            "action_taken": "RESTART", "reasoning": "r", "distance": 0.1,
            "override_status": "none", "override_reason": None}
    text = ig._format_similar_incidents_for_prompt([
        {**base, "outcome": "rolled_back"},
        {**base, "outcome": "auto_resolved"},
        {**base, "outcome": "ignored"},
    ])
    blocks = text.split("\n\n")
    assert "did NOT fix" in text and "rolled_back" in text
    assert text.count("verified resolved") == 1
    assert "successfully resolved" not in text
    assert "not a verified fix" in blocks[-1] or "not a verified fix" in text
