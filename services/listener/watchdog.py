"""
Dead man's switch for the monitoring pipeline.

Prometheus fires an always-on `Watchdog` alert; Alertmanager delivers it to the
listener's /watchdog every 5 minutes. If heartbeats stop, Prometheus or
Alertmanager is down (in Dec 2026 prod Prometheus OOM-looped for days and
nothing noticed, because the alerting path was the broken part). This module
holds the state; listener.py wires it to the endpoint, a 1-minute check job and
Telegram.

The switch is armed from listener start-up: if no heartbeat ever arrives within
the timeout (e.g. Prometheus already dead when the listener restarted), that is
reported too. It notifies once per outage, and once more when heartbeats resume.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field


def _fmt_minutes(seconds: float) -> str:
    minutes = int(seconds // 60)
    return f"{minutes} min" if minutes < 120 else f"{minutes // 60} h {minutes % 60} min"


@dataclass
class Watchdog:
    timeout_s: float
    clock: callable = time.monotonic
    started_at: float = field(default=0.0)
    last_beat: float | None = None
    silent_since: float | None = None  # set while an outage has been reported
    beats: int = 0

    def __post_init__(self) -> None:
        self.started_at = self.clock()

    @property
    def enabled(self) -> bool:
        return self.timeout_s > 0

    def _reference(self) -> float:
        return self.last_beat if self.last_beat is not None else self.started_at

    def beat(self) -> str | None:
        """Record a heartbeat. Returns a recovery message if an outage was reported."""
        now = self.clock()
        self.beats += 1
        self.last_beat = now
        if self.silent_since is None:
            return None
        down_for = now - self.silent_since
        self.silent_since = None
        return (
            "✅ RESOLVED · Monitoring pipeline is back\n"
            "Aether-Guard watchdog\n\n"
            f"📝 Details: Heartbeats from Prometheus → Alertmanager resumed after about "
            f"{_fmt_minutes(down_for)} of silence. Alerts raised during the outage were not delivered."
        )

    def check(self) -> str | None:
        """Return an outage message once, when heartbeats have been missing too long."""
        if not self.enabled or self.silent_since is not None:
            return None
        now = self.clock()
        silent_for = now - self._reference()
        if silent_for < self.timeout_s:
            return None
        self.silent_since = self._reference()
        what = ("No heartbeat has arrived since the listener started"
                if self.last_beat is None else "Heartbeats stopped")
        return (
            "🔴 CRITICAL · Monitoring pipeline silent\n"
            "Aether-Guard watchdog\n\n"
            "⚠️ Why: Prometheus or Alertmanager is down, so NO alerts are being "
            "evaluated or delivered.\n"
            f"📝 Details: {what} ({_fmt_minutes(silent_for)} of silence; expected every 5 min).\n"
            "👉 Next: On the server: docker ps (restart counts of prometheus and alertmanager), "
            "docker logs --tail 50 prometheus, and sudo dmesg -T | grep -i oom."
        )

    def delivery_failed(self) -> None:
        """The outage message was not delivered: try again on the next check."""
        self.silent_since = None
