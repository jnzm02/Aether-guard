"""
Every degraded investigation path must be visible: counted in
aether_guard_investigation_fallback_total{from_path,to_path,reason}, logged at
ERROR (with traceback when there is an exception), and attached to the analysis.

One test per fallback point, each forcing the real failure, plus a regression
test that reproduces the original silent bug (ImportError inside the graph).
"""

import asyncio
import importlib.util
import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import docker
import httpx
import openai
import pytest

import agent
import enrichment
import fallbacks
import incident_report
import investigation_graph as ig
import investigation_loop
import investigation_tools
import metrics
from llm_provider import LLMProvider, ToolTurn

FALLBACK_LOGGER = "aether-guard.agent.fallbacks"


def count(from_path: str, to_path: str, reason: str) -> float:
    return metrics.investigation_fallback_total.labels(
        from_path=from_path, to_path=to_path, reason=reason)._value.get()


class Delta:
    """Counter delta for one label set across a block."""

    def __init__(self, from_path, to_path, reason):
        self.labels = (from_path, to_path, reason)

    def __enter__(self):
        self.before = count(*self.labels)
        return self

    def __exit__(self, *exc):
        self.value = count(*self.labels) - self.before
        return False


def error_logs(caplog, from_path, to_path):
    return [r for r in caplog.records
            if r.name == FALLBACK_LOGGER and r.levelno == logging.ERROR
            and f"{from_path} → {to_path}" in r.getMessage()]


VALID = ('{"analysis": "a", "root_cause": "memory_leak", "confidence": 0.9, '
         '"action": "IGNORE", "reasoning": "r"}')

ALERT = {
    "id": "fb-1",
    "labels": {"alertname": "UnknownThing", "severity": "warning"},
    "annotations": {"description": "x"},
    "metrics_snapshot": {},
    "log_tail": [],
    "status": "firing",
}


@pytest.fixture
def fast_retries(monkeypatch):
    """Skip the single-call path's retry back-off (agent.asyncio is the asyncio module)."""
    real_sleep = asyncio.sleep

    async def fast(delay, *a, **k):
        return await real_sleep(0)
    monkeypatch.setattr(agent.asyncio, "sleep", fast)


@pytest.fixture
def caplog_error(caplog):
    caplog.set_level(logging.ERROR, logger=FALLBACK_LOGGER)
    return caplog


# ─────────────────────────────────────────────────────────────────────────────
# classify(): reason labels
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("exc,reason", [
    (ImportError("x"), "import_error"),
    (ModuleNotFoundError("x"), "import_error"),
    (asyncio.TimeoutError(), "timeout"),
    (httpx.ReadTimeout("x"), "timeout"),
    (httpx.ConnectError("x"), "io_error"),
    (OSError("x"), "io_error"),
    (docker.errors.APIError("x"), "io_error"),
    (ValueError("x"), "validation_error"),
    (openai.APIError("x", request=httpx.Request("GET", "http://x"), body=None), "llm_error"),
    (RuntimeError("x"), "other"),
    (None, "other"),
])
def test_classify(exc, reason):
    assert fallbacks.classify(exc) == reason


def test_record_fallback_never_puts_messages_in_labels(caplog_error):
    secret = "password=hunter2 at db:5432"
    with Delta("rules", "llm", "other") as d:
        fallbacks.record_fallback("rules", "llm", RuntimeError(secret))
    assert d.value == 1
    for metric in metrics.investigation_fallback_total.collect():
        for sample in metric.samples:
            assert secret not in str(sample.labels)
    rec = error_logs(caplog_error, "rules", "llm")[-1]
    assert rec.exc_info is not None  # traceback attached


def test_unknown_reason_is_coerced_to_other():
    with Delta("rules", "llm", "other") as d:
        fallbacks.record_fallback("rules", "llm", reason="free text from somewhere")
    assert d.value == 1


# ─────────────────────────────────────────────────────────────────────────────
# Regression: the original silent bug
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_regression_graph_import_error_is_counted_not_silent(monkeypatch, caplog_error):
    """
    Reproduce ac78201: a graph node does `from agent import call_claude` (the
    function was renamed). Before, analyze_alert swallowed it at WARNING with no
    signal. Now it is counted, logged at ERROR and recorded on the analysis.
    """
    async def form_hypothesis_like_before(state):
        from agent import call_claude  # noqa: F401  — the original, broken import
        return {}

    monkeypatch.setenv("RAG_ENABLED", "true")
    monkeypatch.setattr(ig, "form_hypothesis", form_hypothesis_like_before)
    monkeypatch.setattr(ig, "_graph", None)  # recompile with the broken node
    monkeypatch.setattr(ig, "generate_embedding", AsyncMock(return_value=[0.0]))

    @asynccontextmanager
    async def storage():
        s = MagicMock()
        s.find_similar_incidents = AsyncMock(return_value=[])
        yield s
    monkeypatch.setattr(ig, "get_storage", storage)

    with patch("agent._rule_engine", None), \
         patch("agent.call_llm", AsyncMock(return_value=agent._parse_and_validate(VALID))), \
         Delta("rag_investigation", "single_call_llm", "import_error") as d:
        analysis = await agent.analyze_alert(dict(ALERT))
    monkeypatch.setattr(ig, "_graph", None)

    assert d.value == 1
    assert error_logs(caplog_error, "rag_investigation", "single_call_llm")
    assert analysis["rca_method"] == "llm-assisted"
    assert {"from_path": "rag_investigation", "to_path": "single_call_llm",
            "reason": "import_error", "error_type": "ImportError"} in analysis["investigation_fallbacks"]
    # And the incident report says so.
    report = incident_report.build_report(analysis)
    assert report.investigation_fallbacks == analysis["investigation_fallbacks"]
    assert "rag_investigation → single_call_llm (import_error)" in \
        incident_report.render_summary_table(report)


# ─────────────────────────────────────────────────────────────────────────────
# agent.py fallback points
# ─────────────────────────────────────────────────────────────────────────────

def test_v2_import_failure_is_counted(monkeypatch, caplog_error):
    """Load agent.py as a probe module with `rules` unimportable → V1 mode."""
    monkeypatch.setitem(sys.modules, "rules", None)
    spec = importlib.util.spec_from_file_location(
        "agent_v1_probe", Path(agent.__file__))
    probe = importlib.util.module_from_spec(spec)
    with Delta("v2_hybrid", "v1_llm_only", "import_error") as d:
        spec.loader.exec_module(probe)
    assert probe.V2_ENABLED is False
    assert d.value == 1
    assert error_logs(caplog_error, "v2_hybrid", "v1_llm_only")


def test_root_cause_contract_unenforced_is_counted(monkeypatch, caplog_error):
    monkeypatch.setitem(sys.modules, "policy", None)
    with Delta("root_cause_contract", "unenforced", "import_error") as d:
        agent._parse_and_validate(VALID)
    assert d.value == 1
    assert error_logs(caplog_error, "root_cause_contract", "unenforced")


@pytest.mark.asyncio
async def test_rule_engine_failure_is_counted(monkeypatch, caplog_error):
    monkeypatch.setenv("RAG_ENABLED", "false")
    engine = MagicMock()
    engine.analyze = AsyncMock(side_effect=RuntimeError("rule bug"))
    with patch("agent._rule_engine", engine), \
         patch("agent.call_llm", AsyncMock(return_value=agent._parse_and_validate(VALID))), \
         Delta("rules", "llm", "other") as d:
        analysis = await agent.analyze_alert(dict(ALERT))
    assert d.value == 1
    assert error_logs(caplog_error, "rules", "llm")
    assert analysis["investigation_fallbacks"][0]["from_path"] == "rules"


@pytest.mark.asyncio
async def test_single_call_rejected_answers_retry_then_safe_ignore(monkeypatch, caplog_error, fast_retries):
    monkeypatch.setenv("RAG_ENABLED", "false")
    with patch("agent._rule_engine", None), \
         patch("agent.call_llm", AsyncMock(side_effect=ValueError("bad json"))), \
         Delta("single_call_llm", "retry", "validation_error") as retry, \
         Delta("single_call_llm", "safe_ignore", "validation_error") as final:
        analysis = await agent.analyze_alert(dict(ALERT))
    assert retry.value == 3 and final.value == 1
    assert analysis["action"] == "IGNORE"
    assert analysis["rca_method"] == "fallback-error"
    assert error_logs(caplog_error, "single_call_llm", "safe_ignore")


@pytest.mark.asyncio
async def test_openai_api_error_is_retried_and_counted(monkeypatch, caplog_error, fast_retries):
    """Before, only anthropic errors were caught: an OpenAI error escaped analyze_alert."""
    monkeypatch.setenv("RAG_ENABLED", "false")
    err = openai.APIConnectionError(request=httpx.Request("POST", "http://x"))
    with patch("agent._rule_engine", None), \
         patch("agent.call_llm", AsyncMock(side_effect=[err, agent._parse_and_validate(VALID)])), \
         Delta("single_call_llm", "retry", "llm_error") as d:
        analysis = await agent.analyze_alert(dict(ALERT))
    assert d.value == 1
    assert analysis["rca_method"] == "llm-assisted"


@pytest.mark.asyncio
async def test_self_alert_is_never_analysed():
    llm = AsyncMock(side_effect=AssertionError("must not call the LLM"))
    alert = {**ALERT, "labels": {"alertname": "AetherGuardInvestigationFallback",
                                 "component": "aether-guard-agent"}}
    with patch("agent.call_llm", llm), \
         patch("agent._rule_engine", MagicMock(analyze=AsyncMock(
             side_effect=AssertionError("must not run rules")))):
        analysis = await agent.analyze_alert(alert)
    assert analysis["action"] == "IGNORE"
    assert analysis["rca_method"] == "self-alert-skipped"


# ─────────────────────────────────────────────────────────────────────────────
# investigation_graph.py fallback points
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_rag_retrieval_failure_is_counted(caplog_error):
    with patch.object(ig, "generate_embedding", AsyncMock(side_effect=httpx.ConnectError("x"))), \
         Delta("rag_retrieval", "no_similar_incidents", "io_error") as d:
        out = await ig.retrieve_similar_incidents({"alert": ALERT})
    assert out["retrieval_failed"] is True and d.value == 1
    assert error_logs(caplog_error, "rag_retrieval", "no_similar_incidents")


@pytest.mark.asyncio
async def test_extended_logs_failure_is_counted(caplog_error):
    client = MagicMock()
    client.containers.get.side_effect = docker.errors.APIError("socket closed")
    with patch.object(enrichment, "_docker_client", client), \
         Delta("extended_logs", "none", "io_error") as d:
        assert await ig._gather_extended_logs() is None
    assert d.value == 1
    assert error_logs(caplog_error, "extended_logs", "none")


@pytest.mark.asyncio
async def test_extended_metrics_failure_is_counted(caplog_error):
    with patch.object(enrichment, "fetch_prometheus_snapshot",
                      AsyncMock(side_effect=httpx.ReadTimeout("slow"))), \
         Delta("extended_metrics", "none", "timeout") as d:
        assert await ig._gather_extended_metrics() is None
    assert d.value == 1
    assert error_logs(caplog_error, "extended_metrics", "none")


# ─────────────────────────────────────────────────────────────────────────────
# investigation_loop.py / investigation_tools.py fallback points
# ─────────────────────────────────────────────────────────────────────────────

class ScriptedProvider(LLMProvider):
    def __init__(self, turns):
        super().__init__("fake")
        self.turns = list(turns)

    async def generate(self, system, user, max_tokens=1024):  # pragma: no cover
        raise AssertionError

    async def generate_with_tools(self, system, messages, tools, max_tokens=2048):
        t = self.turns.pop(0)
        if isinstance(t, BaseException):
            raise t
        if callable(t):
            return await t()
        return t

    def user_message(self, text):
        return {"role": "user", "content": text}

    def tool_results_messages(self, results):
        return [{"role": "tool", "content": r.content} for r in results]

    def get_provider_name(self):
        return "fake"


def _text(t):
    return ToolTurn(t, [], "end_turn", {"role": "assistant", "content": t})


def _call_tool():
    from llm_provider import ToolCall
    return ToolTurn("", [ToolCall("c1", "search_logs", {"service": "x", "window_minutes": 5})],
                    "tool_use", {"role": "assistant"})


@pytest.mark.asyncio
async def test_tool_loop_rejected_answers_are_counted(caplog_error):
    provider = ScriptedProvider([_text("not json"), _text("still not json")])
    budget = investigation_loop.LoopBudget(max_calls=0, seconds=30)
    with Delta("tool_loop", "retry", "validation_error"), \
         Delta("tool_loop", "previous_hypothesis", "validation_error") as final:
        # max_calls=0 → budget is already exhausted: one finalize turn only.
        out = await investigation_loop.run_tool_loop(provider, "s", "u", budget)
    assert out.analysis is None and final.value == 1
    assert error_logs(caplog_error, "tool_loop", "previous_hypothesis")


@pytest.mark.asyncio
async def test_tool_loop_retry_after_rejected_answer_is_counted():
    provider = ScriptedProvider([_text("not json"), _text(VALID)])
    budget = investigation_loop.LoopBudget(max_calls=6, seconds=30)
    with Delta("tool_loop", "retry", "validation_error") as d:
        out = await investigation_loop.run_tool_loop(provider, "s", "u", budget)
    assert d.value == 1 and out.analysis is not None


@pytest.mark.asyncio
async def test_tool_loop_turn_timeout_and_finalize_timeout_are_counted(monkeypatch):
    monkeypatch.setattr(investigation_loop, "FINALIZE_TIMEOUT_S", 0.05)

    async def slow():
        await asyncio.sleep(5)
    provider = ScriptedProvider([slow, slow])
    budget = investigation_loop.LoopBudget(max_calls=6, seconds=1.0)
    budget.started_at -= 0.9  # ~0.1s left → first turn times out
    with Delta("tool_loop", "finalize_early", "timeout") as early, \
         Delta("tool_loop", "previous_hypothesis", "timeout") as final:
        out = await investigation_loop.run_tool_loop(provider, "s", "u", budget)
    assert early.value == 1 and final.value == 1 and out.analysis is None


@pytest.mark.asyncio
async def test_tool_loop_tool_calls_after_budget_are_counted():
    provider = ScriptedProvider([_call_tool()])
    budget = investigation_loop.LoopBudget(max_calls=0, seconds=30)
    with Delta("tool_loop", "previous_hypothesis", "validation_error") as d:
        out = await investigation_loop.run_tool_loop(provider, "s", "u", budget)
    assert d.value == 1 and out.stop == "no_answer"


@pytest.mark.asyncio
async def test_tool_internal_error_is_counted(caplog_error):
    async def buggy(**kw):
        raise KeyError("oops")
    with patch.dict(investigation_tools.TOOLS, {"search_logs": buggy}), \
         Delta("investigation_tool", "error_result", "other") as d:
        r = await investigation_tools.run_tool("search_logs", {})
    assert "internal tool error" in r["error"] and d.value == 1
    assert error_logs(caplog_error, "investigation_tool", "error_result")


# ─────────────────────────────────────────────────────────────────────────────
# enrichment.py / incident_storage.py / rules.py fallback points
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_prometheus_snapshot_failure_counted_once_per_snapshot(caplog_error):
    def handler(req):
        raise httpx.ConnectError("refused")
    real = httpx.AsyncClient

    def factory(*a, **k):
        k["transport"] = httpx.MockTransport(handler)
        return real(*a, **k)
    with patch.object(enrichment.httpx, "AsyncClient", factory), \
         Delta("prometheus_snapshot", "null_metrics", "io_error") as d:
        snap = await enrichment.fetch_prometheus_snapshot()
    assert all(v is None for v in snap.values())
    assert d.value == 1
    assert error_logs(caplog_error, "prometheus_snapshot", "null_metrics")


@pytest.mark.parametrize("client,label_reason", [
    (None, "io_error"),
    ("notfound", "io_error"),
    ("boom", "other"),
])
def test_container_log_fallbacks_are_counted(client, label_reason, caplog_error):
    if client == "notfound":
        c = MagicMock()
        c.containers.get.side_effect = docker.errors.NotFound("gone")
        client = c
    elif client == "boom":
        c = MagicMock()
        c.containers.get.side_effect = RuntimeError("weird")
        client = c
    with patch.object(enrichment, "_docker_client", client), \
         Delta("container_logs", "placeholder_lines", label_reason) as d:
        lines = enrichment.fetch_container_logs("target-service")
    assert lines[0].startswith("[") and d.value == 1
    assert error_logs(caplog_error, "container_logs", "placeholder_lines")


@pytest.mark.asyncio
async def test_similarity_search_postgres_unavailable_is_counted(caplog_error):
    from incident_storage import IncidentStorage
    storage = IncidentStorage.__new__(IncidentStorage)
    storage._postgres_available = False
    storage._postgres = None
    with Delta("similarity_search", "no_similar_incidents", "io_error") as d:
        assert await storage.find_similar_incidents([0.0]) == []
    assert d.value == 1
    assert error_logs(caplog_error, "similarity_search", "no_similar_incidents")


@pytest.mark.asyncio
async def test_similarity_search_query_error_is_counted():
    from incident_storage import IncidentStorage
    storage = IncidentStorage.__new__(IncidentStorage)
    storage._postgres_available = True
    storage._postgres = MagicMock()
    storage._postgres.cursor.side_effect = OSError("connection reset")
    with Delta("similarity_search", "no_similar_incidents", "io_error") as d:
        assert await storage.find_similar_incidents([0.0]) == []
    assert d.value == 1


class _FailingTrend:
    async def analyze_metric(self, *a, **k):
        raise httpx.ConnectError("prometheus down")


@pytest.mark.asyncio
@pytest.mark.parametrize("check,args,labels", [
    ("_check_memory_leak", ("MemorySaturation", {"memleak_bytes_allocated": 2e9}, []),
     ("memory_leak_trend", "static_threshold", "io_error")),
    ("_check_goroutine_leak", ("GoroutineLeak", {"runtime_goroutines": 1e6}, []),
     ("goroutine_leak_trend", "static_threshold", "io_error")),
])
async def test_rule_trend_fallbacks_are_counted(check, args, labels, caplog_error):
    import rules
    with patch("trend_analysis.TrendClassifier", return_value=_FailingTrend()), \
         Delta(*labels) as d:
        await getattr(rules.RuleEngine(), check)(*args)
    assert d.value == 1
    assert error_logs(caplog_error, labels[0], labels[1])
