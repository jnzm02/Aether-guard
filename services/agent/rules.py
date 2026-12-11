"""
Rule-Based Triage Engine for Aether-Guard

Provides deterministic pattern matching for known incident types.
This is the FIRST layer of RCA — LLM is only used for ambiguous cases.

Why rules-first?
1. Latency: 10ms vs 2-5s for LLM calls
2. Reliability: Works when Claude API is down
3. Cost: Free vs $0.01 per incident
4. Explainability: "matched pattern X" vs "LLM decided Y"

Rule confidence is based on:
- How specific the pattern match is (exact vs heuristic)
- How many signals confirm the hypothesis (metrics + logs + alert type)
- Historical success rate of this rule's recommendations

# ── Backlog: Deferred Patterns (Missing Metrics) ──────────────────────────────
# TODO: Kafka Connection Leak Pattern
#   Requires metrics instrumentation PR first:
#   - kafka_consumer_connections_active (gauge)
#   - kafka_consumer_lag (gauge by partition)
#   Trigger: Rising connection count + growing lag over 10min window
#   Confidence: 0.85 + boosters (log errors, no traffic spike)
#   Action: RESTART (clears connection pool)
#
# TODO: DB Pool Exhaustion Pattern
#   Requires metrics instrumentation PR first:
#   - db_pool_connections_active (gauge)
#   - db_pool_connections_max (gauge)
#   - db_pool_checkout_duration_seconds (histogram)
#   Trigger: Pool utilization >85% AND rising/elevated checkout duration
#   Confidence: 0.70 + boosters (slow queries, connection timeouts in logs)
#   Action: RESTART (clears stale connections) or SCALE (if load-driven)
"""

import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Optional

import fallbacks
from metric_profiles import metric_expr as profile_expr
from policy import RootCauseCategory

log = logging.getLogger(__name__)

# ── Configuration ──────────────────────────────────────────────────────────────

# Job name in Prometheus scrape config (must match job label in your Prometheus config)
MONITORED_JOB = os.getenv("MONITORED_JOB", "target-service")

# Goroutine Leak Pattern thresholds (tunable via environment variables for production
# tuning based on Priority 2 trust metrics - override rates)
GOROUTINE_LEAK_SLOPE_THRESHOLD = float(
    os.getenv("GOROUTINE_LEAK_SLOPE_THRESHOLD", "0.0833")  # 5 goroutines/min = 0.0833/sec
)
GOROUTINE_LEAK_BASELINE = int(os.getenv("GOROUTINE_LEAK_BASELINE", "50"))
GOROUTINE_LEAK_BASELINE_MULTIPLIER = float(
    os.getenv("GOROUTINE_LEAK_BASELINE_MULTIPLIER", "3.0")
)
HEAP_LEAK_SLOPE_THRESHOLD = float(
    os.getenv("HEAP_LEAK_SLOPE_THRESHOLD", "166666.67")  # 10 MB/min = 166666.67 bytes/sec
)
# MEMORY_LEAK Gate 1: retained leak bytes before the rule engages. Defaults to the
# MemorySaturationWarning alert threshold (aether_guard_chaos_memleak_bytes_allocated
# > 104857600 in slo_alerts.yml). It used to be 1 GB, so every alert between 100 MiB
# and 1 GB skipped the rules and went to the LLM: in prod a ~110 MB leak re-fired
# for days and each delivery was a paid LLM call that ended in IGNORE.
MEMORY_LEAK_MIN_BYTES = float(os.getenv("MEMORY_LEAK_MIN_BYTES", str(100 * 1024 * 1024)))
# "Flat" for the plateau verdict: at most 10% of the leak slope threshold
# (1 MB/min by default). Between that and the leak threshold the trend is
# undecided and goes to the LLM — a slow leak must not be silently IGNOREd.
MEMORY_LEAK_PLATEAU_MAX_SLOPE_FRACTION = 0.1
# Confidence of the "leak stopped growing" verdict: high enough to resolve the
# alert from the rules (agent.py short-circuits at >= 0.85) — its action is IGNORE,
# so it can never cause a remediation.
MEMORY_LEAK_PLATEAU_CONFIDENCE = 0.86

# ScaleOutWithoutLoad: per-pod heap growth that counts as a leak (bytes/sec).
# Lower than HEAP_LEAK_SLOPE_THRESHOLD: autoscaled pods are small (the k8s
# target-service limit is 128Mi), so a 1 MB/min leak is already fatal.
SCALE_OUT_HEAP_SLOPE_THRESHOLD = float(
    os.getenv("SCALE_OUT_HEAP_SLOPE_THRESHOLD", "16666.67")  # 1 MB/min
)

# Autoscaler alerts (k8s/rules/autoscaler_alerts.yml) that describe a platform
# problem: the alert itself is the diagnosis, and no agent action fixes it.
_AUTOSCALER_ALERTS = {
    "AutoscalerAtMax": (
        RootCauseCategory.CAPACITY_LIMIT, 0.95,
        "The autoscaler has been at maxReplicas for 10 minutes and still wants more, so extra "
        "load is unserved. RESTART would drop a serving pod and SCALE would fight the HPA. "
        "A human must raise maxReplicas or reduce per-pod cost.",
    ),
    "ScaledPodsPending": (
        RootCauseCategory.CAPACITY_LIMIT, 0.95,
        "Pods have been Pending for 5 minutes in a namespace with an autoscaler: the cluster has "
        "no room for the scale-up (CPU/memory, node selector or taint). This is cluster "
        "capacity, not the service; a human must add nodes or adjust requests.",
    ),
    "AutoscalerUnableToScale": (
        RootCauseCategory.AUTOSCALER_MISCONFIGURED, 0.95,
        "The HPA reports it cannot scale (ScalingActive or AbleToScale is false): usually "
        "metrics-server missing, the target metric absent, or RBAC. Restarting the service "
        "does not help; a human must fix the autoscaler.",
    ),
    "AutoscalerFlapping": (
        RootCauseCategory.AUTOSCALER_MISCONFIGURED, 0.90,
        "The desired replica count keeps reversing direction, so pods churn. The fix is the "
        "HPA's stabilization window or target, which the agent cannot change.",
    ),
}


def _promql_label_value(value: str) -> str:
    """Escape a label value for a PromQL string literal."""
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def _per_pod_max(expr: str) -> str:
    """max over pods of a per-process signal (JVM templates sum heap pools → sum by pod)."""
    if expr.startswith("sum("):
        return f"max(sum by (pod) ({expr[4:]})"
    return f"max({expr})"


# JVM GC-pressure threshold (mean GC pause over 5m, seconds). JVM-only pattern;
# 0.1s (100ms) mean pause indicates sustained heap pressure.
GC_PAUSE_MEAN_THRESHOLD = float(os.getenv("GC_PAUSE_MEAN_THRESHOLD", "0.1"))


@dataclass
class RuleMatch:
    """Result of a rule matching attempt."""
    matched: bool
    rule_name: str
    root_cause: RootCauseCategory
    confidence: float  # 0.0-1.0 (based on pattern specificity)
    evidence: list[str]  # List of signals that matched (for explainability)
    recommended_action: str  # "RESTART", "SCALE", "ROLLBACK", "IGNORE"
    reasoning: str  # Human-readable explanation


def _normalize_metrics(raw_metrics: dict) -> dict:
    """
    Translate enrichment.py's actual metric names to the logical names
    expected by rule patterns.

    enrichment.py emits e.g. ``error_ratio_5m`` / ``latency_p99_5m_seconds`` /
    ``request_rate_5m_rps``; rule patterns read ``error_rate_5m`` /
    ``latency_p99_5m`` / ``request_rate_5m``. This bridges the two.

    Backward-compatible and idempotent: callers that already supply the logical
    names directly (unit tests, already-normalized replay records) pass through
    unchanged. A mapping is applied only when the enrichment source key is
    present, and it never overwrites an existing logical value — so normalizing
    twice, or normalizing already-logical input, is a no-op rather than a
    silent None-out.
    """
    # Enrichment source name -> logical name the rules read.
    _ALIASES = {
        "error_ratio_5m": "error_rate_5m",
        "latency_p99_5m_seconds": "latency_p99_5m",
        "request_rate_5m_rps": "request_rate_5m",
    }

    # Passthrough everything first (preserves logical names supplied directly).
    result = dict(raw_metrics)

    # Apply each alias only when the source is present and the logical target
    # isn't already populated with a real value.
    for src, dst in _ALIASES.items():
        if src in raw_metrics and result.get(dst) is None:
            result[dst] = raw_metrics[src]
    return result


class RuleEngine:
    """
    Deterministic pattern matcher for known incident types.

    Rules are evaluated in priority order (highest confidence first).
    First rule that matches wins (short-circuit evaluation).

    This handles ~60% of incidents in production (based on SRE experience).
    Remaining 40% are ambiguous and require LLM analysis.
    """

    async def analyze(
        self,
        alert: dict[str, Any],
        metrics: dict[str, Optional[float]],
        logs: list[str],
    ) -> Optional[RuleMatch]:
        """
        Attempt to match incident to known patterns.

        Args:
            alert: Alertmanager alert payload (labels, annotations)
            metrics: Prometheus metrics snapshot
            logs: Container log lines (last N lines)

        Returns:
            RuleMatch if pattern matched, None if ambiguous (requires LLM)

        Evaluation order:
        1. High-confidence rules (exact patterns) — confidence ≥0.90
        2. Medium-confidence rules (heuristics) — confidence 0.70-0.89
        3. If nothing matches → return None (escalate to LLM)
        """
        # Normalize enrichment's metric names to logical names ONCE before all patterns
        metrics = _normalize_metrics(metrics)

        alert_name = alert.get("labels", {}).get("alertname", "")

        # ── Autoscaler alerts: the alert names the problem exactly ───────────────
        rule = self._check_autoscaler_platform(alert, metrics)
        if rule:
            return rule

        if alert_name == "ScaleOutWithoutLoad":
            # Only the per-pod trend decides; nothing below applies to this
            # alert's signal (replicas vs traffic), so ambiguity goes to the LLM.
            return await self._check_scale_out_without_load(alert)

        # ── High-confidence rules (exact patterns, all synchronous) ──────────────
        rule = self._check_oom_kill(alert, logs)
        if rule:
            return rule

        rule = self._check_restart_loop(alert, logs)
        if rule:
            return rule

        # A leak that stopped growing is a last-resort verdict (IGNORE): every other
        # rule still gets its chance to explain the alert first.
        plateau = None
        rule = await self._check_memory_leak(alert_name, metrics, logs)
        if rule and rule.rule_name == "MEMORY_LEAK_PLATEAU":
            plateau = rule
        elif rule:
            return rule

        rule = await self._check_cpu_saturation(alert_name, metrics)
        if rule:
            return rule

        rule = self._check_gc_pressure(alert_name, metrics)
        if rule:
            return rule

        rule = self._check_traffic_spike(alert_name, metrics)
        if rule:
            return rule

        rule = self._check_disk_pressure(alert, logs)
        if rule:
            return rule

        # ── Medium-confidence rules (heuristics, synchronous) ─────────────────────
        rule = self._check_dependency_failure(logs)
        if rule:
            return rule

        rule = self._check_bad_deployment(alert, metrics, logs)
        if rule:
            return rule

        # ── Async patterns (require Prometheus query_range API) ──────────────────
        # These run LAST to preserve <50ms latency for the common fast patterns above.
        # Only reached if none of the 7 synchronous patterns matched (~40% of cases).
        rule = await self._check_goroutine_leak(alert_name, metrics, logs)
        if rule:
            return rule

        if plateau:
            return plateau

        # No rule matched → ambiguous, needs LLM
        log.info("No rule matched for alert %s — escalating to LLM", alert_name)
        return None

    # ===== Autoscaler (Kubernetes) =====

    def _check_autoscaler_platform(
        self, alert: dict, metrics: dict[str, Optional[float]],
    ) -> Optional[RuleMatch]:
        """
        Classify the platform autoscaler alerts. Their Prometheus rules already did
        the diagnosis, so the match is the alert itself; the action is IGNORE and
        escalation.py notifies a human (HUMAN_ONLY_ROOT_CAUSES).
        """
        labels = alert.get("labels", {}) or {}
        spec = _AUTOSCALER_ALERTS.get(labels.get("alertname", ""))
        if spec is None:
            return None
        root_cause, confidence, reasoning = spec

        target = labels.get("horizontalpodautoscaler") or labels.get("service") or "?"
        evidence = [f"Alert {labels['alertname']} on {labels.get('namespace', '?')}/{target}"]
        if labels.get("condition"):
            evidence.append(f"HPA condition {labels['condition']}=false")
        error_rate = metrics.get("error_rate_5m")
        latency = metrics.get("latency_p99_5m")
        if error_rate is not None:
            evidence.append(f"Error rate: {error_rate:.2%}")
        if latency is not None:
            evidence.append(f"P99 latency: {latency:.2f}s")

        return RuleMatch(
            matched=True,
            rule_name=re.sub(r"(?<!^)(?=[A-Z])", "_", labels["alertname"]).upper(),  # AUTOSCALER_AT_MAX
            root_cause=root_cause,
            confidence=confidence,
            evidence=evidence,
            recommended_action="IGNORE",
            reasoning=reasoning,
        )

    async def _check_scale_out_without_load(self, alert: dict) -> Optional[RuleMatch]:
        """
        ScaleOutWithoutLoad: replicas rose while traffic did not, so each request
        costs more. If the oldest pods' goroutines or heap keep climbing, a leak is
        being hidden by scaling → RESTART (the leak's own policy applies). Anything
        else (CPU spin, GC, a bad deploy) is left to the LLM.

        Per pod, not per service: total memory always rises when pods are added.
        """
        from trend_analysis import TrendClassifier

        labels = alert.get("labels", {}) or {}
        namespace, app = labels.get("namespace"), labels.get("app") or labels.get("service")
        if not namespace or not app:
            return None
        selector = (f'namespace="{_promql_label_value(namespace)}", '
                    f'app="{_promql_label_value(app)}"')

        # A RESTART takes a pod out of service. Only with headroom: at maxReplicas
        # it cuts capacity that is already short, so a human decides.
        hpa = labels.get("horizontalpodautoscaler") or app
        try:
            at_max = await self._hpa_at_max(namespace, hpa)
        except Exception as exc:
            fallbacks.record_fallback("scale_out_headroom", "llm", exc)
            return None
        if at_max:
            return RuleMatch(
                matched=True,
                rule_name="SCALE_OUT_AT_MAX",
                root_cause=RootCauseCategory.CAPACITY_LIMIT,
                confidence=0.90,
                evidence=[f"Replicas rose without more traffic ({namespace}/{app})",
                          f"HPA {hpa} is at maxReplicas: no headroom for a restart"],
                recommended_action="IGNORE",
                reasoning=(
                    "The autoscaler scaled out without more traffic (a leak or regression is "
                    "likely) and is now at maxReplicas. Restarting a pod would cut capacity that "
                    "is already exhausted, so a human must decide: raise maxReplicas temporarily, "
                    "then restart or roll back."
                ),
            )

        checks = (
            ("goroutine_count", GOROUTINE_LEAK_SLOPE_THRESHOLD, RootCauseCategory.GOROUTINE_LEAK,
             "goroutines/threads", lambda v: f"{v:.0f}", lambda s: f"{s * 60:.1f}/min"),
            ("heap_alloc_bytes", SCALE_OUT_HEAP_SLOPE_THRESHOLD, RootCauseCategory.MEMORY_LEAK,
             "heap", lambda v: f"{v / 1e6:.0f} MB", lambda s: f"{s * 60 / 1e6:.2f} MB/min"),
        )
        classifier = TrendClassifier()
        for signal, threshold, root_cause, what, fmt, fmt_slope in checks:
            expr = profile_expr(signal, MONITORED_JOB, selector=selector)
            if expr is None:
                continue
            try:
                trend = await classifier.analyze_metric(
                    metric_expr=_per_pod_max(expr), slope_threshold=threshold,
                    window_minutes=30, step_seconds=60,
                )
            except Exception as exc:
                fallbacks.record_fallback("scale_out_trend", "llm", exc, detail=signal)
                return None
            if not trend.is_rising:
                continue
            evidence = [
                f"Replicas rose over 30m while request rate stayed flat ({namespace}/{app})",
                f"Per-pod {what} rising {fmt(trend.start_value)} → {fmt(trend.end_value)} "
                f"({fmt_slope(trend.slope)}, R² {trend.confidence:.2f})",
            ]
            return RuleMatch(
                matched=True,
                rule_name="SCALE_OUT_LEAK",
                root_cause=root_cause,
                confidence=0.88,
                evidence=evidence,
                recommended_action="RESTART",
                reasoning=(
                    f"The autoscaler added pods without more traffic, and per-pod {what} keeps "
                    f"climbing ({fmt_slope(trend.slope)}): a leak is being hidden by scaling. "
                    "RESTART clears it; the code still needs a fix, or the HPA will scale out again."
                ),
            )
        return None

    async def _hpa_at_max(self, namespace: str, hpa: str) -> bool:
        """True if the HPA runs maxReplicas now. Raises when Prometheus can't answer."""
        import httpx
        from trend_analysis import TrendClassifier

        sel = (f'namespace="{_promql_label_value(namespace)}", '
               f'horizontalpodautoscaler="{_promql_label_value(hpa)}"')
        query = (f"kube_horizontalpodautoscaler_status_current_replicas{{{sel}}} >= on (namespace, horizontalpodautoscaler) "
                 f"kube_horizontalpodautoscaler_spec_max_replicas{{{sel}}}")
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{TrendClassifier().prometheus_url}/api/v1/query",
                                    params={"query": query})
            resp.raise_for_status()
            body = resp.json()
        if body.get("status") != "success":
            raise RuntimeError(f"Prometheus query failed: {body.get('error', 'unknown')}")
        return bool(body.get("data", {}).get("result"))

    # ===== High-Confidence Rules (≥0.90) =====

    def _check_oom_kill(self, alert: dict, logs: list[str]) -> Optional[RuleMatch]:
        """
        Detect OOM kills from kernel logs.

        Pattern: "Out of memory: Kill process" or "oom-kill"
        Confidence: 0.95 (very specific kernel message)
        Action: RESTART (only way to recover from OOM)
        """
        oom_patterns = [
            r"Out of memory.*Kill process",
            r"oom-kill",
            r"Killed process.*out of memory",
            r"Memory cgroup out of memory",
            # JVM out-of-memory signatures
            r"java\.lang\.OutOfMemoryError",
            r"GC overhead limit exceeded",
            r"Java heap space",
        ]

        evidence = []
        for line in logs:
            for pattern in oom_patterns:
                if re.search(pattern, line, re.IGNORECASE):
                    evidence.append(line.strip())

        if evidence:
            return RuleMatch(
                matched=True,
                rule_name="OOM_KILL",
                root_cause=RootCauseCategory.MEMORY_LEAK,
                confidence=0.95,
                evidence=evidence[:3],  # Show first 3 matching lines
                recommended_action="RESTART",
                reasoning=(
                    "Detected OOM kill in kernel logs. Process was terminated by OS "
                    "due to memory exhaustion. RESTART is required to recover."
                ),
            )
        return None

    def _check_restart_loop(self, alert: dict, logs: list[str]) -> Optional[RuleMatch]:
        """
        Detect crash loops (container restarting rapidly).

        Pattern: Multiple "Starting..." or "Exited with code" messages in short time
        Confidence: 0.92
        Action: ROLLBACK (likely bad deployment)
        """
        # Count restart indicators in logs
        restart_indicators = [
            r"Starting.*server",
            r"Listening on port",
            r"Exited with code",
            r"Container.*started",
            # JVM / Spring Boot: ONE canonical "(re)started" line only. The other
            # boot boilerplate (Tomcat/context-init) co-occurs on a SINGLE healthy
            # startup, which would count one normal restart as 3 and misfire the
            # >=3 loop threshold → spurious ROLLBACK. One line = one restart, at
            # the same granularity as the Go indicators above.
            r"Started \w+ in [\d.]+ seconds",
        ]

        restart_count = 0
        evidence = []
        for line in logs:
            for pattern in restart_indicators:
                if re.search(pattern, line, re.IGNORECASE):
                    restart_count += 1
                    if len(evidence) < 3:
                        evidence.append(line.strip())

        # If we see >3 restarts in recent logs, it's a crash loop
        if restart_count >= 3:
            return RuleMatch(
                matched=True,
                rule_name="RESTART_LOOP",
                root_cause=RootCauseCategory.BAD_DEPLOYMENT,
                confidence=0.92,
                evidence=evidence,
                recommended_action="ROLLBACK",
                reasoning=(
                    f"Detected {restart_count} restart events in recent logs. "
                    "This indicates a crash loop, likely caused by a bad deployment. "
                    "ROLLBACK to previous stable version."
                ),
            )
        return None

    async def _check_memory_leak(
        self,
        alert_name: str,
        metrics: dict[str, Optional[float]],
        logs: list[str],
    ) -> Optional[RuleMatch]:
        """
        Detect memory leaks using trend analysis (Workstream 2).

        Pattern: Rising memory usage over time + elevated absolute usage
        Confidence: 0.88 (trend-based) or 0.75 (static fallback)
        Action: RESTART (clears leaked memory)

        This now uses TrendClassifier to distinguish real leaks (continuous growth)
        from load-driven increases (rise then stabilize). Falls back to static
        threshold if Prometheus is unavailable.

        Retained leak that has stopped growing (heap flat, enough samples):
        MEMORY_LEAK_PLATEAU, action IGNORE — a deterministic answer instead of an
        LLM call, and no automatic restart for a leak that is not getting worse.

        Configuration:
        - Gate 1: MEMORY_LEAK_MIN_BYTES (default 100 MiB = the alert threshold)
        - Slope threshold: 10 MB/min (configurable via HEAP_LEAK_SLOPE_THRESHOLD)
        """
        from trend_analysis import TrendClassifier

        # Memory alerts only. A bare "Saturation" used to qualify too, which let a
        # CPU-saturation alert with a stale retained leak be diagnosed as a memory
        # leak (and pre-empt the CPU/GC/traffic rules).
        is_memory_alert = "Memory" in alert_name
        if not is_memory_alert:
            return None

        memory_usage = metrics.get("memleak_bytes_allocated")
        if memory_usage is None:
            return None

        # Gate 1: Absolute threshold (prevents false positive on normal baseline)
        STATIC_THRESHOLD = MEMORY_LEAK_MIN_BYTES
        if memory_usage < STATIC_THRESHOLD:
            return None

        # Collect log evidence (used by both trend and static paths)
        memory_log_patterns = [
            r"malloc.*failed",
            r"out of memory",
            r"cannot allocate",
            r"memory exhausted",
        ]
        memory_warnings = []
        for line in logs:
            for pattern in memory_log_patterns:
                if re.search(pattern, line, re.IGNORECASE):
                    memory_warnings.append(line.strip())
                    if len(memory_warnings) >= 2:
                        break

        # Gate 2: Trend analysis (PRIMARY - distinguishes leak from stable high usage)
        classifier = TrendClassifier()
        try:
            trend = await classifier.analyze_metric(
                metric_expr=profile_expr("heap_alloc_bytes", MONITORED_JOB),
                slope_threshold=HEAP_LEAK_SLOPE_THRESHOLD,
                window_minutes=10,
                step_seconds=30,
            )

            if not trend.is_rising:
                # Only call it "flat" with real evidence: enough samples and a slope
                # below the leak threshold. Too little data, or a noisy climb (slope
                # high but a poor fit), stays undecided → the LLM path, as before.
                flat_limit = HEAP_LEAK_SLOPE_THRESHOLD * MEMORY_LEAK_PLATEAU_MAX_SLOPE_FRACTION
                if trend.data_points < 3 or abs(trend.slope) > flat_limit:
                    log.debug(
                        "Memory elevated (%.2f GB) but trend inconclusive (points=%d, slope=%.2f MB/min)",
                        memory_usage / 1e9, trend.data_points, (trend.slope * 60) / 1e6,
                    )
                    return None
                retained_mb = memory_usage / 1e6
                slope_mb = (trend.slope * 60) / 1e6
                return RuleMatch(
                    matched=True,
                    rule_name="MEMORY_LEAK_PLATEAU",
                    root_cause=RootCauseCategory.MEMORY_LEAK,
                    confidence=MEMORY_LEAK_PLATEAU_CONFIDENCE,
                    evidence=[
                        f"Retained leak: {retained_mb:.0f} MB (alert threshold {STATIC_THRESHOLD / 1e6:.0f} MB)",
                        f"Heap flat over {trend.window_duration_sec / 60:.0f}min "
                        f"(slope {slope_mb:.2f} MB/min, {trend.data_points} samples)",
                    ] + memory_warnings[:2],
                    recommended_action="IGNORE",
                    reasoning=(
                        f"{retained_mb:.0f} MB of leaked memory is still retained, but the heap has been flat "
                        f"for {trend.window_duration_sec / 60:.0f} minutes ({slope_mb:.2f} MB/min): the leak "
                        "is not growing, so no automatic restart. The memory is only reclaimed by a restart "
                        "(or /chaos/reset for injected leaks); schedule one if the retained amount matters."
                    ),
                )

            # Trend-based match (high confidence)
            confidence = 0.88
            signals = [
                f"Memory rising from {trend.start_value / 1e9:.2f} GB → {trend.end_value / 1e9:.2f} GB "
                f"over {trend.window_duration_sec / 60:.0f}min (slope: {(trend.slope * 60) / 1e6:.1f} MB/min)",
                f"Current memory: {memory_usage / 1e9:.2f} GB (threshold: {STATIC_THRESHOLD / 1e6:.0f} MB)",
                f"Trend confidence: {trend.confidence:.2f} (R² fit)",
            ]

            if memory_warnings:
                confidence += 0.05
                signals.append(f"{len(memory_warnings)} memory allocation warnings in logs")

            return RuleMatch(
                matched=True,
                rule_name="MEMORY_LEAK",
                root_cause=RootCauseCategory.MEMORY_LEAK,
                confidence=min(1.0, confidence),
                evidence=signals + memory_warnings[:2],
                recommended_action="RESTART",
                reasoning=(
                    f"Detected memory leak: heap allocation has grown from {trend.start_value / 1e9:.2f} GB to "
                    f"{trend.end_value / 1e9:.2f} GB over the past {trend.window_duration_sec / 60:.0f}min with "
                    f"sustained positive slope ({(trend.slope * 60) / 1e6:.1f} MB/min). This indicates memory is "
                    "being allocated without proper cleanup. RESTART will clear leaked memory and restore normal operation."
                ),
            )

        except Exception as exc:
            fallbacks.record_fallback("memory_leak_trend", "static_threshold", exc)

            # FALLBACK: Static threshold logic (lower confidence)
            signals = [
                f"Memory usage: {memory_usage / 1e9:.2f} GB (threshold: {STATIC_THRESHOLD / 1e6:.0f} MB)",
                "MemorySaturation alert fired",
            ]

            if memory_warnings:
                signals.append(f"{len(memory_warnings)} memory allocation warnings in logs")

            # Require at least 2 signals for static match
            if len(signals) >= 2:
                return RuleMatch(
                    matched=True,
                    rule_name="MEMORY_LEAK",
                    root_cause=RootCauseCategory.MEMORY_LEAK,
                    confidence=0.75,  # Lower confidence without trend data
                    evidence=signals + memory_warnings[:2],
                    recommended_action="RESTART",
                    reasoning=(
                        "Multiple signals indicate memory leak: "
                        f"{', '.join(signals)}. "
                        "(Trend analysis unavailable - using static threshold). "
                        "RESTART will clear leaked memory and restore normal operation."
                    ),
                )

        return None

    async def _check_cpu_saturation(
        self,
        alert_name: str,
        metrics: dict[str, Optional[float]],
    ) -> Optional[RuleMatch]:
        """
        Detect CPU saturation using trend analysis for EFFICIENCY variant (Workstream 2).

        Two variants:
        1. CPU_SATURATION_TRAFFIC: High CPU + high traffic → SCALE (synchronous, no trend needed)
        2. CPU_SATURATION_EFFICIENCY: Rising CPU + normal traffic → RESTART (uses trend analysis)

        Confidence: 0.85 (traffic), 0.82 (efficiency with trend), 0.70 (efficiency static fallback)
        """
        from trend_analysis import TrendClassifier

        is_cpu_alert = "CPU" in alert_name or "Saturation" in alert_name
        if not is_cpu_alert:
            return None

        cpu_usage = metrics.get("cpu_usage_percent")
        request_rate = metrics.get("request_rate_5m")

        if cpu_usage is None:
            return None

        # High CPU defined as >80%
        STATIC_CPU_THRESHOLD = 80.0
        is_high_cpu = cpu_usage > STATIC_CPU_THRESHOLD

        # Check if traffic is also high (would explain high CPU)
        TRAFFIC_THRESHOLD = 1000  # rps
        is_traffic_spike = request_rate and request_rate > TRAFFIC_THRESHOLD

        if is_high_cpu:
            if is_traffic_spike:
                # VARIANT 1: High CPU + high traffic → scale out (SYNCHRONOUS, no trend needed)
                return RuleMatch(
                    matched=True,
                    rule_name="CPU_SATURATION_TRAFFIC",
                    root_cause=RootCauseCategory.TRAFFIC_SPIKE,
                    confidence=0.85,
                    evidence=[
                        f"CPU usage: {cpu_usage:.1f}%",
                        f"Request rate: {request_rate:.1f} rps (elevated)",
                    ],
                    recommended_action="SCALE",
                    reasoning=(
                        "High CPU correlates with elevated traffic. "
                        "SCALE horizontally to distribute load."
                    ),
                )
            else:
                # VARIANT 2: High CPU + normal traffic → efficiency problem (USE TREND ANALYSIS)
                # This distinguishes runaway CPU (leak, stuck loop) from legitimate baseline

                classifier = TrendClassifier()
                try:
                    # Use CPU user time as the metric (more precise than cpu_usage_percent)
                    cpu_trend = await classifier.analyze_metric(
                        metric_expr=profile_expr("cpu_rate", MONITORED_JOB),
                        slope_threshold=0.01,  # 1% increase per second = runaway
                        window_minutes=10,
                        step_seconds=30,
                    )

                    if not cpu_trend.is_rising:
                        # CPU is high but stable → legitimate load, not runaway
                        log.debug(
                            "CPU usage is elevated (%.1f%%) but stable (slope=%.4f) — not runaway",
                            cpu_usage,
                            cpu_trend.slope,
                        )
                        return None

                    # Trend-based efficiency match (high confidence)
                    confidence = 0.82
                    signals = [
                        f"CPU rising from {cpu_trend.start_value * 100:.1f}% → {cpu_trend.end_value * 100:.1f}% "
                        f"over {cpu_trend.window_duration_sec / 60:.0f}min (slope: {cpu_trend.slope * 100:.2f}%/sec)",
                        f"Current CPU: {cpu_usage:.1f}% (threshold: {STATIC_CPU_THRESHOLD}%)",
                        f"Request rate: {request_rate or 0:.1f} rps (normal, not traffic-driven)",
                        f"Trend confidence: {cpu_trend.confidence:.2f} (R² fit)",
                    ]

                    return RuleMatch(
                        matched=True,
                        rule_name="CPU_SATURATION_EFFICIENCY",
                        root_cause=RootCauseCategory.CPU_SATURATION,
                        confidence=min(1.0, confidence),
                        evidence=signals,
                        recommended_action="RESTART",
                        reasoning=(
                            f"Detected runaway CPU: usage has grown from {cpu_trend.start_value * 100:.1f}% to "
                            f"{cpu_trend.end_value * 100:.1f}% over the past {cpu_trend.window_duration_sec / 60:.0f}min "
                            f"with sustained positive slope ({cpu_trend.slope * 100:.2f}%/sec) despite normal traffic. "
                            "This indicates inefficiency (stuck loop, goroutine leak, or algorithmic issue). "
                            "RESTART to reset state."
                        ),
                    )

                except Exception as exc:
                    fallbacks.record_fallback("cpu_efficiency_trend", "static_threshold", exc)

                    # FALLBACK: Static threshold logic (lower confidence)
                    return RuleMatch(
                        matched=True,
                        rule_name="CPU_SATURATION_EFFICIENCY",
                        root_cause=RootCauseCategory.CPU_SATURATION,
                        confidence=0.70,  # Lower confidence without trend data
                        evidence=[
                            f"CPU usage: {cpu_usage:.1f}% (threshold: {STATIC_CPU_THRESHOLD}%)",
                            f"Request rate: {request_rate or 0:.1f} rps (normal)",
                        ],
                        recommended_action="RESTART",
                        reasoning=(
                            "High CPU with normal traffic suggests inefficiency "
                            "(e.g., stuck loop, goroutine leak). "
                            "(Trend analysis unavailable - using static threshold). "
                            "RESTART to reset state."
                        ),
                    )

        return None

    def _check_traffic_spike(
        self,
        alert_name: str,
        metrics: dict[str, Optional[float]],
    ) -> Optional[RuleMatch]:
        """
        Detect traffic spikes causing capacity issues.

        Pattern: Error rate spike + latency spike + traffic spike
        Confidence: 0.87
        Action: SCALE
        """
        error_rate = metrics.get("error_rate_5m", 0.0)
        latency_p99 = metrics.get("latency_p99_5m")
        request_rate = metrics.get("request_rate_5m")

        if request_rate is None:
            return None

        # Define "spike" as >2x normal traffic (in production, use anomaly detection)
        is_traffic_spike = request_rate > 1000  # Example threshold

        # Also check if errors/latency are elevated
        is_high_errors = error_rate and error_rate > 0.01  # >1% error rate
        is_high_latency = latency_p99 and latency_p99 > 1.0  # >1s P99

        signals = []
        if is_traffic_spike:
            signals.append(f"Request rate: {request_rate:.1f} rps (spike detected)")
        if is_high_errors:
            signals.append(f"Error rate: {error_rate:.2%}")
        if is_high_latency:
            signals.append(f"P99 latency: {latency_p99:.2f}s")

        # Need traffic spike + at least one other signal
        if is_traffic_spike and (is_high_errors or is_high_latency):
            return RuleMatch(
                matched=True,
                rule_name="TRAFFIC_SPIKE",
                root_cause=RootCauseCategory.TRAFFIC_SPIKE,
                confidence=0.87,
                evidence=signals,
                recommended_action="SCALE",
                reasoning=(
                    "Traffic spike is overwhelming current capacity. "
                    f"{', '.join(signals)}. "
                    "SCALE horizontally to handle increased load."
                ),
            )
        return None

    def _check_gc_pressure(
        self,
        alert_name: str,
        metrics: dict[str, Optional[float]],
    ) -> Optional[RuleMatch]:
        """
        Detect JVM garbage-collection pressure (JVM-only pattern).

        Signal: `gc_pause_mean_seconds` (mean GC pause over 5m), which the metric
        profile only populates for the jvm runtime (Go's snapshot never carries
        this key, so this rule is a no-op for Go). A sustained high mean pause
        indicates the heap is under pressure / churning — the JVM analog of a
        memory problem heading toward OutOfMemoryError.

        Confidence: 0.85 (a >100ms mean pause is pathological — healthy JVM GC
        pauses are single-digit ms — so this clears the 0.85 rule-acceptance gate
        in agent.py and fires deterministically rather than escalating to the LLM).
        Action: RESTART (clears heap state; a real fix is heap sizing / leak
        investigation, surfaced in the reasoning).
        Root cause maps to MEMORY_LEAK so the existing deny-by-default policy
        entry applies unchanged (no new policy matrix entry required).
        """
        gc_pause = metrics.get("gc_pause_mean_seconds")
        if gc_pause is None:
            return None  # not a JVM service (or no GC data) → skip

        if gc_pause <= GC_PAUSE_MEAN_THRESHOLD:
            return None

        # Corroboration (mirrors CPU_SATURATION_EFFICIENCY): only treat high GC as
        # a heap problem when traffic is NORMAL. Under a traffic spike, elevated GC
        # is load-driven — don't auto-RESTART; let TRAFFIC_SPIKE (SCALE) or the LLM
        # adjudicate. This keeps the 0.85 auto-fire honest (single corroborated case).
        request_rate = metrics.get("request_rate_5m")
        TRAFFIC_THRESHOLD = 1000  # rps; same threshold as CPU/traffic rules
        if request_rate and request_rate > TRAFFIC_THRESHOLD:
            return None

        signals = [
            f"Mean GC pause: {gc_pause * 1000:.0f}ms "
            f"(threshold: {GC_PAUSE_MEAN_THRESHOLD * 1000:.0f}ms)",
            f"Request rate: {request_rate or 0:.0f} rps (normal, not traffic-driven)",
        ]
        return RuleMatch(
            matched=True,
            rule_name="GC_PRESSURE",
            root_cause=RootCauseCategory.MEMORY_LEAK,
            confidence=0.85,
            evidence=signals,
            recommended_action="RESTART",
            reasoning=(
                f"Sustained JVM GC pressure (mean pause {gc_pause * 1000:.0f}ms) indicates the "
                "heap is churning under memory pressure, degrading latency and heading toward "
                "OutOfMemoryError. RESTART clears heap state; follow up by reviewing heap sizing "
                "(-Xmx) and investigating for a memory leak."
            ),
        )

    def _check_disk_pressure(self, alert: dict, logs: list[str]) -> Optional[RuleMatch]:
        """
        Detect disk exhaustion from ENOSPC log signatures.

        Learned from recorded incidents (see scripts/propose_rules.py): recurring
        DiskPressure alerts were escalating to the LLM because no deterministic rule
        covered them. Pattern: writes failing with "no space left on device".
        Confidence: 0.93 (very specific kernel/syscall message)
        Action: SCALE (add capacity/volume — RESTART does not reclaim space)
        """
        disk_patterns = [
            r"no space left on device",
            r"disk (?:usage|full)",
            r"ENOSPC",
            r"write failed.*space",
        ]

        evidence = []
        for line in logs:
            for pattern in disk_patterns:
                if re.search(pattern, line, re.IGNORECASE):
                    evidence.append(line.strip())
                    break

        if evidence:
            return RuleMatch(
                matched=True,
                rule_name="DISK_PRESSURE",
                root_cause=RootCauseCategory.DISK_PRESSURE,
                confidence=0.93,
                evidence=evidence[:3],
                recommended_action="SCALE",
                reasoning=(
                    "Disk is exhausted — writes are failing with ENOSPC. "
                    f"{'; '.join(evidence[:2])}. "
                    "SCALE to add capacity; a RESTART would not reclaim space."
                ),
            )
        return None

    # ===== Medium-Confidence Rules (0.70-0.89) =====

    def _check_dependency_failure(self, logs: list[str]) -> Optional[RuleMatch]:
        """
        Detect dependency failures (database, Redis, external API).

        Pattern: Connection errors, timeouts, DNS failures
        Confidence: 0.75 (heuristic, could be transient)
        Action: RESTART (clears connection pools, re-establishes connections)
        """
        dependency_patterns = [
            r"connection refused",
            r"dial tcp.*timeout",
            r"no such host",
            r"database.*unavailable",
            r"redis.*connection.*failed",
            r"timeout.*waiting.*connection",
            # JVM driver / client exception signatures
            r"PSQLException",
            r"JedisConnectionException",
            r"SQLTransientConnectionException",
            r"Connection is not available, request timed out",
            r"UnknownHostException",
            r"ConnectException",
        ]

        evidence = []
        for line in logs:
            for pattern in dependency_patterns:
                if re.search(pattern, line, re.IGNORECASE):
                    evidence.append(line.strip())
                    if len(evidence) >= 3:
                        break

        if evidence:
            return RuleMatch(
                matched=True,
                rule_name="DEPENDENCY_FAILURE",
                root_cause=RootCauseCategory.DEPENDENCY_FAILURE,
                confidence=0.75,
                evidence=evidence,
                recommended_action="RESTART",
                reasoning=(
                    "Detected connection errors to external dependencies. "
                    "RESTART will clear stale connection pools and retry connections. "
                    "If problem persists, check dependency health."
                ),
            )
        return None

    def _check_bad_deployment(
        self,
        alert: dict,
        metrics: dict[str, Optional[float]],
        logs: list[str],
    ) -> Optional[RuleMatch]:
        """
        Detect bad deployments (new code causing errors).

        Pattern: Error spike + recent deployment timestamp + startup errors
        Confidence: 0.78 (heuristic)
        Action: ROLLBACK
        """
        error_rate = metrics.get("error_rate_5m", 0.0)
        is_high_errors = error_rate and error_rate > 0.05  # >5% errors

        # Check logs for startup errors
        startup_error_patterns = [
            r"panic:",
            r"fatal error",
            r"failed to start",
            r"initialization.*failed",
            # JVM / Spring Boot startup-failure signatures
            r"APPLICATION FAILED TO START",
            r"Exception in thread",
            r"Caused by:",
            r"BeanCreationException",
            r"UnsatisfiedDependencyException",
        ]
        startup_errors = []
        for line in logs:
            for pattern in startup_error_patterns:
                if re.search(pattern, line, re.IGNORECASE):
                    startup_errors.append(line.strip())

        # Check if alert just started (suggests recent change)
        # In production, correlate with deployment events from K8s
        alert_age_str = alert.get("annotations", {}).get("age", "")
        is_recent_alert = "minute" in alert_age_str or "second" in alert_age_str

        signals = []
        if is_high_errors:
            signals.append(f"Error rate: {error_rate:.2%}")
        if startup_errors:
            signals.append(f"{len(startup_errors)} startup errors in logs")
        if is_recent_alert:
            signals.append("Alert recently fired (suggests new deployment)")

        # Need at least 2 signals
        if len(signals) >= 2:
            return RuleMatch(
                matched=True,
                rule_name="BAD_DEPLOYMENT",
                root_cause=RootCauseCategory.BAD_DEPLOYMENT,
                confidence=0.78,
                evidence=signals + startup_errors[:2],
                recommended_action="ROLLBACK",
                reasoning=(
                    "Correlation between error spike and recent changes suggests bad deployment. "
                    f"{', '.join(signals)}. "
                    "ROLLBACK to previous stable version."
                ),
            )
        return None

    async def _check_goroutine_leak(
        self,
        alert_name: str,
        metrics: dict[str, Optional[float]],
        logs: list[str],
    ) -> Optional[RuleMatch]:
        """
        Detect goroutine leaks using trend analysis.

        Pattern: Rising goroutine count over time + elevated absolute count
        Confidence: 0.85 (base) + boosters
        Action: RESTART (terminates leaked goroutines)

        This uses the new trend-detection utility to distinguish real leaks
        (continuous growth) from load-driven increases (rise then stabilize).

        Configuration (tunable via env vars):
        - GOROUTINE_LEAK_SLOPE_THRESHOLD: Min growth rate to classify as leak
        - GOROUTINE_LEAK_BASELINE: Expected normal goroutine count
        - GOROUTINE_LEAK_BASELINE_MULTIPLIER: Absolute threshold = baseline * multiplier
        - HEAP_LEAK_SLOPE_THRESHOLD: Heap growth rate for confidence booster

        See Grafana dashboard for current baseline:
        http://localhost:3000/d/target-service/runtime-metrics
        """
        from trend_analysis import TrendClassifier

        # Check current goroutine count
        current_goroutines = metrics.get("runtime_goroutines")
        if current_goroutines is None:
            return None

        # Gate 1: Absolute threshold (prevents false positive on normal startup ramp)
        absolute_threshold = GOROUTINE_LEAK_BASELINE * GOROUTINE_LEAK_BASELINE_MULTIPLIER
        if current_goroutines < absolute_threshold:
            return None  # Count is elevated but not extreme

        # Gate 2: Trend analysis (REQUIRED - distinguishes leak from stable high load)
        classifier = TrendClassifier()
        try:
            trend = await classifier.analyze_metric(
                metric_expr=profile_expr("goroutine_count", MONITORED_JOB),
                slope_threshold=GOROUTINE_LEAK_SLOPE_THRESHOLD,
                window_minutes=10,
                step_seconds=30,
            )

            if not trend.is_rising:
                # Goroutine count is high but stable → legitimate load, not a leak
                log.debug(
                    "Goroutine count is elevated (%d) but stable (slope=%.4f) — not a leak",
                    current_goroutines,
                    trend.slope,
                )
                return None

        except Exception as exc:
            fallbacks.record_fallback("goroutine_leak_trend", "static_threshold", exc)

            # FALLBACK: Static threshold only (lower confidence)
            signals = [
                f"Goroutine count: {current_goroutines:.0f} (threshold: {absolute_threshold:.0f})",
                "(Trend analysis unavailable - using static threshold)",
            ]

            return RuleMatch(
                matched=True,
                rule_name="GOROUTINE_LEAK",
                root_cause=RootCauseCategory.GOROUTINE_LEAK,
                confidence=0.70,  # Lower confidence without trend data
                evidence=signals,
                recommended_action="RESTART",
                reasoning=(
                    f"Goroutine count ({current_goroutines:.0f}) exceeds threshold ({absolute_threshold:.0f}). "
                    "Trend analysis unavailable - using static threshold. "
                    "RESTART will terminate goroutines and restore normal operation."
                ),
            )

        # Base confidence: trend + absolute threshold matched
        confidence = 0.85
        signals = [
            f"Goroutine count rising from {trend.start_value:.0f} → {trend.end_value:.0f} "
            f"over {trend.window_duration_sec / 60:.0f}min (slope: {trend.slope * 60:.1f}/min)",
            f"Current goroutine count: {current_goroutines:.0f} "
            f"(baseline: {GOROUTINE_LEAK_BASELINE}, threshold: {absolute_threshold:.0f})",
            f"Trend confidence: {trend.confidence:.2f} (R² fit)",
        ]

        # Confidence booster 1: Heap memory also rising (goroutine leak often causes memory leak)
        try:
            heap_trend = await classifier.analyze_metric(
                metric_expr=profile_expr("heap_inuse_bytes", MONITORED_JOB),
                slope_threshold=HEAP_LEAK_SLOPE_THRESHOLD,
                window_minutes=10,
                step_seconds=30,
            )
            if heap_trend.is_rising:
                confidence += 0.08
                heap_mb_per_min = (heap_trend.slope * 60) / 1_000_000
                signals.append(
                    f"Heap memory also rising: {heap_mb_per_min:.1f} MB/min (confirms leak)"
                )
        except Exception as exc:
            fallbacks.record_fallback("heap_trend_booster", "skipped", exc)

        # Confidence booster 2: Log warnings about goroutine/channel issues
        goroutine_log_patterns = [
            r"goroutine.*leak",
            r"deadlock",
            r"channel.*block",
            r"context.*cancel",
            r"too many.*goroutine",
        ]
        goroutine_warnings = []
        for line in logs:
            for pattern in goroutine_log_patterns:
                if re.search(pattern, line, re.IGNORECASE):
                    goroutine_warnings.append(line.strip())
                    if len(goroutine_warnings) >= 2:
                        break

        if goroutine_warnings:
            confidence += 0.05
            signals.append(f"{len(goroutine_warnings)} goroutine-related warnings in logs")

        # Confidence booster 3: No recent traffic spike (rules out load-driven explanation)
        # Read the logical name produced by _normalize_metrics() (consistent with
        # every other pattern), not enrichment's raw request_rate_5m_rps.
        request_rate = metrics.get("request_rate_5m", 0.0)
        is_traffic_spike = request_rate and request_rate > 1000  # Reuse threshold from traffic spike rule
        if not is_traffic_spike:
            confidence += 0.05
            signals.append(
                f"No traffic spike detected (RPS: {request_rate:.1f}) — rules out load explanation"
            )

        return RuleMatch(
            matched=True,
            rule_name="GOROUTINE_LEAK",
            root_cause=RootCauseCategory.GOROUTINE_LEAK,
            confidence=min(1.0, confidence),  # Cap at 1.0
            evidence=signals + goroutine_warnings[:2],
            recommended_action="RESTART",
            reasoning=(
                f"Detected goroutine leak: goroutine count has grown from {trend.start_value:.0f} to "
                f"{trend.end_value:.0f} over the past {trend.window_duration_sec / 60:.0f}min with sustained "
                f"positive slope ({trend.slope * 60:.1f}/min). This indicates goroutines are being spawned "
                "without cleanup, likely due to channel deadlock, missing context cancellation, or stuck "
                "background workers. RESTART will terminate leaked goroutines and restore normal operation."
            ),
        )