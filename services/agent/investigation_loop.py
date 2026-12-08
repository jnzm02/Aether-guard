"""
Aether-Guard — bounded, read-only tool loop for the RAG investigation graph.

Used by investigation_graph.investigate_with_tools when
INVESTIGATION_TOOLS_ENABLED=true. The model can call the read-only tools in
investigation_tools.py to follow a lead; it can never act. Its final answer is
validated by the same agent._parse_and_validate() as every other LLM path, so
the confidence gate, action allowlist and root_cause contract all still apply,
and the resulting action still goes through policy → remediation → verification.

Budget (per investigation, across graph iterations):
  INVESTIGATION_MAX_TOOL_CALLS   max tool calls (default 6)
  INVESTIGATION_TOOL_BUDGET_S    wall-clock seconds for the exploring phase (default 30)
When the budget runs out the model gets one last turn (bounded by
INVESTIGATION_FINALIZE_TIMEOUT_S, default 20) to answer from the evidence it
has; if that fails too, the previous hypothesis is kept.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any

import fallbacks
import investigation_tools
from llm_provider import LLMProvider, ToolResult, ToolTurn

log = logging.getLogger("aether-guard.agent.investigation_loop")

MAX_TOOL_CALLS = int(os.getenv("INVESTIGATION_MAX_TOOL_CALLS", "6"))
TOOL_BUDGET_S = float(os.getenv("INVESTIGATION_TOOL_BUDGET_S", "30"))
FINALIZE_TIMEOUT_S = float(os.getenv("INVESTIGATION_FINALIZE_TIMEOUT_S", "20"))
TURN_MAX_TOKENS = 2048

TOOL_INSTRUCTIONS = """

## Investigation tools (read-only)

For this investigation you can call read-only tools to check your hypothesis:
search_logs, query_metric, recent_changes, similar_incidents. They only read
data; you cannot change the system. Call a tool when a specific question would
change your diagnosis (e.g. "did the image change before the error spike?").
Each tool result carries an "evidence_id" (E1, E2, …). Your tool budget is
small, so prefer the one or two calls most likely to confirm or refute your
leading hypothesis.

When you are done, reply with the JSON object in the schema above, plus one
extra field:
  "evidence_ids": ["E1", ...]   // the tool results your conclusion relies on
Return ONLY the JSON object.
"""

BUDGET_EXHAUSTED_MSG = (
    "The tool budget for this investigation is exhausted. Do not call more tools. "
    "Reply now with the final JSON object (including evidence_ids) based on the "
    "evidence you already have."
)


@dataclass
class EvidenceRecord:
    evidence_id: str
    tool: str
    arguments: dict[str, Any]
    summary: str
    ok: bool
    duration_ms: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "tool": self.tool,
            "arguments": self.arguments,
            "summary": self.summary,
            "ok": self.ok,
            "duration_ms": self.duration_ms,
        }


@dataclass
class LoopBudget:
    # default_factory reads the module setting at construction, not at import.
    max_calls: int = field(default_factory=lambda: MAX_TOOL_CALLS)
    seconds: float = field(default_factory=lambda: TOOL_BUDGET_S)
    started_at: float = field(default_factory=time.monotonic)
    calls_used: int = 0

    def remaining_s(self) -> float:
        return self.seconds - (time.monotonic() - self.started_at)

    def exhausted(self) -> bool:
        return self.calls_used >= self.max_calls or self.remaining_s() <= 0


@dataclass
class LoopOutcome:
    analysis: dict[str, Any] | None        # validated final analysis, or None
    records: list[EvidenceRecord]          # every tool call made in this round
    cited_ids: list[str]                   # evidence ids the model said it relied on
    budget_exhausted: bool
    stop: str                              # final | budget | no_answer | invalid_answer
    usage: dict[str, int]


def summarize_result(tool: str, result: dict[str, Any]) -> str:
    """A short, human-readable summary of a tool result for the evidence list."""
    if "error" in result:
        return f"error: {result['error']}"[:200]
    trunc = " (truncated)" if result.get("truncated") else ""
    if tool == "search_logs":
        lines = result.get("lines") or []
        newest = f"; newest: {lines[0][:150]}" if lines else ""
        return (f"{result.get('lines_matched', len(lines))} of {result.get('lines_scanned', '?')} "
                f"lines matched in {result.get('window_minutes')}m{newest}{trunc}")
    if tool == "query_metric":
        if result.get("summary") == "no data":
            return f"{result.get('template')}: no data"
        return (f"{result.get('template')} over {result.get('window_minutes')}m: "
                f"first={result.get('first'):.4g} last={result.get('last'):.4g} "
                f"min={result.get('min'):.4g} max={result.get('max'):.4g}{trunc}")
    if tool == "recent_changes":
        events = result.get("events") or []
        return (f"{len(events)} lifecycle events in {result.get('window_minutes')}m; "
                f"image_changed={result.get('image_changed_in_window')}; "
                f"restart_count={result.get('restart_count')}; "
                f"oom_killed={result.get('oom_killed')}{trunc}")
    if tool == "similar_incidents":
        incs = result.get("incidents") or []
        if not incs:
            return "no similar incidents"
        top = incs[0]
        return (f"{len(incs)} similar; top: {top.get('trigger')} → {top.get('root_cause')} "
                f"(similarity {top.get('similarity')}, override={top.get('override_status')}){trunc}")
    return json.dumps(result, default=str)[:200]


def _sanitize_args(args: dict[str, Any]) -> dict[str, Any]:
    """Arguments as stored in evidence: JSON-safe and bounded."""
    out: dict[str, Any] = {}
    for k, v in list(args.items())[:10]:
        if isinstance(v, (int, float, bool)) or v is None:
            out[str(k)[:50]] = v
        else:
            out[str(k)[:50]] = str(v)[:200]
    return out


async def _execute_calls(
    turn: ToolTurn,
    budget: LoopBudget,
    records: list[EvidenceRecord],
    evidence_offset: int = 0,
) -> list[ToolResult]:
    """Run the turn's tool calls within budget; every call id gets a result."""
    results: list[ToolResult] = []
    for call in turn.tool_calls:
        if budget.exhausted():
            results.append(ToolResult(call.id, BUDGET_EXHAUSTED_MSG, is_error=True))
            continue
        budget.calls_used += 1
        evidence_id = f"E{evidence_offset + len(records) + 1}"
        t0 = time.monotonic()
        if call.parse_error:
            result: dict[str, Any] = {"error": call.parse_error}
        else:
            timeout = max(0.1, min(investigation_tools.TOOL_TIMEOUT_S, budget.remaining_s()))
            result = await investigation_tools.run_tool(call.name, call.arguments, timeout_s=timeout)
        ok = "error" not in result
        records.append(EvidenceRecord(
            evidence_id=evidence_id,
            tool=call.name,
            arguments=_sanitize_args(call.arguments),
            summary=summarize_result(call.name, result),
            ok=ok,
            duration_ms=int((time.monotonic() - t0) * 1000),
        ))
        payload = {"evidence_id": evidence_id, **result}
        results.append(ToolResult(call.id, json.dumps(payload, default=str), is_error=not ok))
    return results


def _parse_final(text: str, to_path: str) -> tuple[dict[str, Any] | None, list[str]]:
    """Validate the final answer with the agent's standard validator (strict schema)."""
    from agent import ToolLoopAnswer, _parse_and_validate

    try:
        data = _parse_and_validate(text, schema=ToolLoopAnswer)
    except ValueError as exc:
        fallbacks.record_fallback("tool_loop", to_path, exc, reason="validation_error",
                                  detail="final answer rejected")
        return None, []
    ids = data.pop("evidence_ids", []) or []
    cited = [str(i) for i in ids if isinstance(i, (str, int))] if isinstance(ids, list) else []
    return data, cited


async def run_tool_loop(
    provider: LLMProvider,
    system: str,
    user_prompt: str,
    budget: LoopBudget,
    evidence_offset: int = 0,
) -> LoopOutcome:
    """
    Drive the model ↔ tools loop until it answers or the budget runs out.

    Never executes anything but investigation_tools.run_tool (read-only).
    """
    tools = investigation_tools.tool_specs()
    messages: list[dict[str, Any]] = [provider.user_message(user_prompt)]
    records: list[EvidenceRecord] = []
    usage = {"input_tokens": 0, "output_tokens": 0, "llm_calls": 0}
    budget_hit = False
    # Hard cap on model turns, independent of the tool budget.
    max_turns = budget.max_calls + 2

    async def _turn(timeout: float) -> ToolTurn:
        turn = await asyncio.wait_for(
            provider.generate_with_tools(system, messages, tools, max_tokens=TURN_MAX_TOKENS),
            timeout=timeout,
        )
        usage["llm_calls"] += 1
        for k in ("input_tokens", "output_tokens"):
            usage[k] += turn.usage.get(k, 0)
        messages.append(turn.assistant_message)
        return turn

    for _ in range(max_turns):
        if budget.exhausted():
            budget_hit = True
            break
        try:
            turn = await _turn(timeout=max(1.0, budget.remaining_s()))
        except asyncio.TimeoutError as exc:
            fallbacks.record_fallback("tool_loop", "finalize_early", exc,
                                      detail="model turn exceeded the remaining budget")
            budget_hit = True
            # The timed-out turn was never appended, so the history is consistent.
            break

        if turn.stop_reason == "tool_use" and turn.tool_calls:
            messages.extend(provider.tool_results_messages(
                await _execute_calls(turn, budget, records, evidence_offset)))
            continue

        analysis, cited = _parse_final(turn.text, to_path="retry")
        if analysis is not None:
            return LoopOutcome(analysis, records, cited, False, "final", usage)
        # One correction attempt, still inside the same budget.
        messages.append(provider.user_message(
            "Your reply was not a valid JSON object in the required schema. "
            "Return ONLY the JSON object."))
    else:
        budget_hit = True

    # Budget exhausted: one last turn to answer from the evidence gathered so far.
    messages.append(provider.user_message(BUDGET_EXHAUSTED_MSG))
    try:
        turn = await _turn(timeout=FINALIZE_TIMEOUT_S)
    except asyncio.TimeoutError as exc:
        fallbacks.record_fallback("tool_loop", "previous_hypothesis", exc,
                                  detail="finalize turn timed out")
        return LoopOutcome(None, records, [], budget_hit, "no_answer", usage)

    if turn.tool_calls:
        fallbacks.record_fallback("tool_loop", "previous_hypothesis", reason="validation_error",
                                  detail="model kept calling tools after budget exhaustion")
        return LoopOutcome(None, records, [], budget_hit, "no_answer", usage)
    analysis, cited = _parse_final(turn.text, to_path="previous_hypothesis")
    return LoopOutcome(analysis, records, cited, budget_hit,
                       "budget" if analysis is not None else "invalid_answer", usage)
