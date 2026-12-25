"""Remember the current measurement and connection of one phase.

`RuntimeState` is shared between threads: the main loop writes to it, the
web pages and the Telegram commands read it.
"""

from __future__ import annotations

import threading
import time

from app_config import VERSION


class RuntimeState:
    """Thread-safe current service and Shelly connectivity state."""

    def __init__(self) -> None:
        """Initialize in-memory connectivity and measurement state."""
        self.lock = threading.Lock()
        self.started_at = time.time()
        self.last_success: float | None = None
        self.last_error: str | None = None
        self.voltage: float | None = None
        self.frequency: float | None = None
        self.rpc_ms: float | None = None
        self.connectivity = "starting"
        self.consecutive_failures = 0
        self.consecutive_successes = 0
        self.offline_since: float | None = None
        # When the meter came back after the last outage. Unknown (None)
        # until an outage ends or the time is restored from the database.
        self.online_since: float | None = None
        self.outage_count = 0
        self.last_transition = self.started_at
        self.last_outage_duration: float | None = None

    def restore(self, ts: float, voltage: float, frequency: float) -> None:
        """Restore the last persisted sample without pretending it is fresh."""

        with self.lock:
            self.last_success = ts
            self.voltage = voltage
            self.frequency = frequency

    def restore_outage(self, started_at: float, total: int) -> None:
        """Restore an open outage across a process restart."""

        with self.lock:
            self.connectivity = "offline"
            self.offline_since = started_at
            self.online_since = None
            self.outage_count = total
            self.last_transition = started_at

    def restore_outage_count(self, total: int) -> None:
        """Restore the persisted outage counter."""

        with self.lock:
            self.outage_count = total

    def restore_online_since(self, moment: float | None) -> None:
        """Restore when the meter came back after the last outage."""

        with self.lock:
            self.online_since = moment

    def restore_last_outage_duration(self, duration: float | None) -> None:
        """Restore the latest completed outage duration from SQLite."""

        with self.lock:
            self.last_outage_duration = duration

    def success(
        self,
        voltage: float,
        frequency: float,
        rpc_ms: float,
        recovery_after: int = 1,
        *,
        now: float | None = None,
    ) -> bool:
        """Record a valid read and return whether connectivity changed.

        ``now`` is the time of the read; the current time when omitted.
        """

        now = time.time() if now is None else now
        with self.lock:
            previous = self.connectivity
            self.last_success = now
            self.last_error = None
            self.voltage = voltage
            self.frequency = frequency
            self.rpc_ms = rpc_ms
            self.consecutive_failures = 0
            self.consecutive_successes += 1
            if previous in {"offline", "recovering"}:
                if self.consecutive_successes >= recovery_after:
                    self.connectivity = "online"
                    if self.offline_since is not None:
                        self.last_outage_duration = max(
                            0.0, now - self.offline_since
                        )
                    self.offline_since = None
                    self.online_since = now
                else:
                    self.connectivity = "recovering"
            else:
                self.connectivity = "online"
            if previous != self.connectivity:
                self.last_transition = now
            return previous != self.connectivity

    def error(
        self,
        message: str,
        offline_after: int = 1,
        *,
        now: float | None = None,
    ) -> bool:
        """Record a read failure without replacing last valid data.

        ``now`` is the time of the read; the current time when omitted.
        """

        now = time.time() if now is None else now
        with self.lock:
            previous = self.connectivity
            self.last_error = message
            self.consecutive_successes = 0
            self.consecutive_failures += 1
            should_offline = self.consecutive_failures >= offline_after
            if previous == "recovering":
                should_offline = True
            if should_offline and previous != "offline":
                self.connectivity = "offline"
                self.online_since = None
                if self.offline_since is None:
                    self.offline_since = now
                    self.outage_count += 1
            if previous != self.connectivity:
                self.last_transition = now
            return previous != self.connectivity

    def snapshot(self) -> dict[str, object]:
        """Return a consistent JSON-ready snapshot."""

        with self.lock:
            return {
                "version": VERSION,
                "started_at": self.started_at,
                "last_success": self.last_success,
                "last_error": self.last_error,
                "voltage": self.voltage,
                "frequency": self.frequency,
                "rpc_ms": self.rpc_ms,
                "connectivity": self.connectivity,
                "consecutive_failures": self.consecutive_failures,
                "consecutive_successes": self.consecutive_successes,
                "offline_since": self.offline_since,
                "online_since": self.online_since,
                "outage_count": self.outage_count,
                "last_transition": self.last_transition,
                "last_outage_duration": self.last_outage_duration,
            }
