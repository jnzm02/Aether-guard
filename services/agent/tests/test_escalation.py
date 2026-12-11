"""
Escalation must actually reach a human, never break the pipeline, and never
change what the agent does.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import agent
import escalation
import metrics


def count_fallback():
    return metrics.investigation_fallback_total.labels(
        from_path="escalation_notify", to_path="not_sent", reason="io_error")._value.get()


def count_escalation(reason, result):
    return metrics.escalations_total.labels(reason=reason, result=result)._value.get()


def base(**overrides) -> dict:
    a = {"alertname": "HighErrorRate", "action": "RESTART", "root_cause": "bad_deployment",
         "confidence": 0.9, "reasoning": "r", "rca_method": "rule-based",
         "remediation": {"executed": True, "outcome": "success", "reason": "ok"},
         "verification": {"success": True, "improved": True}}
    a.update(overrides)
    return a


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    escalation._last_sent.clear()
    monkeypatch.delenv("ESCALATION_NOTIFY_ENABLED", raising=False)
    monkeypatch.delenv("ESCALATION_NOTIFY_COOLDOWN_S", raising=False)
    yield
    escalation._last_sent.clear()


class FakeClient:
    """Stands in for httpx.AsyncClient; records posts, returns `status`."""

    def __init__(self, status=200, exc=None):
        self.status, self.exc, self.posts = status, exc, []

    def __call__(self, *a, **k):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json):
        self.posts.append((url, json))
        if self.exc:
            raise self.exc
        return httpx.Response(self.status, request=httpx.Request("POST", url))


# ─────────────────────────────────────────────────────────────────────────────
# When to escalate
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("analysis,expected", [
    (base(), None),  # acted and succeeded
    (base(action="IGNORE", confidence=0.9,
          remediation={"executed": False, "outcome": "no_op"}), None),  # confident IGNORE
    (base(auto_rollback={"outcome": "success", "executed": True}), "rolled_back"),
    (base(verification={"success": False, "improved": False}), "verification_failed"),
    (base(verification_error="timeout"), "verification_failed"),
    (base(approval_status="auto-approved-demo", verification=None), "unapproved_high_risk_action"),
    (base(verification=None), "unverified_action"),  # acted, metrics capture failed → never verified
    (base(action="RESTART", confidence=0.5,
          remediation={"executed": False, "outcome": "skipped", "reason": "Confidence 0.50 < 0.75"}),
     "low_confidence"),  # wanted to act, confidence gate refused
    (base(action="RESTART", confidence=0.95,
          remediation={"executed": False, "outcome": "skipped", "reason": "Cooldown active"}),
     None),  # cooldown skip stays quiet
    (base(remediation={"executed": False, "outcome": "failed", "reason": "unsupported"}),
     "remediation_failed"),
    (base(action="IGNORE", policy_blocked=True,
          remediation={"executed": False, "outcome": "no_op"}), "policy_blocked"),
    (base(action="IGNORE", confidence=0.0, rca_method="fallback-error",
          remediation={"executed": False, "outcome": "no_op"}), "analysis_failed"),
    (base(remediation={"executed": False, "outcome": "dry_run"}), "dry_run_recommendation"),
    (base(action="IGNORE", confidence=0.9,
          remediation={"executed": False, "outcome": "dry_run"}), None),  # DRY_RUN reports IGNORE as dry_run
    (base(action="IGNORE", confidence=0.3,
          remediation={"executed": False, "outcome": "dry_run"}), "low_confidence"),
    (base(action="IGNORE", confidence=0.3,
          remediation={"executed": False, "outcome": "no_op"}), "low_confidence"),
    (base(action="IGNORE", rca_method="self-alert-skipped",
          remediation={"executed": False, "outcome": "no_op"}), None),
    (base(remediation={"executed": False, "outcome": "skipped", "reason": "cooldown"}), None),
    # Platform root causes: a human must act even when the diagnosis is certain
    (base(action="IGNORE", root_cause="capacity_limit", confidence=0.95,
          remediation={"executed": False, "outcome": "no_op"}), "requires_human"),
    (base(action="IGNORE", root_cause="autoscaler_misconfigured", confidence=0.95,
          remediation={"executed": False, "outcome": "dry_run"}), "requires_human"),
    (base(action="IGNORE", root_cause="capacity_limit", policy_blocked=True,
          remediation={"executed": False, "outcome": "no_op"}), "policy_blocked"),  # LLM wanted to act
])
def test_escalation_reason(analysis, expected):
    assert escalation.escalation_reason(analysis, confidence_threshold=0.6) == expected


def test_every_reason_is_in_the_fixed_label_set():
    for r in ("rolled_back", "verification_failed", "unapproved_high_risk_action",
              "remediation_failed", "policy_blocked", "analysis_failed",
              "dry_run_recommendation", "low_confidence", "requires_human"):
        assert r in escalation.REASONS


# ─────────────────────────────────────────────────────────────────────────────
# Sending
# ─────────────────────────────────────────────────────────────────────────────

async def _notify(analysis, **kw):
    return await escalation.notify_if_escalated(
        analysis, dry_run=kw.get("dry_run", False), confidence_threshold=0.6,
        listener_url="http://listener:8081/")


@pytest.mark.asyncio
async def test_sends_to_listener_and_records_it(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(escalation.httpx, "AsyncClient", fake)
    before = count_escalation("remediation_failed", "sent")

    record = await _notify(base(remediation={"executed": False, "outcome": "failed",
                                             "reason": "SCALE is not supported"}))

    assert record == {"reason": "remediation_failed", "notified": True}
    assert count_escalation("remediation_failed", "sent") - before == 1
    (url, payload), = fake.posts
    assert url == "http://listener:8081/notify/humans"
    labels = payload["alerts"][0]["labels"]
    assert labels["escalation"] == "remediation_failed"
    assert labels["alertname"] == "HighErrorRate"
    assert "SCALE is not supported" in payload["alerts"][0]["annotations"]["agent_action"]
    assert payload["title"] == "Aether-Guard escalation"


@pytest.mark.asyncio
async def test_dry_run_is_marked_in_the_title(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(escalation.httpx, "AsyncClient", fake)
    await _notify(base(remediation={"executed": False, "outcome": "dry_run"}), dry_run=True)
    assert fake.posts[0][1]["title"].endswith("[DRY_RUN]")


@pytest.mark.asyncio
async def test_same_alert_and_reason_is_deduplicated(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(escalation.httpx, "AsyncClient", fake)
    a = base(policy_blocked=True, action="IGNORE", remediation={"outcome": "no_op"})
    first, second = await _notify(a), await _notify(a)
    assert first["notified"] is True
    assert second == {"reason": "policy_blocked", "notified": False, "deduplicated": True}
    assert len(fake.posts) == 1
    # A different reason for the same alert is still sent.
    await _notify(base(auto_rollback={"outcome": "success", "executed": True}))
    assert len(fake.posts) == 2


@pytest.mark.parametrize("fake", [
    FakeClient(status=503),
    FakeClient(exc=httpx.ConnectError("listener down")),
])
@pytest.mark.asyncio
async def test_failed_send_is_a_counted_fallback_and_retried_later(monkeypatch, fake):
    monkeypatch.setattr(escalation.httpx, "AsyncClient", fake)
    a = base(auto_rollback={"outcome": "success", "executed": True})
    before = count_fallback()

    record = await _notify(a)  # must not raise

    assert record == {"reason": "rolled_back", "notified": False}
    assert count_fallback() - before == 1
    # Failure is not remembered: the next occurrence tries again.
    await _notify(a)
    assert len(fake.posts) == 2


@pytest.mark.asyncio
async def test_disabled_sends_nothing(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(escalation.httpx, "AsyncClient", fake)
    monkeypatch.setenv("ESCALATION_NOTIFY_ENABLED", "false")
    record = await _notify(base(auto_rollback={"outcome": "success", "executed": True}))
    assert record["skipped"] == "disabled"
    assert fake.posts == []


@pytest.mark.asyncio
async def test_nothing_to_escalate_sends_nothing(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(escalation.httpx, "AsyncClient", fake)
    assert await _notify(base()) is None
    assert fake.posts == []


# ─────────────────────────────────────────────────────────────────────────────
# Wired into the real pipeline, reporting only
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_pipeline_escalates_low_confidence_without_changing_the_decision(monkeypatch, tmp_path):
    fake = FakeClient()
    monkeypatch.setattr(escalation.httpx, "AsyncClient", fake)
    monkeypatch.setattr(agent, "POSTMORTEM_DIR", tmp_path, raising=False)
    analysis = {"alert_id": "e-1", "alertname": "WeirdAlert", "analysis": "unclear",
                "root_cause": "unknown", "confidence": 0.2, "action": "IGNORE",
                "reasoning": "not sure", "rca_method": "llm-assisted"}
    with patch("agent.analyze_alert", AsyncMock(return_value=dict(analysis))), \
         patch("agent.persist_analysis", MagicMock()), \
         patch("agent.save_postmortem", MagicMock(return_value=None)):
        agent.analyses.clear()
        await agent._process_single_alert(
            {"id": "e-1", "labels": {"alertname": "WeirdAlert", "severity": "warning"}})

    processed = agent.analyses[-1]
    assert processed["action"] == "IGNORE"            # decision unchanged
    assert processed["escalation"]["reason"] == "low_confidence"
    assert processed["escalation"]["notified"] is True
    sent = fake.posts[0][1]["alerts"][0]["labels"]
    assert sent["severity"] == "warning"
    assert "severity" not in processed               # helper key not leaked into the analysis


@pytest.mark.asyncio
async def test_malformed_env_never_raises(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(escalation.httpx, "AsyncClient", fake)
    monkeypatch.setenv("ESCALATION_NOTIFY_COOLDOWN_S", "1h")
    monkeypatch.setenv("ESCALATION_NOTIFY_TIMEOUT_S", "soon")
    a = base(auto_rollback={"outcome": "success", "executed": True})
    assert (await _notify(a))["notified"] is True
    assert (await _notify(a)).get("deduplicated") is True  # default cooldown applied


@pytest.mark.asyncio
async def test_unexpected_error_is_contained(monkeypatch):
    monkeypatch.setattr(escalation, "build_payload", MagicMock(side_effect=RuntimeError("boom")))
    record = await _notify(base(auto_rollback={"outcome": "success", "executed": True}))
    assert record == {"reason": "rolled_back", "notified": False}


@pytest.mark.asyncio
async def test_slow_listener_hits_the_total_deadline(monkeypatch):
    import asyncio

    class Slow(FakeClient):
        async def post(self, url, json):
            await asyncio.sleep(5)

    monkeypatch.setattr(escalation.httpx, "AsyncClient", Slow())
    monkeypatch.setenv("ESCALATION_NOTIFY_TIMEOUT_S", "0.05")
    before = metrics.investigation_fallback_total.labels(
        from_path="escalation_notify", to_path="not_sent", reason="timeout")._value.get()
    record = await _notify(base(auto_rollback={"outcome": "success", "executed": True}))
    assert record["notified"] is False
    assert metrics.investigation_fallback_total.labels(
        from_path="escalation_notify", to_path="not_sent", reason="timeout")._value.get() - before == 1


def test_secrets_in_reasoning_are_redacted():
    payload = escalation.build_payload(base(
        reasoning="log shows postgres://app:hunter2@db:5432/x and Bearer abc.def.ghi",
        remediation={"executed": False, "outcome": "failed",
                     "reason": "token=sk-ABCDEFGHIJKLMNOPQRSTUVWX failed"}),
        "remediation_failed", dry_run=False)
    text = str(payload)
    assert "hunter2" not in text
    assert "sk-ABCDEFGHIJKLMNOPQRSTUVWX" not in text


def test_policy_block_reason_is_included():
    payload = escalation.build_payload(base(
        action="IGNORE", policy_blocked=True, reasoning="x" * 1000,
        policy_decision={"reason": "ROLLBACK forbidden for memory_leak"}),
        "policy_blocked", dry_run=True)
    assert "ROLLBACK forbidden for memory_leak" in payload["alerts"][0]["annotations"]["agent_action"]


# ─────────────────────────────────────────────────────────────────────────────
# Message content: written for a person
# ─────────────────────────────────────────────────────────────────────────────

def test_every_reason_has_human_text():
    for reason in escalation.REASONS:
        headline, next_step = escalation.REASON_TEXT[reason]
        assert headline and next_step


def _ann(analysis, reason="dry_run_recommendation", dry_run=True):
    return escalation.build_payload(analysis, reason, dry_run=dry_run)["alerts"][0]["annotations"]


def test_failed_analysis_has_no_fake_diagnosis_or_action():
    ann = _ann(base(action="IGNORE", root_cause="unknown", rca_method="fallback-error", confidence=0.0,
                    remediation={"executed": False, "outcome": "dry_run", "container": "target-service",
                                 "reason": "DRY_RUN=true — IGNORE would have been executed"}),
               "analysis_failed")
    assert ann["diagnosis"] == "not available (analysis failed)"
    assert ann["agent_action"] == "None"  # not "IGNORE would have been executed"
    assert ann["summary"] == "The agent could not diagnose this alert"
    assert "LLM access" in ann["next_step"]


def test_dry_run_recommendation_says_what_would_happen():
    ann = _ann(base(action="RESTART", root_cause="memory_leak", confidence=0.88,
                    remediation={"executed": False, "outcome": "dry_run", "container": "target-service"}))
    assert ann["agent_action"] == "Would RESTART target-service (DRY_RUN: nothing executed)"
    assert ann["diagnosis"] == "memory leak · 88% confidence · via rules"


def test_policy_block_and_rollback_are_spelled_out():
    ann = _ann(base(action="IGNORE", policy_blocked=True,
                    policy_decision={"reason": "Action SCALE is forbidden for memory_leak"},
                    auto_rollback={"executed": False, "outcome": "blocked", "reason": "needs approval"}),
               "policy_blocked")
    assert ann["agent_action"].startswith("None (blocked by policy: Action SCALE is forbidden")
    assert "Rollback: blocked (needs approval)" in ann["agent_action"]


def test_rag_method_is_readable():
    ann = _ann(base(rca_method="rag-investigation", root_cause="bad_deployment", confidence=0.7))
    assert ann["diagnosis"].endswith("via LLM + past incidents")
