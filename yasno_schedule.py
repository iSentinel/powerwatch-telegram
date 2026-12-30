"""Validate direct YASNO Kyiv/DTEK outage forecasts independently of Shelly."""

from __future__ import annotations

import argparse
import json
import re
import stat
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

KYIV = ZoneInfo("Europe/Kyiv")
YASNO_URL = (
    "https://app.yasno.ua/api/blackout-service/public/shutdowns/"
    "regions/25/dsos/902/planned-outages"
)
MAX_BYTES = 1_048_576
MAX_CAPTURE_AGE_S = 7200
MAX_PUBLICATION_AGE_S = 36 * 3600
SLOT_KINDS = {"NotPlanned": "O", "Definite": "X", "Possible": "?"}


@dataclass(frozen=True)
class YasnoDay:
    """Provenance-labelled *forecast*, not measured electricity."""

    group: str
    day: str
    bars: str
    published_at: float
    retrieved_at: float
    source: str = "yasno-kyiv-dtek"
    status: str = "ScheduleApplies"


@dataclass(frozen=True)
class YasnoEmergency:
    """Provider cancellation of planned intervals, never physical telemetry."""

    group: str
    day: str
    published_at: float
    retrieved_at: float
    source: str = "yasno-kyiv-dtek"
    status: str = "EmergencyShutdowns"


EMERGENCY_TEXT = {
    "uk": "Аварійні відключення: плановий графік не діє",
    "ru": "Аварийные отключения: плановый график не действует",
    "en": "Emergency shutdowns: planned schedule suspended",
}


def emergency_text(language: str) -> str:
    """Return a source-status label, not a measured power claim."""
    return EMERGENCY_TEXT.get(language, EMERGENCY_TEXT["uk"])


def parse_timestamp(value: object) -> datetime:
    """Only accept an ISO timestamp with an explicit time-zone offset."""

    if not isinstance(value, str):
        raise ValueError("source timestamp missing")
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("source timestamp invalid") from exc
    if date.tzinfo is None or date.utcoffset() is None:
        raise ValueError("source timestamp lacks timezone")
    return date


def schedule_slots(slots: object) -> str:
    """Require 48 half-hour slots with no gap, overlap or unknown types."""

    if not isinstance(slots, list) or not slots:
        raise ValueError("schedule slots missing")
    start = 0
    segments = []
    for slot in slots:
        if not isinstance(slot, dict):
            raise ValueError("schedule slot must be an object")
        lo, hi, kind = (slot.get(x) for x in ("start", "end", "type"))
        if type(lo) is not int or type(hi) is not int:
            raise ValueError("schedule minutes must be integers")
        if lo != start or not (lo < hi <= 1440):
            raise ValueError("schedule has a gap, overlap, or bad end")
        if lo % 30 or hi % 30 or kind not in SLOT_KINDS:
            raise ValueError("schedule slot type or alignment unknown")
        segments.append(SLOT_KINDS[kind] * ((hi - lo) // 30))
        start = hi
    bars = "".join(segments)
    if start != 1440 or len(bars) != 48:
        raise ValueError("schedule does not cover the full day")
    return bars


def validate_day_date(record: dict, now: datetime) -> None:
    """Require the current calendar date at Kyiv midnight."""
    timestamp = parse_timestamp(record.get("date"))
    local = timestamp.astimezone(KYIV)
    if local.time().replace(tzinfo=None).isoformat() != "00:00:00":
        raise ValueError("schedule date is not Kyiv midnight")
    if local.date() != now.astimezone(KYIV).date():
        raise ValueError("schedule date differs from today")


def validate_day(record: object, now: datetime) -> str:
    """Check Kyiv calendar day and a published applicable schedule."""
    if not isinstance(record, dict):
        raise ValueError("schedule day missing")
    if record.get("status") != "ScheduleApplies":
        raise ValueError("schedule not published or not applicable")
    validate_day_date(record, now)
    return schedule_slots(record.get("slots"))


def day_bars_or_emergency(record: object, now: datetime) -> str | None:
    """Validate a dated record; None means explicit emergency, never green."""
    if (
        isinstance(record, dict)
        and record.get("status") == "EmergencyShutdowns"
    ):
        validate_day_date(record, now)
        if record.get("slots") != []:
            raise ValueError(
                "emergency notice must not contain schedule slots"
            )
        return None
    return validate_day(record, now)


def current_day_state(record: dict, now: datetime) -> str | None:
    """Require valid adjacent dated records during the API midnight lag."""
    try:
        return day_bars_or_emergency(record.get("today"), now)
    except ValueError as error:
        if str(error) != "schedule date differs from today":
            raise
    yesterday = now.astimezone(KYIV) - timedelta(days=1)
    day_bars_or_emergency(record.get("today"), yesterday)
    return day_bars_or_emergency(record.get("tomorrow"), now)


def current_day_bars(record: dict, now: datetime) -> str:
    """Only return a plan, never represent emergency as an empty timeline."""
    bars = current_day_state(record, now)
    if bars is None:
        raise ValueError("schedule not published or not applicable")
    return bars


def emergency_reported_today(record: dict, now: datetime) -> bool:
    """Return whether the answer names emergency shutdowns for today."""

    try:
        return current_day_state(record, now) is None
    except ValueError:
        return False


def validated_record(
    data: object, group: str, now: datetime, retrieved_at: datetime
) -> tuple[dict, datetime]:
    """Validate provider identity, group, capture and publication freshness."""
    if now.tzinfo is None or retrieved_at.tzinfo is None:
        raise ValueError("timezone-aware times required")
    if not re.fullmatch(r"\d{1,2}\.\d", group):
        raise ValueError("unsupported outage group")
    age = (now - retrieved_at).total_seconds()
    if not 0 <= age <= MAX_CAPTURE_AGE_S:
        raise ValueError("YASNO capture is stale or in the future")
    if not isinstance(data, dict) or group not in data:
        raise ValueError("YASNO group missing")
    record = data[group]
    if not isinstance(record, dict):
        raise ValueError("YASNO group structure invalid")
    published = parse_timestamp(record.get("updatedOn"))
    age = (now - published).total_seconds()
    # YASNO changes "updatedOn" only when the notice itself changes, so a long
    # emergency gets an old time while YASNO still reports it for today.
    outdated = age > MAX_PUBLICATION_AGE_S
    if age < 0 or (outdated and not emergency_reported_today(record, now)):
        raise ValueError("YASNO publication timestamp stale or invalid")
    return record, published


def parse_schedule(
    data: object, group: str, now: datetime, retrieved_at: datetime
) -> YasnoDay:
    """Accept only published interval schedules for consumers of bars."""
    record, published = validated_record(data, group, now, retrieved_at)
    bars = current_day_bars(record, now)
    return YasnoDay(
        group,
        now.astimezone(KYIV).date().isoformat(),
        bars,
        published.timestamp(),
        retrieved_at.timestamp(),
    )


def tomorrow_bars(
    data: object, group: str, now: datetime, retrieved_at: datetime
) -> str | None:
    """Return the plan for tomorrow, or None until it is published."""

    record, _ = validated_record(data, group, now, retrieved_at)
    next_day = now.astimezone(KYIV) + timedelta(days=1)
    try:
        return day_bars_or_emergency(record.get("tomorrow"), next_day)
    except ValueError:
        return None


def parse_provider_state(
    data: object, group: str, now: datetime, retrieved_at: datetime
) -> YasnoDay | YasnoEmergency:
    """Accept a current plan or explicit emergency, including date rollover."""
    record, published = validated_record(data, group, now, retrieved_at)
    bars = current_day_state(record, now)
    day = now.astimezone(KYIV).date().isoformat()
    if bars is None:
        return YasnoEmergency(
            group, day, published.timestamp(), retrieved_at.timestamp()
        )
    return YasnoDay(
        group, day, bars, published.timestamp(), retrieved_at.timestamp()
    )


def read_cached(path: str) -> tuple[dict, datetime]:
    """Read a bounded regular JSON file, treating mtime as cache age."""

    file = Path(path)
    info = file.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
        raise ValueError("YASNO cache is not a bounded regular file")
    raw = file.read_bytes()
    if len(raw) > MAX_BYTES:
        raise ValueError("YASNO cache is too large")
    data = json.loads(raw)
    return data, datetime.fromtimestamp(info.st_mtime, timezone.utc)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Forbid redirection away from the pinned public provider URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """Never follow a redirect to another origin."""

        return None


def fetch_live() -> tuple[dict, datetime]:
    """Fetch a size-limited response from the pinned public HTTPS API."""

    request = urllib.request.Request(
        YASNO_URL, headers={"Accept": "application/json"}
    )
    with urllib.request.build_opener(NoRedirect()).open(
        request, timeout=15
    ) as response:
        if response.geturl() != YASNO_URL or response.status != 200:
            raise ValueError("YASNO returned a different endpoint")
        content_type = response.headers.get("Content-Type", "")
        if content_type.split(";", 1)[0] != "application/json":
            raise ValueError("YASNO did not return JSON")
        raw = response.read(MAX_BYTES + 1)
        received_at = datetime.now(timezone.utc)
    if len(raw) > MAX_BYTES:
        raise ValueError("YASNO response too large")
    return json.loads(raw), received_at


def clock_for_slot(index: int) -> str:
    """Format one 30-minute index as an exact 24-hour clock time."""

    return f"{index // 2:02d}:{30 * (index % 2):02d}"


def outage_windows(bars: str) -> list[str]:
    """Return definite outage windows for display, never mains events."""

    windows = []
    start = None
    for index in range(49):
        off = index < 48 and bars[index] == "X"
        if off and start is None:
            start = index
        elif not off and start is not None:
            windows.append(f"{clock_for_slot(start)}–{clock_for_slot(index)}")
            start = None
    return windows


def main() -> None:
    """Print a bounded QA forecast; do not change production or Telegram."""

    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--fetch", action="store_true")
    source.add_argument("--file", help="Previously captured YASNO JSON")
    parser.add_argument("--group", default="12.1")
    parser.add_argument("--json", action="store_true", help="JSON summary")
    args = parser.parse_args()
    data, captured = fetch_live() if args.fetch else read_cached(args.file)
    result = parse_schedule(
        data, args.group, datetime.now(timezone.utc), captured
    )
    if args.json:
        print(json.dumps(asdict(result), ensure_ascii=False))
    else:
        print("YASNO · Kyiv DTEK · forecast (not measured mains)")
        print(f"Group {result.group}, day {result.day}")
        print(
            "Definite planned windows:",
            ", ".join(outage_windows(result.bars)) or "none published",
        )


if __name__ == "__main__":
    main()
