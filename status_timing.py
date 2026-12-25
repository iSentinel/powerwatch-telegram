"""Choose how soon the Telegram status is updated after a change.

With `TELEGRAM_ADAPTIVE_STATUS_ENABLED=true` a big change on any phase is
shown sooner than a small one. Each phase is compared with what the last
successfully sent status said about it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

# Time of the last update when there was none yet, or when the next one
# must be sent at once. Zero would not do: the clock starts from zero when
# the computer starts, so zero may be only a few seconds ago.
NEVER = float("-inf")
# The phase was lost, came back or changed its voltage level, or the
# voltage moved by FAST_CHANGE_V or more.
FAST_INTERVAL_SEC = 10.0
FAST_CHANGE_V = 5.0
# The voltage moved by MEDIUM_CHANGE_V or more.
MEDIUM_INTERVAL_SEC = 15.0
MEDIUM_CHANGE_V = 2.0


@dataclass(frozen=True, slots=True)
class PhaseStatus:
    """What a status says about one phase.

    `voltage` and `level` are None while the phase is not online, because
    the last known voltage is then no longer a live measurement.
    """

    connectivity: str
    voltage: float | None = None
    level: str | None = None


def phase_interval(
    sent: PhaseStatus | None, now: PhaseStatus, steady: float
) -> float:
    """Return the seconds between updates that one phase asks for."""

    if sent is None or sent.connectivity != now.connectivity:
        return min(steady, FAST_INTERVAL_SEC)
    if sent.level != now.level:
        return min(steady, FAST_INTERVAL_SEC)
    if sent.voltage is None or now.voltage is None:
        return steady
    change = abs(now.voltage - sent.voltage)
    if change >= FAST_CHANGE_V:
        return min(steady, FAST_INTERVAL_SEC)
    if change >= MEDIUM_CHANGE_V:
        return min(steady, MEDIUM_INTERVAL_SEC)
    return steady


def status_interval(
    sent: Mapping[str, PhaseStatus],
    now: Mapping[str, PhaseStatus],
    steady: float,
) -> float:
    """Return the shortest interval that any phase asks for.

    `steady` is the usual interval, used while nothing important changes.
    """

    return min(
        phase_interval(sent.get(phase), status, steady)
        for phase, status in now.items()
    )
