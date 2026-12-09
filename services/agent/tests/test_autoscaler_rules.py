"""
Autoscaler alerts (k8s/rules/autoscaler_alerts.yml) in the agent:

- Platform alerts (at max, pods pending, HPA broken or flapping) are classified as
  capacity_limit / autoscaler_misconfigured, never acted on, and escalated.
- ScaleOutWithoutLoad RESTARTs only when a per-pod leak trend corroborates it;
  otherwise the LLM decides.
"""
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

import escalation
from metric_profiles import metric_expr
import platform_alerts
from platform_alerts import ALERT_ROOT_CAUSES, HUMAN_ONLY_ROOT_CAUSES
from policy import ActionType, PolicyEngine, RootCauseCategory, check_policy
from rules import _AUTOSCALER_ALERTS, RuleEngine, _per_pod_max, _promql_label_value
from trend_analysis import TrendAnalysis

BUSINESS_HOURS = datetime(2026, 1, 7, 11, 0)
HPA_LABELS = {"namespace": "aether-guard", "horizontalpodautoscaler": "target-service",
              "service": "target-service", "category": "autoscaler", "severity": "warning"}


def alert(name, **labels):
    return {"labels": {"alertname": name, **HPA_LABELS, **labels}, "annotations": {}}


def trend(rising, start=100.0, end=200.0, slope=1.0):
    return TrendAnalysis(is_rising=rising, slope=slope, confidence=0.95 if rising else 0.1,
                         data_points=30, window_duration_sec=1800, start_value=start, end_value=end)


# ── Platform alerts ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("name,cause", [
    ("AutoscalerAtMax", RootCauseCategory.CAPACITY_LIMIT),
    ("ScaledPodsPending", RootCauseCategory.CAPACITY_LIMIT),
    ("AutoscalerUnableToScale", RootCauseCategory.AUTOSCALER_MISCONFIGURED),
    ("AutoscalerFlapping", RootCauseCategory.AUTOSCALER_MISCONFIGURED),
])
@pytest.mark.asyncio
async def test_platform_alert_is_classified_and_never_acted_on(name, cause):
    # OOM lines in the logs must not turn a capacity problem into a RESTART.
    logs = ["fatal error: runtime: out of memory", "OOMKilled"]
    match = await RuleEngine().analyze(alert(name), {"error_rate_5m": 0.08}, logs)
    assert match.root_cause is cause
    assert match.recommended_action == "IGNORE"
    assert match.confidence >= 0.85  # agent.py accepts rule matches at ≥0.85 (no LLM)
    assert any("8.00%" in e for e in match.evidence)
    assert match.rule_name == match.rule_name.upper() and "_" in match.rule_name


@pytest.mark.asyncio
async def test_unable_to_scale_evidence_names_the_condition():
    match = await RuleEngine().analyze(alert("AutoscalerUnableToScale", condition="ScalingActive"), {}, [])
    assert "HPA condition ScalingActive=false" in match.evidence


@pytest.mark.parametrize("cause", sorted(HUMAN_ONLY_ROOT_CAUSES))
@pytest.mark.parametrize("severity", ["warning", "critical"])
def test_policy_only_allows_ignore_for_platform_causes(cause, severity):
    for action in ("RESTART", "SCALE", "ROLLBACK"):
        decision = check_policy(action, severity, cause, timestamp=BUSINESS_HOURS)
        assert not decision.allowed
        assert "forbidden" in decision.reason
    assert PolicyEngine().evaluate(ActionType.IGNORE, severity, RootCauseCategory(cause),
                                   timestamp=BUSINESS_HOURS).allowed


def test_platform_causes_escalate_even_when_certain():
    analysis = {"alertname": "AutoscalerAtMax", "action": "IGNORE", "root_cause": "capacity_limit",
                "confidence": 0.95, "remediation": {"executed": False, "outcome": "no_op"}}
    assert escalation.escalation_reason(analysis, confidence_threshold=0.6) == "requires_human"


@pytest.mark.asyncio
async def test_unrelated_alert_is_not_classified_as_autoscaler():
    match = await RuleEngine().analyze({"labels": {"alertname": "SLOLatencyP99Breach"}}, {}, [])
    assert match is None or match.root_cause.value not in HUMAN_ONLY_ROOT_CAUSES


# ── ScaleOutWithoutLoad ──────────────────────────────────────────────────────

SCALE_OUT = alert("ScaleOutWithoutLoad", app="target-service")


@pytest.fixture(autouse=True)
def headroom(monkeypatch):
    """Default: the HPA has headroom. Tests override _hpa_at_max as needed."""
    mock = AsyncMock(return_value=False)
    monkeypatch.setattr(RuleEngine, "_hpa_at_max", mock)
    return mock


@pytest.mark.asyncio
async def test_scale_out_at_max_replicas_never_restarts(headroom):
    headroom.return_value = True
    with patch("trend_analysis.TrendClassifier") as cls:
        cls.return_value.analyze_metric = AsyncMock(return_value=trend(True))
        match = await RuleEngine().analyze(SCALE_OUT, {}, [])
    assert match.recommended_action == "IGNORE"
    assert match.root_cause is RootCauseCategory.CAPACITY_LIMIT
    headroom.assert_awaited_once_with("aether-guard", "target-service")


@pytest.mark.asyncio
async def test_scale_out_with_unknown_headroom_goes_to_the_llm(headroom):
    headroom.side_effect = RuntimeError("prometheus down")
    with patch("trend_analysis.TrendClassifier") as cls:
        cls.return_value.analyze_metric = AsyncMock(return_value=trend(True))
        assert await RuleEngine().analyze(SCALE_OUT, {}, []) is None


@pytest.mark.asyncio
async def test_scale_out_with_rising_per_pod_goroutines_is_a_goroutine_leak():
    with patch("trend_analysis.TrendClassifier") as cls:
        cls.return_value.analyze_metric = AsyncMock(return_value=trend(True, 60, 900, slope=0.5))
        match = await RuleEngine().analyze(SCALE_OUT, {}, [])
    assert match.root_cause is RootCauseCategory.GOROUTINE_LEAK
    assert match.recommended_action == "RESTART"
    assert match.rule_name == "SCALE_OUT_LEAK"
    query = cls.return_value.analyze_metric.call_args.kwargs["metric_expr"]
    assert query == 'max(go_goroutines{namespace="aether-guard", app="target-service"})'
    assert check_policy("RESTART", "warning", match.root_cause.value).allowed


@pytest.mark.asyncio
async def test_scale_out_with_rising_per_pod_heap_is_a_memory_leak():
    with patch("trend_analysis.TrendClassifier") as cls:
        cls.return_value.analyze_metric = AsyncMock(
            side_effect=[trend(False), trend(True, 40e6, 110e6, slope=40_000)])
        match = await RuleEngine().analyze(SCALE_OUT, {}, [])
    assert match.root_cause is RootCauseCategory.MEMORY_LEAK
    assert match.recommended_action == "RESTART"
    assert "40 MB → 110 MB" in match.evidence[1]
    assert check_policy("RESTART", "warning", "memory_leak").allowed


@pytest.mark.asyncio
async def test_scale_out_without_a_leak_trend_goes_to_the_llm():
    # High CPU/memory snapshot values must not trigger the generic rules either.
    metrics = {"memleak_bytes_allocated": 2e9, "runtime_goroutines": 5000, "cpu_usage_pct": 95}
    with patch("trend_analysis.TrendClassifier") as cls:
        cls.return_value.analyze_metric = AsyncMock(return_value=trend(False))
        logs = ["Memory cgroup out of memory: Killed process 1", "dial tcp 10.0.0.1:5432: connection refused"]
        assert await RuleEngine().analyze(SCALE_OUT, metrics, logs) is None


@pytest.mark.asyncio
async def test_scale_out_trend_failure_goes_to_the_llm():
    with patch("trend_analysis.TrendClassifier") as cls:
        cls.return_value.analyze_metric = AsyncMock(side_effect=RuntimeError("prometheus down"))
        assert await RuleEngine().analyze(SCALE_OUT, {}, []) is None


@pytest.mark.asyncio
async def test_scale_out_without_workload_labels_goes_to_the_llm():
    with patch("trend_analysis.TrendClassifier") as cls:
        cls.return_value.analyze_metric = AsyncMock(return_value=trend(True))
        bare = {"labels": {"alertname": "ScaleOutWithoutLoad"}}
        assert await RuleEngine().analyze(bare, {}, []) is None
        cls.return_value.analyze_metric.assert_not_called()


def test_per_pod_query_for_jvm_sums_pools_per_pod_not_across_pods():
    expr = metric_expr("heap_alloc_bytes", "x", runtime="jvm", selector='namespace="a", app="b"')
    assert _per_pod_max(expr) == 'max(sum by (pod) (jvm_memory_used_bytes{namespace="a", app="b", area="heap"}))'


def test_label_values_are_escaped_in_promql():
    assert _promql_label_value('a"b\\c') == 'a\\"b\\\\c'


def test_selector_leaves_default_queries_unchanged():
    assert metric_expr("goroutine_count", "svc", runtime="go") == 'go_goroutines{job="svc"}'


# ── Deterministic guard (agent.py applies it after every RCA path) ───────────

def test_rules_and_guard_agree_on_platform_alerts():
    assert {k: v[0].value for k, v in _AUTOSCALER_ALERTS.items()} == ALERT_ROOT_CAUSES
    assert set(ALERT_ROOT_CAUSES.values()) <= HUMAN_ONLY_ROOT_CAUSES


@pytest.mark.parametrize("name", sorted(ALERT_ROOT_CAUSES))
@pytest.mark.parametrize("action,cause", [("SCALE", "traffic_spike"), ("RESTART", "memory_leak"),
                                          ("ROLLBACK", "bad_deployment")])
def test_guard_overrides_any_llm_answer_on_a_platform_alert(name, action, cause):
    analysis = {"action": action, "root_cause": cause, "reasoning": "llm says so"}
    assert platform_alerts.enforce(analysis, name) is True
    assert analysis["action"] == "IGNORE"
    assert analysis["root_cause"] == ALERT_ROOT_CAUSES[name]
    assert "overridden" in analysis["reasoning"]


def test_guard_leaves_other_alerts_alone():
    analysis = {"action": "RESTART", "root_cause": "memory_leak", "reasoning": "r"}
    assert platform_alerts.enforce(analysis, "ScaleOutWithoutLoad") is False
    assert analysis == {"action": "RESTART", "root_cause": "memory_leak", "reasoning": "r"}


@pytest.mark.asyncio
async def test_pipeline_applies_the_guard_when_the_llm_misclassifies(monkeypatch):
    """End-to-end through agent._process_single_alert: the LLM answers SCALE for
    AutoscalerAtMax (as if the rule engine had raised); nothing may be executed."""
    import agent

    async def fake_analyze(a):
        return {"alertname": "AutoscalerAtMax", "action": "SCALE", "root_cause": "traffic_spike",
                "confidence": 0.95, "reasoning": "more load", "rca_method": "llm"}

    executed = []

    def fake_execute(action, analysis):
        executed.append(action)
        from remediation import RemediationResult
        return RemediationResult(action=action, executed=False, outcome="no_op", reason="test", container="t")

    notify = AsyncMock(return_value=None)
    monkeypatch.setattr(agent, "analyze_alert", fake_analyze)
    monkeypatch.setattr(agent, "execute_action", fake_execute)
    monkeypatch.setattr(agent.escalation, "notify_if_escalated", notify)
    monkeypatch.setattr(agent, "analyses", [])
    monkeypatch.setattr(agent, "persist_analysis", lambda a: None)
    monkeypatch.setattr(agent, "save_postmortem", lambda *a, **k: None)
    monkeypatch.setattr(agent, "DRY_RUN", True)  # no incident-store write
    await agent._process_single_alert(alert("AutoscalerAtMax"), source="test")

    assert executed == ["IGNORE"]
    analysis = notify.call_args.args[0]
    assert analysis["root_cause"] == "capacity_limit" and analysis["platform_override"]
