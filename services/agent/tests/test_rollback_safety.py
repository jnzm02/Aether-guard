"""
Auto-rollback is a real action (it ships different code), so:
- it goes through the policy matrix like a forward ROLLBACK, never without approval;
- "rolled back" is reported only when a rollback actually ran;
- a leak restart is verified by whether the leaked resource reset.
"""
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

import escalation
from incident_report import build_report
from policy import auto_rollback_decision
from verification import MetricsSnapshot, VerificationEngine, VerificationResult

BUSINESS = datetime(2026, 1, 7, 11, 0)
NIGHT = datetime(2026, 1, 7, 23, 0)


def snap(err=0.01, p99=0.2, heap=None, goroutines=None, start=1000.0):
    return MetricsSnapshot(timestamp=datetime.now(), error_rate_5m=err, latency_p99_5m=p99,
                           latency_p50_5m=0.05, request_rate_5m=50.0, memory_usage_bytes=None,
                           cpu_usage_percent=None, heap_bytes=heap, goroutines=goroutines,
                           process_start=start)


AFTER_RESTART = 2000.0  # process_start after a restart


# ── Policy gate ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("cause", ["memory_leak", "goroutine_leak", "cpu_saturation",
                                   "traffic_spike", "dependency_failure", "disk_pressure",
                                   "capacity_limit", "autoscaler_misconfigured", "unknown"])
@pytest.mark.parametrize("severity", ["warning", "critical"])
def test_auto_rollback_denied_where_policy_never_allows_rollback(cause, severity):
    assert not auto_rollback_decision(severity, cause, BUSINESS).allowed


def test_no_policy_entry_allows_rollback_without_approval():
    """Pins the design: an approval-free ROLLBACK entry would make the agent
    roll back on its own. Adding one must be a deliberate change to this test."""
    from policy import PolicyEngine, RiskLevel
    for (severity, cause, action), (allowed, risk) in PolicyEngine._POLICY_MATRIX.items():
        if action.value == "ROLLBACK" and allowed:
            assert risk in (RiskLevel.HIGH, RiskLevel.CRITICAL), (severity, cause)


@pytest.mark.parametrize("severity", ["warning", "critical"])
def test_auto_rollback_for_bad_deployment_still_needs_a_human(severity):
    # Policy allows ROLLBACK for bad_deployment only with approval; automatic
    # rollback has no approval step, so it is denied and escalated.
    decision = auto_rollback_decision(severity, "bad_deployment", BUSINESS)
    assert not decision.allowed and decision.requires_approval
    assert "approval" in decision.reason
    assert not auto_rollback_decision(severity, "bad_deployment", NIGHT).allowed


def test_auto_rollback_fails_closed_on_policy_error():
    with patch("policy.check_policy", side_effect=RuntimeError("boom")):
        decision = auto_rollback_decision("warning", "bad_deployment", BUSINESS)
    assert not decision.allowed and "boom" in decision.reason


# ── Honest reporting ─────────────────────────────────────────────────────────

def _analysis(auto_rollback):
    return {"alertname": "HighErrorRate", "action": "RESTART", "root_cause": "memory_leak",
            "confidence": 0.9, "rca_method": "rule-based",
            "remediation": {"executed": True, "outcome": "success"},
            "verification": {"success": False, "improved": False, "should_rollback": True},
            "auto_rollback": auto_rollback}


@pytest.mark.parametrize("auto_rollback", [
    {"action": "ROLLBACK", "executed": False, "outcome": "blocked", "reason": "policy"},
    {"action": "ROLLBACK", "executed": False, "outcome": "skipped", "reason": "Cooldown active"},
    {"action": "ROLLBACK", "executed": False, "outcome": "failed", "reason": "no docker"},
    {"action": "ROLLBACK", "executed": False, "outcome": "dry_run", "reason": "DRY_RUN"},
])
def test_a_rollback_that_did_not_run_is_never_reported_as_rolled_back(auto_rollback):
    analysis = _analysis(auto_rollback)
    assert escalation.escalation_reason(analysis, confidence_threshold=0.6) == "rollback_not_executed"
    report = build_report({**analysis, "alert_id": "x", "analyzed_at": "2026-01-07T11:00:00+00:00"})
    assert report.auto_rollback_triggered is False
    assert report.outcome != "rolled_back"


def test_restart_fallback_is_not_reported_as_a_rollback():
    # _rollback without a previous image restarts the container: executed, but failed.
    analysis = _analysis({"action": "ROLLBACK", "executed": True, "outcome": "failed",
                          "details": {"fallback": "restart"}})
    assert escalation.escalation_reason(analysis, confidence_threshold=0.6) == "rollback_not_executed"
    report = build_report({**analysis, "alert_id": "x", "analyzed_at": "2026-01-07T11:00:00+00:00"})
    assert report.auto_rollback_triggered is False


def test_an_executed_rollback_is_reported():
    analysis = _analysis({"action": "ROLLBACK", "executed": True, "outcome": "success"})
    assert escalation.escalation_reason(analysis, confidence_threshold=0.6) == "rolled_back"
    report = build_report({**analysis, "alert_id": "x", "analyzed_at": "2026-01-07T11:00:00+00:00"})
    assert report.auto_rollback_triggered is True and report.outcome == "rolled_back"


def test_rollback_not_executed_is_a_known_escalation_reason():
    assert escalation.REASONS.index("rollback_not_executed") < escalation.REASONS.index("rolled_back")


# ── Pipeline: verification says roll back, policy decides ────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("root_cause,expected_actions", [
    ("memory_leak", ["RESTART"]),        # policy denies the rollback → never executed
    ("bad_deployment", ["ROLLBACK"]),    # needs approval → never executed automatically
])
async def test_pipeline_never_auto_rolls_back_without_policy(monkeypatch, root_cause, expected_actions):
    import agent
    from remediation import RemediationResult

    action = "RESTART" if root_cause == "memory_leak" else "ROLLBACK"

    async def fake_analyze(a):
        return {"alertname": "HighErrorRate", "action": action, "root_cause": root_cause,
                "confidence": 0.95, "reasoning": "r", "rca_method": "rule-based"}

    executed = []

    def fake_execute(act, analysis):
        executed.append(act)
        return RemediationResult(action=act, executed=True, outcome="success", reason="ok", container="t")

    class FakeVerifier:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def capture_snapshot(self):
            return snap()

        async def verify(self, **kwargs):
            assert kwargs["root_cause"] == root_cause
            return VerificationResult(success=False, improved=False, metrics_before=snap(),
                                      metrics_after=snap(err=0.5), reason="worse", should_rollback=True)

    notify = AsyncMock(return_value=None)
    monkeypatch.setattr(agent, "analyze_alert", fake_analyze)
    monkeypatch.setattr(agent, "execute_action", fake_execute)
    monkeypatch.setattr(agent, "VerificationEngine", FakeVerifier)
    monkeypatch.setattr(agent, "check_policy", lambda **k: __import__("policy").check_policy(
        timestamp=BUSINESS, **k))
    monkeypatch.setattr(agent.escalation, "notify_if_escalated", notify)
    monkeypatch.setattr(agent.asyncio, "sleep", AsyncMock())  # demo approval wait
    monkeypatch.setattr(agent, "analyses", [])
    monkeypatch.setattr(agent, "persist_analysis", lambda a: None)
    monkeypatch.setattr(agent, "save_postmortem", lambda *a, **k: None)
    monkeypatch.setattr(agent, "DRY_RUN", True)

    await agent._process_single_alert(
        {"id": "a1", "labels": {"alertname": "HighErrorRate", "severity": "warning"}}, source="test")

    assert executed == expected_actions  # the automatic ROLLBACK never ran
    analysis = notify.call_args.args[0]
    assert analysis["auto_rollback"]["executed"] is False
    assert analysis["auto_rollback"]["outcome"] == "blocked"
    assert escalation.escalation_reason(analysis, confidence_threshold=0.6) == "rollback_not_executed"


# ── Leak verification ────────────────────────────────────────────────────────

async def _verify(before, after, root_cause):
    engine = VerificationEngine()
    with patch.object(VerificationEngine, "capture_snapshot", AsyncMock(return_value=after)), \
            patch("verification.asyncio.sleep", AsyncMock()):
        return await engine.verify(before, alert_type="MemorySaturationWarning", wait_seconds=0,
                                   root_cause=root_cause)


@pytest.mark.asyncio
async def test_goroutine_leak_cleared_by_restart():
    r = await _verify(snap(goroutines=5000), snap(goroutines=40, start=AFTER_RESTART), "goroutine_leak")
    assert r.success and not r.should_rollback and "5000 → 40" in r.reason


@pytest.mark.asyncio
async def test_memory_leak_cleared_by_restart():
    r = await _verify(snap(heap=900e6), snap(heap=60e6, start=AFTER_RESTART), "memory_leak")
    assert r.success and "900 MB → 60 MB" in r.reason


@pytest.mark.asyncio
async def test_leak_not_cleared_fails_without_rollback():
    r = await _verify(snap(heap=900e6), snap(heap=850e6, start=AFTER_RESTART), "memory_leak")
    assert not r.success and not r.should_rollback and "did not clear" in r.reason


@pytest.mark.asyncio
async def test_leak_restart_that_raises_errors_recommends_rollback():
    r = await _verify(snap(err=0.01, heap=900e6), snap(err=0.2, heap=60e6, start=AFTER_RESTART), "memory_leak")
    assert not r.success and r.should_rollback


@pytest.mark.asyncio
async def test_leak_without_runtime_data_is_inconclusive():
    r = await _verify(snap(), snap(), "memory_leak")
    assert not r.success and not r.should_rollback and "Cannot verify" in r.reason


@pytest.mark.asyncio
async def test_leak_is_judged_only_by_its_own_signal():
    # Goroutines dropping says nothing about a heap leak.
    r = await _verify(snap(goroutines=3000), snap(goroutines=30, start=AFTER_RESTART), "memory_leak")
    assert not r.success and not r.should_rollback and "Cannot verify" in r.reason


@pytest.mark.asyncio
async def test_drop_without_a_restart_is_not_success():
    # JVM heap sawtooth: GC drops heap with no restart at all.
    r = await _verify(snap(heap=900e6), snap(heap=300e6), "memory_leak")  # same start time
    assert not r.success and "No restart observed" in r.reason


@pytest.mark.asyncio
async def test_drop_without_restart_evidence_is_inconclusive():
    r = await _verify(snap(heap=900e6, start=None), snap(heap=60e6, start=None), "memory_leak")
    assert not r.success and not r.should_rollback and "Cannot confirm a restart" in r.reason


@pytest.mark.asyncio
async def test_leak_flat_error_rate_is_not_judged_by_error_rate():
    # Old generic check: flat errors/latency → "No significant metric changes" → failure.
    r = await _verify(snap(err=0.0, heap=900e6), snap(err=0.0, heap=60e6, start=AFTER_RESTART), "memory_leak")
    assert r.success


def test_snapshot_repr_handles_missing_data():
    s = MetricsSnapshot(timestamp=datetime.now(), error_rate_5m=None, latency_p99_5m=None,
                        latency_p50_5m=None, request_rate_5m=None, memory_usage_bytes=None,
                        cpu_usage_percent=None)
    assert "n/a" in repr(s)
