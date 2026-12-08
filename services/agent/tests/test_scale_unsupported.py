"""
SCALE is not executable by the remediation engine. It used to start a second
container in the original's network namespace on the same port: the replica could
not bind and died, yet the action was reported as a success and verification
credited it. It must now touch nothing and say so.
"""
import os
import sys
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DRY_RUN", "true")

import remediation  # noqa: E402
from incident_report import build_report  # noqa: E402
from remediation import execute_action  # noqa: E402


@pytest.fixture
def live_engine(monkeypatch):
    """DRY_RUN off with a fake Docker client, so any Docker call would be visible."""
    client = MagicMock()
    monkeypatch.setattr(remediation, "DRY_RUN", False)
    monkeypatch.setattr(remediation, "_client", client)
    monkeypatch.setattr(remediation, "_redis_client", None)
    remediation._last_action_ts.clear()
    yield client
    remediation._last_action_ts.clear()


def test_scale_makes_no_docker_calls_and_reports_failure(live_engine):
    result = execute_action("SCALE", {"action": "SCALE", "confidence": 0.95, "alertname": "A"})

    assert result.executed is False
    assert result.outcome == "failed"
    assert result.details == {"unsupported": True}
    assert "not supported" in result.reason
    assert live_engine.method_calls == []  # no container started, inspected or touched


def test_unsupported_scale_does_not_start_a_cooldown(live_engine):
    execute_action("SCALE", {"action": "SCALE", "confidence": 0.95, "alertname": "A"})
    assert remediation.TARGET_CONTAINER not in remediation._last_action_ts
    # A RESTART right after is therefore not blocked by a SCALE that never happened.
    live_engine.containers.get.return_value.status = "running"
    assert execute_action("RESTART", {"action": "RESTART", "confidence": 0.95}).outcome == "success"


def test_dry_run_scale_says_it_would_fail(monkeypatch):
    monkeypatch.setattr(remediation, "DRY_RUN", True)
    remediation._last_action_ts.clear()
    result = execute_action("SCALE", {"action": "SCALE", "confidence": 0.95})
    assert result.outcome == "dry_run"
    assert "not supported" in result.reason


def test_failed_scale_is_escalated_not_auto_resolved():
    report = build_report({
        "alert_id": "s-1", "alertname": "HighCPU", "analysis": "cpu", "root_cause": "cpu_saturation",
        "confidence": 0.9, "action": "SCALE", "reasoning": "load", "rca_method": "rule-based",
        "rule_name": "cpu_saturation", "analyzed_at": "2026-12-09T10:00:00+00:00",
        "remediation": {"action": "SCALE", "executed": False, "outcome": "failed"},
    })
    assert report.outcome != "auto_resolved"
    assert report.outcome.startswith("escalated")
