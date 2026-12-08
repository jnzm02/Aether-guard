"""
rca_method → matched_pattern: RAG-investigation incidents must be reported under
their real method, not "unknown:rag-investigation" (which split trust metrics).
"""

from unittest.mock import AsyncMock, patch

import pytest

import agent
import investigation_graph as ig
from incident_report import KNOWN_RCA_METHODS, build_report


def _analysis(rca_method: str, **extra) -> dict:
    return {
        "alert_id": "inc-1", "alertname": "HighErrorRate", "analysis": "a",
        "root_cause": "bad_deployment", "confidence": 0.9, "action": "IGNORE",
        "reasoning": "r", "rca_method": rca_method,
        "analyzed_at": "2026-12-07T10:00:00+00:00", **extra,
    }


@pytest.mark.parametrize("method,pattern", [
    ("rag-investigation", "rag_investigation"),
    ("rag-investigation-tools", "rag_investigation_tools"),
    ("llm-assisted", "llm_fallback"),
    ("fallback-error", "fallback_error"),
    ("self-alert-skipped", "self_alert_skipped"),
])
def test_known_methods_map_to_stable_patterns(method, pattern):
    report = build_report(_analysis(method))
    assert report.matched_pattern == pattern
    assert report.rca_method == method


def test_rule_based_unchanged():
    report = build_report(_analysis("rule-based", rule_name="oom_kill"))
    assert report.matched_pattern == "rule:oom_kill"


def test_no_method_the_agent_emits_lands_in_unknown():
    """Every rca_method value analyze_alert can produce is registered."""
    emitted = {"rule-based", "rag-investigation", "rag-investigation-tools",
               "llm-assisted", "fallback-error", "self-alert-skipped"}
    for method in emitted - {"rule-based"}:
        assert method in KNOWN_RCA_METHODS
        assert not build_report(_analysis(method)).matched_pattern.startswith("unknown:")


def test_unregistered_method_still_visible_as_unknown():
    assert build_report(_analysis("something-new")).matched_pattern == "unknown:something-new"


@pytest.mark.parametrize("path", ["rag-investigation", "rag-investigation-tools"])
@pytest.mark.asyncio
async def test_analyze_alert_reports_graph_path_under_real_name(path, monkeypatch):
    monkeypatch.setenv("RAG_ENABLED", "true")
    graph_result = {
        "analysis": "a", "root_cause": "bad_deployment", "confidence": 0.9,
        "action": "IGNORE", "reasoning": "r",
        "rag_metadata": {"iteration_count": 2, "similar_incidents_retrieved": 0,
                         "investigation_path": path},
    }
    with patch("investigation_graph.run_investigation_graph", AsyncMock(return_value=graph_result)), \
         patch("agent._rule_engine", None):
        analysis = await agent.analyze_alert({
            "id": "inc-2", "labels": {"alertname": "HighErrorRate"}, "annotations": {},
            "metrics_snapshot": {}, "log_tail": [], "status": "firing"})
    assert analysis["rca_method"] == path
    assert build_report(analysis).matched_pattern == KNOWN_RCA_METHODS[path]


def _final_state(tool_started):
    return {
        "hypothesis": {"action": "IGNORE", "confidence": 0.9}, "similar_incidents": [],
        "iteration_count": 2, "confidence": 0.9, "retrieval_failed": False,
        "tool_evidence": [], "cited_evidence_ids": [], "tool_calls_used": 0,
        "tool_budget_started_at": tool_started, "tool_budget_exhausted": False,
        "llm_usage": {},
    }


def test_finalize_names_the_tool_path_only_when_the_tool_loop_ran(monkeypatch):
    monkeypatch.setenv("INVESTIGATION_TOOLS_ENABLED", "true")
    ran = ig.finalize(_final_state(123.0))["final_output"]["rag_metadata"]
    not_ran = ig.finalize(_final_state(None))["final_output"]["rag_metadata"]
    assert ran["investigation_path"] == "rag-investigation-tools"
    # Tools enabled, but confidence was reached before any tool round.
    assert not_ran["investigation_path"] == "rag-investigation"
