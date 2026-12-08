#!/usr/bin/env python3
"""
Live A/B evaluation of the read-only investigation tools.

For each chaos scenario: reset target-service, inject the fault while driving
traffic, build the alert exactly as the listener would (its /metrics-snapshot +
a container log tail), then run agent.analyze_alert twice on the same alert,
once with INVESTIGATION_TOOLS_ENABLED=false and once with =true (order alternates
per scenario). Rules are bypassed so both arms take the LLM / RAG-graph path,
which is the only path the flag affects.

Safety: this calls analyze_alert only, which never runs policy, remediation or
verification. Run it with DRY_RUN=true anyway. It makes real LLM calls (costs money).

Run inside the agent image, on the compose network, with the Docker socket mounted:

    docker build -t aether-guard/agent:eval services/agent
    docker run --rm --network infra_aether-net --env-file .env \\
      -e DRY_RUN=true -e RAG_ENABLED=true -e TARGET_CONTAINER=target-service \\
      -v /var/run/docker.sock:/var/run/docker.sock \\
      -v "$PWD/scripts:/eval:ro" -v "$PWD/docs/evaluations:/out" \\
      aether-guard/agent:eval python /eval/eval_investigation_tools.py --out /out

Ground truth is the injected fault. Scenarios whose fault has no single honest
root cause (an error burst, pure latency) list every acceptable answer.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, "/app")

TARGET = os.getenv("EVAL_TARGET_URL", "http://target-service:8080")
LISTENER = os.getenv("EVAL_LISTENER_URL", "http://listener:8081")
WARMUP_S = int(os.getenv("EVAL_WARMUP_S", "75"))


async def _traffic(client: httpx.AsyncClient, path: str, seconds: float, rps: float,
                   concurrency: int = 1) -> None:
    """Send GETs to `path` for `seconds` at roughly `rps` (per worker)."""
    deadline = time.monotonic() + seconds

    async def worker() -> None:
        while time.monotonic() < deadline:
            try:
                await client.get(path, timeout=10)
            except httpx.HTTPError:
                pass
            await asyncio.sleep(1 / rps)

    await asyncio.gather(*(worker() for _ in range(concurrency)))


async def inject_memleak(c: httpx.AsyncClient) -> None:
    for _ in range(6):
        await c.get("/chaos/memleak?mb=50", timeout=30)
    await _traffic(c, "/api/users", WARMUP_S, rps=5)


async def inject_errors(c: httpx.AsyncClient) -> None:
    await asyncio.gather(_traffic(c, "/chaos/error?rate=0.7", WARMUP_S, rps=5),
                         _traffic(c, "/api/users", WARMUP_S, rps=2))


async def inject_latency(c: httpx.AsyncClient) -> None:
    await asyncio.gather(_traffic(c, "/chaos/latency?ms=2500", WARMUP_S, rps=1, concurrency=3),
                         _traffic(c, "/api/users", WARMUP_S, rps=2))


async def inject_cpu(c: httpx.AsyncClient) -> None:
    await c.get("/chaos/cpu?cores=2&ms=240000", timeout=10)
    await _traffic(c, "/api/users", WARMUP_S, rps=5)


async def inject_goroutines(c: httpx.AsyncClient) -> None:
    await c.get("/chaos/goroutine-leak?count=3000&duration=0", timeout=30)
    await _traffic(c, "/api/users", WARMUP_S, rps=5)


SCENARIOS: list[dict[str, Any]] = [
    {"name": "memory_leak", "inject": inject_memleak, "expected": {"memory_leak"},
     "labels": {"alertname": "MemorySaturationWarning", "severity": "warning"},
     "summary": "Memory usage on target-service is high and rising"},
    {"name": "error_burst", "inject": inject_errors,
     "expected": {"dependency_failure", "bad_deployment", "unknown"}, "ambiguous": True,
     "labels": {"alertname": "SLOErrorBudgetBurnCritical", "severity": "critical"},
     "summary": "Error budget burning fast on target-service"},
    {"name": "latency", "inject": inject_latency,
     "expected": {"dependency_failure", "unknown"}, "ambiguous": True,
     "labels": {"alertname": "SLOLatencyP99Breach", "severity": "warning"},
     "summary": "p99 latency above SLO on target-service"},
    {"name": "cpu_saturation", "inject": inject_cpu, "expected": {"cpu_saturation"},
     "labels": {"alertname": "HighCPUUsage", "severity": "warning"},
     "summary": "CPU usage on target-service is high"},
    # Last: /chaos/reset does not free leaked goroutines.
    {"name": "goroutine_leak", "inject": inject_goroutines, "expected": {"goroutine_leak"},
     "labels": {"alertname": "HighGoroutineCount", "severity": "warning"},
     "summary": "Goroutine count on target-service keeps rising"},
]


async def build_alert(scenario: dict) -> dict:
    """The enriched alert the listener would hand the agent."""
    import enrichment

    async with httpx.AsyncClient(timeout=15) as c:
        snapshot = (await c.get(f"{LISTENER}/metrics-snapshot")).json()
    try:
        logs = enrichment.read_container_logs(enrichment.TARGET_CONTAINER, tail=100)
    except enrichment.SOURCE_IO_ERRORS as exc:
        logs = [f"[log source unavailable: {type(exc).__name__}]"]
    return {
        "id": f"eval-{scenario['name']}-{int(time.time())}",
        "received_at": datetime.now(timezone.utc).isoformat(),
        "status": "firing",
        "labels": {**scenario["labels"], "service": "target-service"},
        "annotations": {"summary": scenario["summary"]},
        "starts_at": datetime.now(timezone.utc).isoformat(),
        "metrics_snapshot": snapshot,
        "log_tail": logs,
    }


async def run_arm(alert: dict, tools: bool) -> dict:
    import agent

    os.environ["INVESTIGATION_TOOLS_ENABLED"] = "true" if tools else "false"
    agent._rule_engine = None  # both arms take the LLM path
    started = time.monotonic()
    analysis = await agent.analyze_alert(copy.deepcopy(alert))
    rag = analysis.get("rag_metadata") or {}
    return {
        "tools": tools,
        "seconds": round(time.monotonic() - started, 1),
        "rca_method": analysis.get("rca_method"),
        "root_cause": analysis.get("root_cause"),
        "action": analysis.get("action"),
        "confidence": analysis.get("confidence"),
        "tool_calls_used": rag.get("tool_calls_used", 0),
        "tool_calls": [c.get("tool") for c in rag.get("tool_calls", []) if isinstance(c, dict)],
        "tool_budget_exhausted": rag.get("tool_budget_exhausted", False),
        "evidence_cited": len(analysis.get("evidence") or []) if tools else 0,
        "llm_usage": rag.get("llm_usage") or {},
        "fallbacks": [f"{f.get('from_path')}->{f.get('to_path')}:{f.get('reason')}"
                      for f in analysis.get("investigation_fallbacks") or []],
        "analysis": str(analysis.get("analysis", ""))[:400],
    }


async def run(out_dir: Path, only: set[str] | None) -> None:
    import agent

    provider = agent.get_llm_provider().get_provider_name()
    results = []
    async with httpx.AsyncClient(base_url=TARGET) as c:
        for i, scenario in enumerate(s for s in SCENARIOS if not only or s["name"] in only):
            print(f"[{scenario['name']}] reset + inject ({WARMUP_S}s)", flush=True)
            await c.get("/chaos/reset", timeout=10)
            await scenario["inject"](c)
            alert = await build_alert(scenario)
            arms = []
            for tools in ((False, True) if i % 2 == 0 else (True, False)):
                print(f"[{scenario['name']}]   tools={'on' if tools else 'off'}", flush=True)
                arm = await run_arm(alert, tools)
                arm["correct"] = arm["root_cause"] in scenario["expected"]
                arms.append(arm)
            results.append({"scenario": scenario["name"], "expected": sorted(scenario["expected"]),
                            "ambiguous": scenario.get("ambiguous", False),
                            "arms": sorted(arms, key=lambda a: a["tools"])})
        await c.get("/chaos/reset", timeout=10)

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%MZ")
    out_dir.mkdir(parents=True, exist_ok=True)
    payload = {"run_at": stamp, "provider": provider, "warmup_s": WARMUP_S, "results": results}
    (out_dir / f"investigation-tools-{stamp}.json").write_text(json.dumps(payload, indent=2))
    print(json.dumps(payload, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", default="/out", help="directory for the JSON results")
    parser.add_argument("--only", nargs="*", help="scenario names to run")
    args = parser.parse_args()
    asyncio.run(run(Path(args.out), set(args.only) if args.only else None))


if __name__ == "__main__":
    main()
