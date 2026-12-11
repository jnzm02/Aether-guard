"""
MEMORY_LEAK must engage at the same threshold the MemorySaturationWarning alert
fires at (100 MiB). In prod a ~110 MB leak that had stopped growing re-fired for
days; the old 1 GB gate sent every delivery to the LLM.
"""
import pathlib
import re
from unittest.mock import patch

import pytest

import rules
from rules import RuleEngine
from trend_analysis import TrendAnalysis

ALERT = {"labels": {"alertname": "MemorySaturationWarning", "severity": "warning"}}
PROD_LEAK = {"memleak_bytes_allocated": 110 * 1024 * 1024}  # the prod plateau


def trend(*, rising, slope, points=20, confidence=0.9):
    async def fake(*args, **kwargs):
        return TrendAnalysis(is_rising=rising, slope=slope, confidence=confidence, data_points=points,
                             window_duration_sec=600, start_value=1.1e8, end_value=1.1e8 + slope * 600)
    return patch("trend_analysis.TrendClassifier.analyze_metric", new=fake)


@pytest.fixture
def engine():
    return RuleEngine()


def test_gate_matches_the_alert_threshold():
    template = pathlib.Path(__file__).resolve().parents[3] / "infra/prometheus/rules/slo_alerts.yml.template"
    expr = re.search(r"alert: MemorySaturationWarning\s+expr: (.+)", template.read_text()).group(1)
    alert_threshold = float(re.search(r">\s*([0-9.e]+)", expr).group(1))
    assert rules.MEMORY_LEAK_MIN_BYTES == alert_threshold


@pytest.mark.asyncio
async def test_prod_plateau_is_resolved_by_rules_without_restart(engine):
    with trend(rising=False, slope=1_000):  # ~0.06 MB/min: flat
        match = await engine.analyze(ALERT, dict(PROD_LEAK), [])
    assert match.rule_name == "MEMORY_LEAK_PLATEAU"
    assert match.root_cause.value == "memory_leak"
    assert match.recommended_action == "IGNORE"
    assert match.confidence >= 0.85  # agent.py short-circuits rule matches at 0.85: no LLM call
    assert "115 MB" in match.reasoning and "not growing" in match.reasoning


@pytest.mark.asyncio
async def test_growing_leak_above_alert_threshold_restarts(engine):
    with trend(rising=True, slope=1_000_000):  # 60 MB/min
        match = await engine.analyze(ALERT, {"memleak_bytes_allocated": 300e6}, [])
    assert match.rule_name == "MEMORY_LEAK" and match.recommended_action == "RESTART"
    assert match.confidence == 0.88


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [
    {"rising": False, "slope": 0.0, "points": 0},          # no data from Prometheus
    {"rising": False, "slope": 0.0, "points": 2},          # too few samples
    {"rising": False, "slope": 1_000_000, "confidence": 0.4},  # climbing but noisy
    {"rising": False, "slope": 83_333, "confidence": 0.95},   # slow leak: 5 MB/min
    {"rising": False, "slope": -50_000, "confidence": 0.95},  # falling 3 MB/min: not flat either
], ids=["no-data", "too-few-points", "noisy-climb", "slow-leak", "falling"])
async def test_inconclusive_trend_is_not_called_a_plateau(engine, kwargs):
    with trend(**kwargs):
        assert await engine.analyze(ALERT, dict(PROD_LEAK), []) is None


@pytest.mark.asyncio
async def test_below_the_alert_threshold_does_not_engage(engine):
    with trend(rising=True, slope=1_000_000):
        assert await engine.analyze(ALERT, {"memleak_bytes_allocated": 90 * 1024 * 1024}, []) is None


@pytest.mark.asyncio
async def test_plateau_never_masks_another_rule(engine):
    """A flat leak plus a dependency failure in the logs: the dependency rule wins."""
    logs = ["ERROR connection refused: postgres:5432"] * 3 + ["ERROR dial tcp: i/o timeout"] * 3
    with trend(rising=False, slope=1_000):
        match = await engine.analyze(ALERT, dict(PROD_LEAK), logs)
    assert match is not None and match.rule_name != "MEMORY_LEAK_PLATEAU"


@pytest.mark.asyncio
async def test_cpu_saturation_alert_is_not_a_memory_leak(engine):
    """A stale retained leak must not turn a CPU alert into a MEMORY_LEAK RESTART."""
    alert = {"labels": {"alertname": "CPUSaturation", "severity": "warning"}}
    with trend(rising=True, slope=1_000_000):
        match = await engine.analyze(alert, dict(PROD_LEAK), [])
    assert match is None or not match.rule_name.startswith("MEMORY_LEAK")


@pytest.mark.asyncio
async def test_prometheus_down_static_fallback_still_goes_to_the_llm(engine):
    async def down(*args, **kwargs):
        raise ConnectionError("prometheus unavailable")
    logs = ["ERROR malloc failed: out of memory"]
    with patch("trend_analysis.TrendClassifier.analyze_metric", new=down):
        match = await engine.analyze(ALERT, dict(PROD_LEAK), logs)
    assert match.rule_name == "MEMORY_LEAK" and match.confidence == 0.75
    assert match.confidence < 0.85  # below agent.py's short-circuit: the LLM decides
