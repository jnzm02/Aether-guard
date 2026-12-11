"""Dead man's switch: silence → one outage message; heartbeat → one recovery."""
from unittest.mock import AsyncMock

import pytest

import listener
from watchdog import Watchdog


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make(timeout=900):
    clock = Clock()
    return Watchdog(timeout, clock=clock), clock


def test_disabled_never_reports():
    wd, clock = make(timeout=0)
    clock.t += 10**6
    assert wd.check() is None


def test_silence_since_startup_is_reported_once():
    wd, clock = make()
    clock.t += 899
    assert wd.check() is None
    clock.t += 2
    msg = wd.check()
    assert msg and msg.startswith("🔴 CRITICAL · Monitoring pipeline silent")
    assert "since the listener started" in msg
    clock.t += 600
    assert wd.check() is None  # one message per outage, not one per minute


def test_heartbeats_keep_it_quiet_then_outage_then_recovery():
    wd, clock = make()
    for _ in range(10):
        clock.t += 300
        assert wd.beat() is None
        assert wd.check() is None
    clock.t += 901
    msg = wd.check()
    assert "Heartbeats stopped" in msg and "15 min" in msg
    clock.t += 3600
    recovery = wd.beat()
    assert recovery.startswith("✅ RESOLVED") and "75 min" in recovery
    assert wd.beat() is None
    clock.t += 300
    assert wd.check() is None


def test_failed_delivery_is_retried():
    wd, clock = make()
    clock.t += 1000
    assert wd.check()
    wd.delivery_failed()
    assert wd.check()  # next minute tries again


@pytest.fixture
def client_wd(monkeypatch):
    from fastapi.testclient import TestClient
    wd, clock = make()
    monkeypatch.setattr(listener, "watchdog", wd)
    monkeypatch.setattr(listener, "TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setattr(listener, "TELEGRAM_CHAT_ID", "c")
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(listener, "send_telegram_message", send)
    listener.alert_queue.clear()
    return TestClient(listener.app), wd, clock, send


def test_endpoint_records_beat_and_never_enqueues(client_wd):
    client, wd, _, send = client_wd
    payload = {"status": "firing", "alerts": [{"status": "firing", "labels": {"alertname": "Watchdog"}}]}
    r = client.post("/watchdog", json=payload)
    assert r.status_code == 200 and r.json()["beats"] == 1
    assert listener.alert_queue == []
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_check_job_sends_outage_then_endpoint_sends_recovery(client_wd):
    client, wd, clock, send = client_wd
    clock.t += 1000
    await listener.watchdog_check_job()
    assert send.await_count == 1 and "silent" in send.call_args.args[0]
    await listener.watchdog_check_job()
    assert send.await_count == 1
    client.post("/watchdog", json={})
    assert send.await_count == 2 and "RESOLVED" in send.call_args.args[0]


@pytest.mark.asyncio
async def test_check_job_retries_when_telegram_send_fails(client_wd):
    _, wd, clock, send = client_wd
    send.return_value = False
    clock.t += 1000
    await listener.watchdog_check_job()
    await listener.watchdog_check_job()
    assert send.await_count == 2
