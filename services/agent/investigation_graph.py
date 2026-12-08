"""
Aether-Guard — RAG-Augmented Investigation Graph (Priority 8, Phase B)

Multi-step investigation graph using LangGraph for low-confidence incidents.
Replaces the single-call LLM fallback with:
  1. Similarity search against past incidents
  2. Initial hypothesis with retrieved context
  3. Optional refinement with additional context (if confidence < threshold)
  4. Hard iteration cap to prevent unbounded loops

Environment variables:
  RAG_ENABLED: Enable RAG investigation (default: true)
  RAG_MAX_ITERATIONS: Max refine cycles (default: 2)
  RAG_CONFIDENCE_THRESHOLD: Min confidence to finalize (default: 0.75)
  INVESTIGATION_TOOLS_ENABLED: Replace gather_more_context → refine_hypothesis
      with a bounded read-only tool loop (default: false). See investigation_loop.py.
"""

import asyncio
import logging
import os
import re
import time
from typing import TypedDict, Literal
from datetime import datetime, timezone

from langgraph.graph import StateGraph, END
from opentelemetry import trace

import fallbacks
from embedding import generate_embedding
from incident_storage import get_storage
import enrichment

log = logging.getLogger("aether-guard.agent.investigation")

# Configuration
RAG_ENABLED = os.getenv("RAG_ENABLED", "true").lower() == "true"
RAG_MAX_ITERATIONS = int(os.getenv("RAG_MAX_ITERATIONS", "2"))
RAG_CONFIDENCE_THRESHOLD = float(os.getenv("RAG_CONFIDENCE_THRESHOLD", "0.75"))

tracer = trace.get_tracer("aether-guard.agent.investigation")


def tools_enabled() -> bool:
    """INVESTIGATION_TOOLS_ENABLED, read at call time so the paths can be compared."""
    return os.getenv("INVESTIGATION_TOOLS_ENABLED", "false").lower() == "true"


# ─────────────────────────────────────────────────────────────────────────────
# Graph State
# ─────────────────────────────────────────────────────────────────────────────

class GraphState(TypedDict):
    """State passed between graph nodes."""
    # Input
    alert: dict  # Original alert from listener

    # Retrieved context
    similar_incidents: list[dict]  # From Phase A similarity search

    # Hypothesis evolution
    hypothesis: dict  # Current LLM analysis
    confidence: float  # Current confidence score

    # Additional context (gathered if needed)
    additional_context: dict | None

    # Iteration tracking
    iteration_count: int

    # Error tracking (for graceful degradation)
    retrieval_failed: bool

    # Output of the finalize node. LangGraph only keeps keys declared on the
    # state, so the final analysis must live under a declared key — returning
    # top-level analysis fields from a node silently drops them.
    final_output: dict

    # Tool loop (INVESTIGATION_TOOLS_ENABLED) — budget spans graph iterations.
    tool_evidence: list[dict]        # every tool call made (EvidenceRecord.as_dict)
    cited_evidence_ids: list[str]    # ids the final hypothesis relies on
    tool_calls_used: int
    tool_budget_started_at: float | None
    tool_budget_exhausted: bool
    llm_usage: dict


# ─────────────────────────────────────────────────────────────────────────────
# Helper Functions
# ─────────────────────────────────────────────────────────────────────────────

def _compose_alert_text_for_embedding(alert: dict) -> str:
    """
    Compose text for embedding from alert payload.

    Similar structure to compose_embedding_text() but for an ongoing alert.
    """
    alertname = alert.get("labels", {}).get("alertname", "unknown")
    description = alert.get("annotations", {}).get("description", "")
    summary = alert.get("annotations", {}).get("summary", "")

    # Include available metrics
    metrics = alert.get("metrics_snapshot", {})
    metrics_str = ", ".join(f"{k}={v}" for k, v in list(metrics.items())[:5])

    return f"""Alert: {alertname}
Description: {description}
Summary: {summary}
Current Metrics: {metrics_str}"""


def _format_similar_incidents_for_prompt(incidents: list[dict]) -> str:
    """
    Format similar incidents for LLM prompt with explicit override framing.

    Priority 2 trust metrics integration: Surfaces manual corrections as cautions.
    """
    if not incidents:
        return "(No similar past incidents found)"

    lines = []
    for i, inc in enumerate(incidents, 1):
        # Check if this incident was overridden (Priority 2 trust metrics)
        if inc["override_status"] == "manual_reversal":
            lines.append(f"""
{i}. ⚠️ CAUTION — Similar incident corrected by human:
   - Alert: {inc["trigger"]}
   - Original diagnosis: {inc["root_cause"]} (confidence {inc["confidence"]:.2f})
   - Action taken: {inc["action_taken"]}
   - Why it was wrong: {inc["override_reason"]}
   - Similarity: {1 - inc["distance"]:.2f}
""")
        elif inc["override_status"] == "manual_escalation":
            lines.append(f"""
{i}. ⚠️ CAUTION — Similar incident escalated by human:
   - Alert: {inc["trigger"]}
   - Original diagnosis: {inc["root_cause"]} (confidence {inc["confidence"]:.2f})
   - Why it was escalated: {inc["override_reason"]}
   - Similarity: {1 - inc["distance"]:.2f}
""")
        elif inc.get("outcome") in ("rolled_back", "escalated_verification_failed"):
            lines.append(f"""
{i}. ⚠️ CAUTION — Similar incident where the action did NOT fix the problem:
   - Alert: {inc["trigger"]}
   - Diagnosis: {inc["root_cause"]} (confidence {inc["confidence"]:.2f})
   - Action taken: {inc["action_taken"]} → {inc["outcome"]}
   - Similarity: {1 - inc["distance"]:.2f}
""")
        elif inc.get("outcome") == "auto_resolved":
            lines.append(f"""
{i}. ✓ Similar incident (verified resolved):
   - Alert: {inc["trigger"]}
   - Root cause: {inc["root_cause"]} (confidence {inc["confidence"]:.2f})
   - Reasoning: {inc["reasoning"][:100]}...
   - Action: {inc["action_taken"]} → {inc["outcome"]}
   - Similarity: {1 - inc["distance"]:.2f}
""")
        else:
            lines.append(f"""
{i}. Similar incident (outcome: {inc.get("outcome")}, not a verified fix):
   - Alert: {inc["trigger"]}
   - Diagnosis: {inc["root_cause"]} (confidence {inc["confidence"]:.2f})
   - Action: {inc["action_taken"]}
   - Similarity: {1 - inc["distance"]:.2f}
""")

    return "\n".join(lines)


EXTENDED_LOG_MINUTES = 10
EXTENDED_LOG_TAIL = 200
REFINE_LOG_MAX_LINES = int(os.getenv("RAG_REFINE_LOG_MAX_LINES", "60"))
_LOG_LINE_MAX_CHARS = 300

_SIGNIFICANT_LOG_RE = re.compile(
    r"\b(error|err|fatal|panic|exception|traceback|critical|warn(ing)?|oom|killed|timeout|refused)\b",
    re.IGNORECASE,
)


async def _fetch_logs_since(container_name: str, since_minutes: int, tail: int) -> list[str]:
    """Read container logs off the event loop (docker-py is blocking)."""
    return await asyncio.get_running_loop().run_in_executor(
        None, enrichment.read_container_logs, container_name, since_minutes, tail
    )


async def _gather_extended_logs() -> str | None:
    """
    Fetch an extended log window (last 10 min, up to 200 lines) from the
    configured TARGET_CONTAINER.

    Graceful degradation is limited to I/O failures (Docker socket down,
    container missing, timeout) → None. Programming errors propagate: the
    previous `except Exception` hid a call to a non-existent function for months.
    """
    try:
        lines = await _fetch_logs_since(
            enrichment.TARGET_CONTAINER, EXTENDED_LOG_MINUTES, EXTENDED_LOG_TAIL
        )
    except enrichment.SOURCE_IO_ERRORS as exc:
        fallbacks.record_fallback("extended_logs", "none", exc)
        return None
    return "\n".join(lines) if lines else None


async def _gather_extended_metrics() -> dict | None:
    """
    Re-query the golden-signal snapshot at refine time (it may have moved since
    the alert was enriched). Returns None when Prometheus produced no values.

    fetch_prometheus_snapshot() already degrades per query (a failed query →
    None value), so here we only need to detect "nothing came back".
    """
    try:
        snapshot = await enrichment.fetch_prometheus_snapshot()
    except enrichment.SOURCE_IO_ERRORS as exc:
        fallbacks.record_fallback("extended_metrics", "none", exc)
        return None
    values = {k: v for k, v in snapshot.items() if v is not None}
    return values or None


def _budget_log_lines(text: str, max_lines: int = REFINE_LOG_MAX_LINES) -> str:
    """
    Fit a log blob into a line budget, keeping the most useful lines.

    Priority: error/warn-like lines (newest first), then the most recent other
    lines. Kept lines are emitted in their original chronological order, each
    capped at _LOG_LINE_MAX_CHARS, with a marker saying how many were dropped.
    """
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return "\n".join(ln[:_LOG_LINE_MAX_CHARS] for ln in lines)

    significant = [i for i, ln in enumerate(lines) if _SIGNIFICANT_LOG_RE.search(ln)]
    keep: set[int] = set(significant[-max_lines:])
    for i in range(len(lines) - 1, -1, -1):
        if len(keep) >= max_lines:
            break
        keep.add(i)

    omitted = len(lines) - len(keep)
    kept = [lines[i][:_LOG_LINE_MAX_CHARS] for i in sorted(keep)]
    return f"[{omitted} lower-priority log lines omitted]\n" + "\n".join(kept)


# ─────────────────────────────────────────────────────────────────────────────
# Graph Nodes
# ─────────────────────────────────────────────────────────────────────────────

async def retrieve_similar_incidents(state: GraphState) -> dict:
    """
    Query pgvector for top-5 similar past incidents.

    Graceful degradation: If retrieval fails, continue with empty similar_incidents list.
    """
    try:
        # Generate embedding for current alert
        text = _compose_alert_text_for_embedding(state["alert"])
        embedding = await generate_embedding(text)

        async with get_storage() as storage:
            similar = await storage.find_similar_incidents(
                query_embedding=embedding,
                limit=5,
                min_confidence=None,  # Uses SIMILARITY_MIN_CONFIDENCE env var (0.7)
            )

        log.info("Retrieved %d similar incidents for RAG investigation", len(similar))
        return {"similar_incidents": similar, "retrieval_failed": False}

    except Exception as exc:
        # Graph keeps going without precedent context; the degradation is counted.
        fallbacks.record_fallback("rag_retrieval", "no_similar_incidents", exc)
        return {"similar_incidents": [], "retrieval_failed": True}


async def form_hypothesis(state: GraphState) -> dict:
    """
    Initial LLM call incorporating retrieved similar incidents as context.

    Prompt includes:
    - Current alert context (same as existing LLM fallback)
    - Similar incidents with EXPLICIT framing of overridden ones as cautions
    """
    from prompt import build_user_prompt
    from agent import call_llm

    # Build similar incidents context
    similar_context = _format_similar_incidents_for_prompt(state["similar_incidents"])

    # Compose prompt with retrieved context
    base_prompt = build_user_prompt(state["alert"])

    enhanced_prompt = f"""{base_prompt}

## Similar Past Incidents

{similar_context}

Based on the current alert and these similar past cases, provide your analysis.
Pay special attention to cases marked as "⚠️ CAUTION" — these indicate patterns
that may be misleading. If a similar case was corrected by a human, explain why
your diagnosis differs from the corrected incident (or acknowledge if the same
mistake might apply here).

Provide your analysis in the standard JSON format.
"""

    analysis = await call_llm(enhanced_prompt, attempt=1)

    log.info(
        "Initial hypothesis formed (confidence %.2f, %d similar incidents retrieved)",
        analysis.get("confidence", 0.0),
        len(state["similar_incidents"])
    )

    return {
        "hypothesis": analysis,
        "confidence": analysis.get("confidence", 0.0),
        "iteration_count": 1,
    }


def should_gather_more_context(
    state: GraphState,
) -> Literal["finalize", "gather_more_context", "investigate_with_tools"]:
    """
    Route to either finalize or gather_more_context based on confidence and iteration count.

    Hard iteration cap: MAX_ITERATIONS=2 (configurable via RAG_MAX_ITERATIONS env var).
    """
    confidence = state.get("confidence", 0.0)
    iteration_count = state.get("iteration_count", 1)

    if confidence >= RAG_CONFIDENCE_THRESHOLD:
        log.info("Confidence %.2f >= threshold %.2f — finalizing", confidence, RAG_CONFIDENCE_THRESHOLD)
        return "finalize"
    elif iteration_count >= RAG_MAX_ITERATIONS:
        log.warning(
            "Iteration cap reached (%d) without achieving confidence threshold (%.2f < %.2f) — forcing finalize",
            iteration_count, confidence, RAG_CONFIDENCE_THRESHOLD
        )
        return "finalize"
    else:
        log.info(
            "Confidence %.2f < threshold %.2f, iteration %d/%d — gathering more context",
            confidence, RAG_CONFIDENCE_THRESHOLD, iteration_count, RAG_MAX_ITERATIONS
        )
        if tools_enabled():
            if state.get("tool_budget_exhausted"):
                log.info("Tool budget already exhausted — finalizing")
                return "finalize"
            return "investigate_with_tools"
        return "gather_more_context"


async def gather_more_context(state: GraphState) -> dict:
    """
    Fetch additional context not in the original alert payload.

    Per-source graceful degradation: Each source fails independently.
    Sources:
    - Extended log window (last 10 min of the configured TARGET_CONTAINER)
    - Golden-signal metrics re-queried at refine time
    - Alert annotations (already in payload, included for completeness)
    """
    # Fetch extended logs (independent failure)
    extended_logs = await _gather_extended_logs()

    # Fetch extended metrics (independent failure)
    extended_metrics = await _gather_extended_metrics()

    # Alert annotations (already in payload)
    alert_annotations = state["alert"].get("annotations", {})

    sources_available = sum([
        extended_logs is not None,
        extended_metrics is not None,
        bool(alert_annotations),
    ])

    log.info(
        "Gathered additional context: %d/3 sources available (logs=%s, metrics=%s, annotations=%s)",
        sources_available,
        "✓" if extended_logs else "✗",
        "✓" if extended_metrics else "✗",
        "✓" if alert_annotations else "✗",
    )

    return {
        "additional_context": {
            "extended_logs": extended_logs,
            "extended_metrics": extended_metrics,
            "alert_annotations": alert_annotations,
        }
    }


async def refine_hypothesis(state: GraphState) -> dict:
    """
    Re-analyze with additional context, updating hypothesis and confidence.
    """
    from prompt import build_user_prompt
    from agent import call_llm

    hypothesis = state["hypothesis"]
    similar_context = _format_similar_incidents_for_prompt(state["similar_incidents"])
    additional_context = state["additional_context"] or {}

    # Build refined prompt with all context
    base_prompt = build_user_prompt(state["alert"])

    # Format additional context sections
    logs_section = ""
    if additional_context.get("extended_logs"):
        logs_snippet = _budget_log_lines(additional_context["extended_logs"])
        logs_section = f"""
## Extended Logs (last {EXTENDED_LOG_MINUTES} min, errors/warnings prioritised)
{logs_snippet}
"""

    metrics_section = ""
    if additional_context.get("extended_metrics"):
        metrics = additional_context["extended_metrics"]
        metrics_section = f"""
## Current Metrics (re-queried at refine time)
{metrics}
"""

    refined_prompt = f"""{base_prompt}

## Similar Past Incidents
{similar_context}

## Initial Hypothesis (confidence {state['confidence']:.2f})
Root Cause: {hypothesis.get("root_cause", "unknown")}
Reasoning: {hypothesis.get("reasoning", "")}
Recommended Action: {hypothesis.get("action", "IGNORE")}

## Additional Context Gathered
{logs_section}
{metrics_section}

Re-analyze the incident with this additional context to confirm or refute the
initial hypothesis. Change the diagnosis if the new information contradicts it.
Raise confidence only if the new context directly supports it; do not raise it
just because you formed the hypothesis earlier.

Provide your updated analysis in the standard JSON format.
"""

    refined_analysis = await call_llm(refined_prompt, attempt=1)

    new_confidence = refined_analysis.get("confidence", 0.0)
    log.info(
        "Hypothesis refined (iteration %d, confidence %.2f → %.2f)",
        state["iteration_count"] + 1,
        state["confidence"],
        new_confidence
    )

    return {
        "hypothesis": refined_analysis,
        "confidence": new_confidence,
        "iteration_count": state["iteration_count"] + 1,
    }


async def investigate_with_tools(state: GraphState) -> dict:
    """
    Bounded read-only tool loop (replaces gather_more_context → refine_hypothesis
    when INVESTIGATION_TOOLS_ENABLED=true). Counts as one graph iteration.

    The model may look (logs, metrics, container events, past incidents) but
    never act; its answer is validated by agent._parse_and_validate like every
    other LLM path. If it produces no valid answer, the previous hypothesis stands.
    """
    import investigation_loop
    from agent import get_llm_provider
    from prompt import SYSTEM_PROMPT, build_user_prompt

    hypothesis = state["hypothesis"]
    similar_context = _format_similar_incidents_for_prompt(state["similar_incidents"])
    user_prompt = f"""{build_user_prompt(state["alert"])}

## Similar Past Incidents
{similar_context}

## Current Hypothesis (confidence {state['confidence']:.2f})
Root Cause: {hypothesis.get("root_cause", "unknown")}
Reasoning: {hypothesis.get("reasoning", "")}
Recommended Action: {hypothesis.get("action", "IGNORE")}

Use the read-only tools to confirm or refute this hypothesis, then give your
final analysis.
"""

    started = state.get("tool_budget_started_at") or time.monotonic()
    budget = investigation_loop.LoopBudget(
        max_calls=investigation_loop.MAX_TOOL_CALLS,
        seconds=investigation_loop.TOOL_BUDGET_S,
        started_at=started,
        calls_used=state.get("tool_calls_used", 0),
    )
    prior_evidence = list(state.get("tool_evidence") or [])

    with tracer.start_as_current_span("investigation_tool_loop") as span:
        outcome = await investigation_loop.run_tool_loop(
            provider=get_llm_provider(),
            system=SYSTEM_PROMPT + investigation_loop.TOOL_INSTRUCTIONS,
            user_prompt=user_prompt,
            budget=budget,
            evidence_offset=len(prior_evidence),
        )
        span.set_attribute("investigation.tool_calls", len(outcome.records))
        span.set_attribute("investigation.stop", outcome.stop)
        span.set_attribute("investigation.budget_exhausted", outcome.budget_exhausted)

    usage = dict(state.get("llm_usage") or {})
    for k, v in outcome.usage.items():
        usage[k] = usage.get(k, 0) + v

    update: dict = {
        "iteration_count": state["iteration_count"] + 1,
        "tool_evidence": prior_evidence + [r.as_dict() for r in outcome.records],
        "tool_calls_used": budget.calls_used,
        "tool_budget_started_at": started,
        "tool_budget_exhausted": outcome.budget_exhausted or budget.exhausted(),
        "llm_usage": usage,
    }
    if outcome.analysis is not None:
        update["hypothesis"] = outcome.analysis
        update["confidence"] = outcome.analysis.get("confidence", 0.0)
        update["cited_evidence_ids"] = outcome.cited_ids
    log.info(
        "Tool investigation round done (stop=%s, tool_calls=%d, confidence %.2f → %.2f)",
        outcome.stop, len(outcome.records), state["confidence"],
        update.get("confidence", state["confidence"]),
    )
    return update


def finalize(state: GraphState) -> dict:
    """
    Produce final output matching existing LLM fallback shape.

    Adds RAG metadata including citations to similar incidents that informed the conclusion.
    """
    hypothesis = state["hypothesis"]

    # Build citations to retrieved incidents
    citations = []
    for inc in state["similar_incidents"]:
        citations.append(f"{inc['incident_id'][:8]} ({inc['trigger']}, {inc['matched_pattern']})")

    # Check if iteration cap was reached without meeting confidence threshold
    iteration_cap_reached = (
        state["iteration_count"] >= RAG_MAX_ITERATIONS
        and state["confidence"] < RAG_CONFIDENCE_THRESHOLD
    )

    rag_metadata = {
        "similar_incidents_retrieved": len(state["similar_incidents"]),
        "citations": citations,
        "iteration_count": state["iteration_count"],
        "iteration_cap_reached": iteration_cap_reached,
        "retrieval_failed": state.get("retrieval_failed", False),
        "tools_enabled": tools_enabled(),
        # Which path produced the answer: the tool loop only counts if it ran.
        "investigation_path": (
            "rag-investigation-tools"
            if state.get("tool_budget_started_at") is not None
            else "rag-investigation"
        ),
    }
    output = {**hypothesis}  # analysis, root_cause, confidence, action, reasoning, ...

    all_evidence = state.get("tool_evidence") or []
    if tools_enabled():
        cited = set(state.get("cited_evidence_ids") or [])
        # Evidence is built from what the tools actually returned, never from
        # model text: the model only chooses which of its calls it relied on.
        output["evidence"] = [e for e in all_evidence if e["evidence_id"] in cited]
        rag_metadata.update({
            "tool_calls": all_evidence,
            "tool_calls_used": state.get("tool_calls_used", 0),
            "tool_budget_exhausted": state.get("tool_budget_exhausted", False),
            "llm_usage": state.get("llm_usage") or {},
        })

    output["rag_metadata"] = rag_metadata
    return {"final_output": output}


# ─────────────────────────────────────────────────────────────────────────────
# Graph Construction
# ─────────────────────────────────────────────────────────────────────────────

def _build_investigation_graph() -> StateGraph:
    """
    Build the LangGraph investigation graph.

    Flow:
      START → retrieve_similar_incidents → form_hypothesis → [conditional]
        ├─ IF confidence >= threshold → finalize → END
        └─ IF confidence < threshold AND iterations < cap:
             ├─ tools disabled → gather_more_context → refine_hypothesis
             └─ tools enabled  → investigate_with_tools (bounded read-only loop;
                                  finalizes early once the tool budget is spent)
           → [loop back to conditional]
    """
    graph = StateGraph(GraphState)

    # Add nodes
    graph.add_node("retrieve_similar_incidents", retrieve_similar_incidents)
    graph.add_node("form_hypothesis", form_hypothesis)
    graph.add_node("gather_more_context", gather_more_context)
    graph.add_node("refine_hypothesis", refine_hypothesis)
    graph.add_node("investigate_with_tools", investigate_with_tools)
    graph.add_node("finalize", finalize)

    # Add edges
    graph.set_entry_point("retrieve_similar_incidents")
    graph.add_edge("retrieve_similar_incidents", "form_hypothesis")

    # Conditional edge after form_hypothesis and refine_hypothesis
    graph.add_conditional_edges(
        "form_hypothesis",
        should_gather_more_context,
        {
            "finalize": "finalize",
            "gather_more_context": "gather_more_context",
            "investigate_with_tools": "investigate_with_tools",
        }
    )

    graph.add_edge("gather_more_context", "refine_hypothesis")

    graph.add_conditional_edges(
        "refine_hypothesis",
        should_gather_more_context,
        {
            "finalize": "finalize",
            "gather_more_context": "gather_more_context",
            "investigate_with_tools": "investigate_with_tools",
        }
    )

    graph.add_conditional_edges(
        "investigate_with_tools",
        should_gather_more_context,
        {
            "finalize": "finalize",
            "gather_more_context": "gather_more_context",
            "investigate_with_tools": "investigate_with_tools",
        }
    )

    graph.add_edge("finalize", END)

    return graph


# Global graph instance (lazy-initialized)
_graph = None


async def run_investigation_graph(alert: dict) -> dict:
    """
    Run the RAG investigation graph for a given alert.

    Args:
        alert: Alert dict from listener (same format as existing LLM fallback)

    Returns:
        Analysis dict matching existing LLM fallback shape, with additional rag_metadata

    Raises:
        Exception: If graph execution fails (caller should catch and fall back to single-call LLM)
    """
    global _graph

    if _graph is None:
        _graph = _build_investigation_graph().compile()
        log.info("RAG investigation graph compiled")

    # Initialize state
    initial_state: GraphState = {
        "alert": alert,
        "similar_incidents": [],
        "hypothesis": {},
        "confidence": 0.0,
        "additional_context": None,
        "iteration_count": 0,
        "retrieval_failed": False,
        "final_output": {},
        "tool_evidence": [],
        "cited_evidence_ids": [],
        "tool_calls_used": 0,
        "tool_budget_started_at": None,
        "tool_budget_exhausted": False,
        "llm_usage": {},
    }

    # Run graph
    log.info("Starting RAG investigation for alert %s", alert.get("id", "unknown"))
    start_time = datetime.now(timezone.utc)

    result = await _graph.ainvoke(initial_state)

    elapsed_ms = int((datetime.now(timezone.utc) - start_time).total_seconds() * 1000)

    log.info(
        "RAG investigation complete (elapsed=%dms, iterations=%d, confidence=%.2f)",
        elapsed_ms,
        result.get("iteration_count", 0),
        result.get("confidence", 0.0)
    )

    # The analysis produced by the finalize node (not the raw graph state).
    final_output = dict(result["final_output"])
    if "action" not in final_output:
        raise ValueError("Investigation graph finished without an action")

    # Add timing metadata
    if "rag_metadata" in final_output:
        final_output["rag_metadata"]["elapsed_ms"] = elapsed_ms

    return final_output
