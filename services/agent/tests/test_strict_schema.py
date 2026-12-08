"""
Strict schema for LLM answers: unknown top-level keys are rejected, a rejected
answer is counted as a validation_error fallback, and it never leads to an action.
"""

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import agent
import investigation_graph as ig
import investigation_loop
import metrics
from agent import LLMAnswer, ToolLoopAnswer, _parse_and_validate
from llm_provider import LLMProvider, ToolTurn


def answer(**overrides) -> dict:
    base = {
        "analysis": "heap grows 40MB/min", "root_cause": "memory_leak",
        "confidence": 0.95, "action": "RESTART", "reasoning": "leak",
        "slo_impact": "availability", "recommended_followup": "heap profile",
    }
    base.update(overrides)
    return base


def count(from_path, to_path, reason):
    return metrics.investigation_fallback_total.labels(
        from_path=from_path, to_path=to_path, reason=reason)._value.get()


@pytest.fixture
def fast_retries(monkeypatch):
    real_sleep = asyncio.sleep

    async def fast(delay, *a, **k):
        return await real_sleep(0)
    monkeypatch.setattr(agent.asyncio, "sleep", fast)


# ─────────────────────────────────────────────────────────────────────────────
# _parse_and_validate
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("extra", [
    {"verification": {"success": True}},
    {"policy_blocked": False},
    {"auto_rollback": True},
    {"evidence": ["made up"]},
    {"evidence_ids": ["E1"]},  # only allowed for the tool-loop schema
])
def test_unknown_top_level_key_is_rejected(extra):
    with pytest.raises(ValueError, match="unknown top-level fields"):
        _parse_and_validate(json.dumps(answer(**extra)))


def test_valid_answer_still_passes():
    result = _parse_and_validate(json.dumps(answer()))
    assert result["action"] == "RESTART"
    assert result["confidence"] == pytest.approx(0.95)
    assert set(result) <= set(LLMAnswer.model_fields) | {"root_cause_detail"}


def test_optional_fields_may_be_omitted():
    payload = answer()
    del payload["slo_impact"], payload["recommended_followup"]
    result = _parse_and_validate(json.dumps(payload))
    assert "slo_impact" not in result  # absent stays absent (no None injected)


@pytest.mark.parametrize("raw", ["[1, 2]", '"text"', "42"])
def test_non_object_json_is_rejected(raw):
    with pytest.raises(ValueError, match="JSON object"):
        _parse_and_validate(raw)


def test_wrong_type_for_text_field_is_rejected():
    with pytest.raises(ValueError, match="schema validation"):
        _parse_and_validate(json.dumps(answer(reasoning={"nested": "object"})))


def test_tool_loop_schema_allows_evidence_ids_only():
    result = _parse_and_validate(json.dumps(answer(evidence_ids=["E1", 2])), schema=ToolLoopAnswer)
    assert result["evidence_ids"] == ["E1", 2]
    with pytest.raises(ValueError, match="unknown top-level fields"):
        _parse_and_validate(json.dumps(answer(evidence_ids=[], verification={})),
                            schema=ToolLoopAnswer)


def test_safety_gate_still_applies_after_schema():
    result = _parse_and_validate(json.dumps(answer(confidence=0.1)))
    assert result["action"] == "IGNORE"


# ─────────────────────────────────────────────────────────────────────────────
# A rejected answer is a counted fallback and never leads to an action
# ─────────────────────────────────────────────────────────────────────────────

def _provider_returning(text: str) -> MagicMock:
    provider = MagicMock()
    provider.generate = AsyncMock(return_value=text)
    return provider


ALERT = {"id": "strict-1", "labels": {"alertname": "Unknown", "severity": "critical"},
         "annotations": {}, "metrics_snapshot": {}, "log_tail": [], "status": "firing"}


@pytest.mark.asyncio
async def test_extra_key_answer_never_acts_on_single_call_path(monkeypatch, fast_retries):
    monkeypatch.setenv("RAG_ENABLED", "false")
    # High-confidence RESTART, but with a key that could fake a verification.
    bad = json.dumps(answer(confidence=0.99, verification={"success": True}))
    before_retry = count("single_call_llm", "retry", "validation_error")
    before_final = count("single_call_llm", "safe_ignore", "validation_error")
    with patch("agent.get_llm_provider", return_value=_provider_returning(bad)), \
         patch("agent._rule_engine", None):
        analysis = await agent.analyze_alert(dict(ALERT))

    assert analysis["action"] == "IGNORE"
    assert analysis["rca_method"] == "fallback-error"
    assert "verification" not in analysis
    assert count("single_call_llm", "retry", "validation_error") - before_retry == 3
    assert count("single_call_llm", "safe_ignore", "validation_error") - before_final == 1


@pytest.mark.asyncio
async def test_extra_key_answer_in_graph_falls_back_with_validation_error(monkeypatch):
    monkeypatch.setenv("RAG_ENABLED", "true")
    monkeypatch.setattr(ig, "generate_embedding", AsyncMock(return_value=[0.0]))

    @asynccontextmanager
    async def storage():
        s = MagicMock()
        s.find_similar_incidents = AsyncMock(return_value=[])
        yield s
    monkeypatch.setattr(ig, "get_storage", storage)

    provider = MagicMock()
    provider.generate = AsyncMock(side_effect=[
        json.dumps(answer(auto_rollback=True)),          # graph's form_hypothesis: rejected
        json.dumps(answer(action="IGNORE", confidence=0.9)),  # single-call fallback: valid
    ])
    before = count("rag_investigation", "single_call_llm", "validation_error")
    with patch("agent.get_llm_provider", return_value=provider), \
         patch("agent._rule_engine", None):
        analysis = await agent.analyze_alert(dict(ALERT))

    assert count("rag_investigation", "single_call_llm", "validation_error") - before == 1
    assert analysis["rca_method"] == "llm-assisted"
    assert "auto_rollback" not in analysis


class _OneShot(LLMProvider):
    def __init__(self, text):
        super().__init__("fake")
        self.text = text

    async def generate(self, system, user, max_tokens=1024):  # pragma: no cover
        raise AssertionError

    async def generate_with_tools(self, system, messages, tools, max_tokens=2048):
        return ToolTurn(self.text, [], "end_turn", {"role": "assistant", "content": self.text})

    def user_message(self, text):
        return {"role": "user", "content": text}

    def tool_results_messages(self, results):  # pragma: no cover
        return []

    def get_provider_name(self):
        return "fake"


@pytest.mark.asyncio
async def test_extra_key_answer_in_tool_loop_keeps_previous_hypothesis():
    bad = json.dumps(answer(evidence_ids=["E1"], verification={"success": True}))
    before = count("tool_loop", "retry", "validation_error")
    budget = investigation_loop.LoopBudget(max_calls=6, seconds=30)
    out = await investigation_loop.run_tool_loop(_OneShot(bad), "s", "u", budget)
    assert out.analysis is None  # nothing to act on; graph keeps the prior hypothesis
    assert count("tool_loop", "retry", "validation_error") - before >= 1
