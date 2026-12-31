"""Build the short power summary for other devices in the home network.

A status panel or a small display reads `/api/v1/power/summary`. The answer
holds only current values. A value that is not known now is `null`, never
zero and never an old reading. The full description for users is in
`docs/POWER_SUMMARY.md`.

Rules for changes: a new field may be added to version 1. If a field has to
be renamed, removed or gets another meaning, make version 2 at a new address.
"""

from __future__ import annotations

from datetime import datetime, timezone

SUMMARY_PATH = "/api/v1/power/summary"
API_VERSION = 1


def utc_text(moment: float | None) -> str | None:
    """Write a moment as UTC text, for example 2026-01-31T18:05:00Z."""

    if moment is None:
        return None
    utc = datetime.fromtimestamp(moment, timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def rounded(value: float | None, digits: int) -> float | None:
    """Round a known value and keep an unknown one unknown."""

    return None if value is None else round(value, digits)


def phase_summary(phase: str, snap: dict) -> dict[str, object]:
    """Describe one phase from its state in `health_server`.

    A phase that is not set up has the same fields, all without a value.
    """

    return {
        "phase": phase,
        "connection": snap["connectivity"],
        "fresh": not snap.get("sample_is_stale", True),
        "voltage_v": rounded(snap.get("live_voltage"), 1),
        "frequency_hz": rounded(snap.get("live_frequency"), 2),
        "sample_at": utc_text(snap.get("last_success")),
        "sample_age_s": rounded(snap.get("sample_age_seconds"), 1),
    }


def power_summary(snapshots: dict[str, dict], now: float) -> dict[str, object]:
    """Return the whole answer for the states of L1, L2 and L3."""

    return {
        "api_version": API_VERSION,
        "generated_at": utc_text(now),
        "phases": [
            phase_summary(phase, snap) for phase, snap in snapshots.items()
        ],
    }
