"""
Tests for the RAG investigation graph (investigation_graph.py).

Phase 0 regression tests: the refine step's "extra context" must actually be
gathered when the log/metric sources have data, and the graph must be able to
reach the LLM at all. Docker and Prometheus are mocked at the client layer, so
these tests exercise the real enrichment functions.
"""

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
