"""Write and inspect a provenance-labelled local YASNO QA cache safely."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import outage_data_ua
import svitlopulse
from outage_data_ua import fetch_kyiv_snapshot, plan_days
from yasno_schedule import (
    KYIV,
    MAX_BYTES,
    MAX_CAPTURE_AGE_S,
    YASNO_URL,
    YasnoDay,
    YasnoEmergency,
    fetch_live,
    outage_windows,
    parse_provider_state,
    parse_timestamp,
)

CACHE_SCHEMA = 1
CACHE_LIMIT = MAX_BYTES + 8192
YASNO_REGION = 25
YASNO_DSO = 902


@dataclass(frozen=True)
class DtekPlan:
    """DTEK slots of one day, shown when YASNO publishes no slots itself."""

    group: str
    day: str
    bars: str
    retrieved_at: float
    source: str = outage_data_ua.SOURCE_NAME


def canonical_data(data: object, limit: int = MAX_BYTES) -> bytes:
    """Serialize source data consistently for corruption detection."""

    if not isinstance(data, dict):
        raise ValueError("YASNO cache payload must be a JSON object")
    try:
        raw = json.dumps(
            data, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("YASNO cache payload is not JSON") from exc
    if len(raw) > limit:
        raise ValueError("YASNO cache payload exceeds the size limit")
    return raw


def build_cache(
    data: dict, captured: datetime, plan: dict | None = None
) -> dict:
    """Describe a direct fetched response with explicit source metadata.

    The optional DTEK plan travels in the same file under its own key, so
    it is never mixed with what YASNO answered.
    """

    if captured.tzinfo is None or captured.utcoffset() is None:
        raise ValueError("capture time must be timezone-aware")
    checksum = hashlib.sha256(canonical_data(data)).hexdigest()
    envelope = {
        "schema": CACHE_SCHEMA,
        "source_url": YASNO_URL,
        "region_id": YASNO_REGION,
        "dso_id": YASNO_DSO,
        "retrieved_at": captured.astimezone(timezone.utc).isoformat(),
        "sha256": checksum,
        "payload": data,
    }
    if plan is not None:
        envelope["dtek_plan"] = plan
    return envelope


def assert_safe_path(path: Path, writing: bool = False) -> None:
    """Reject links, unsafe existing files and missing parent folders."""

    if path.is_symlink() or any(
        parent.is_symlink() for parent in (path.parent, *path.parent.parents)
    ):
        raise ValueError("YASNO cache path may not be a symlink")
    if not path.parent.is_dir():
        raise ValueError("YASNO cache parent directory missing")
    if path.parent.stat().st_mode & 0o022:
        raise ValueError("YASNO cache parent is writable by other users")
    if path.exists():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("YASNO cache path is not a regular file")
        if info.st_mode & 0o022:
            raise ValueError("YASNO cache is writable by another user")
    elif not writing:
        raise FileNotFoundError(path)


def atomic_write(path: str, envelope: dict) -> None:
    """Atomically install a 0600 cache file after validating its size."""

    target = Path(path)
    assert_safe_path(target, writing=True)
    raw = canonical_data(envelope, CACHE_LIMIT)
    if len(raw) > CACHE_LIMIT:
        raise ValueError("YASNO envelope too large")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=target.parent, prefix=".yasno-", delete=False
        ) as file:
            temporary = Path(file.name)
            os.fchmod(file.fileno(), 0o600)
            file.write(raw)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, target)
        descriptor = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_envelope(path: str) -> dict:
    """Read a protected, size-limited cache file with a known schema."""

    file = Path(path)
    assert_safe_path(file)
    info = file.lstat()
    if info.st_size > CACHE_LIMIT:
        raise ValueError("YASNO trusted cache exceeds size limit")
    envelope = json.loads(file.read_bytes())
    if (
        not isinstance(envelope, dict)
        or envelope.get("schema") != CACHE_SCHEMA
    ):
        raise ValueError("YASNO trusted cache schema invalid")
    return envelope


def read_verified_cache(path: str) -> tuple[dict, datetime]:
    """Validate cache metadata and checksum; no provider calls."""

    envelope = load_envelope(path)
    expected = (YASNO_URL, YASNO_REGION, YASNO_DSO)
    actual = tuple(
        envelope.get(key) for key in ("source_url", "region_id", "dso_id")
    )
    if actual != expected:
        raise ValueError("YASNO trusted cache provider metadata invalid")
    payload = envelope.get("payload")
    checksum = hashlib.sha256(canonical_data(payload)).hexdigest()
    if envelope.get("sha256") != checksum:
        raise ValueError("YASNO trusted cache checksum mismatch")
    captured = parse_timestamp(envelope.get("retrieved_at"))
    return payload, captured


def stored_plan(path: str) -> dict | None:
    """Return the DTEK plan record as saved, or None if there is none."""

    try:
        plan = load_envelope(path).get("dtek_plan")
    except (ValueError, OSError):
        return None
    return plan if isinstance(plan, dict) else None


def checked_at(plan: dict, day: str) -> str | None:
    """Return when the slots of a day were last seen at the source.

    `kept` lists the days that the last answer did not have.
    """

    return plan.get("kept", {}).get(day, plan.get("retrieved_at"))


def source_of(plan: dict, day: str) -> str:
    """Return the name of the site that gave the slots of a day."""

    return plan.get("sources", {}).get(day, outage_data_ua.SOURCE_NAME)


def read_dtek_plan(
    path: str,
    group: str,
    now: datetime,
    days_ahead: int = 0,
    max_age_s: float = MAX_CAPTURE_AGE_S,
) -> DtekPlan | None:
    """Return the DTEK slots of a day if they were checked recently.

    The day is today, or the given number of days later. `max_age_s` is
    larger only where an old plan is shown together with a mark.
    """

    plan = stored_plan(path)
    if plan is None or plan.get("group") != group:
        return None
    local = now.astimezone(KYIV) + timedelta(days=days_ahead)
    day = local.date().isoformat()
    try:
        retrieved = parse_timestamp(checked_at(plan, day))
    except ValueError:
        return None
    if not 0 <= (now - retrieved).total_seconds() <= max_age_s:
        return None
    days = plan.get("days")
    bars = days.get(day) if isinstance(days, dict) else None
    if not isinstance(bars, str) or not re.fullmatch("[OX?]{48}", bars):
        return None
    return DtekPlan(
        group, day, bars, retrieved.timestamp(), source_of(plan, day)
    )


def missing_days(
    plan: dict | None, group: str, fresh: dict[str, str], today: str
) -> dict[str, str]:
    """Return the saved days from today on that a new answer lacks."""

    if plan is None or plan.get("group") != group:
        return {}
    days = plan.get("days")
    if not isinstance(days, dict):
        return {}
    return {
        day: bars
        for day, bars in days.items()
        if day >= today and day not in fresh
    }


def main_source_days(group: str) -> dict[str, str]:
    """Download the DTEK slots from the copy on GitHub."""

    source, _ = fetch_kyiv_snapshot()
    return plan_days(source, "kyiv", group)


def backup_source_days(group: str) -> dict[str, str]:
    """Download the DTEK slots from SvitloPulse."""

    answer, received = svitlopulse.fetch_group(group)
    return svitlopulse.group_days(answer, group, received)


def download_days(group: str, today: str) -> tuple[dict, dict]:
    """Return the slots of each day and the name of the site they are from.

    The second site is asked only when the first one fails or has no slots
    for today. The slots of the first site always win. When neither site
    answers, the error of the last one is raised.
    """

    days, sources, error = {}, {}, None
    for name, download in (
        (outage_data_ua.SOURCE_NAME, main_source_days),
        (svitlopulse.SOURCE_NAME, backup_source_days),
    ):
        try:
            found = download(group)
        except (ValueError, OSError, TypeError, KeyError) as exc:
            error = exc
            continue
        for day in found.keys() - days.keys():
            days[day], sources[day] = found[day], name
        if today in days:
            return days, sources
    if not days and error is not None:
        raise error
    return days, sources


def refresh_dtek_plan(path: str, group: str = "12.1") -> dict[str, str]:
    """Download DTEK slots and save them next to the last YASNO answer.

    A day that disappeared from the source stays saved together with the
    time when it was last seen there. The names of the sites are returned
    for each downloaded day.
    """

    data, captured = read_verified_cache(path)
    retrieved = datetime.now(timezone.utc)
    today = retrieved.astimezone(KYIV).date().isoformat()
    days, sources = download_days(group, today)
    previous = stored_plan(path)
    missing = missing_days(previous, group, days, today)
    plan = {
        "group": group,
        "retrieved_at": retrieved.isoformat(),
        "days": {**missing, **days},
        "kept": {day: checked_at(previous, day) for day in missing},
        "sources": {
            **{day: source_of(previous, day) for day in missing},
            **sources,
        },
    }
    atomic_write(path, build_cache(data, captured, plan))
    return sources


def reject_provider_regression(
    path: str, result: YasnoDay | YasnoEmergency
) -> None:
    """Do not revive a plan older than a known same-day emergency notice."""
    try:
        previous_data, previous_time = read_verified_cache(path)
        previous = parse_provider_state(
            previous_data, result.group, previous_time, previous_time
        )
    except (ValueError, OSError, TypeError, KeyError):
        return
    if previous.day != result.day:
        return
    if result.published_at < previous.published_at:
        raise ValueError("refusing an older YASNO publication")
    if (
        isinstance(previous, YasnoEmergency)
        and isinstance(result, YasnoDay)
        and result.published_at <= previous.published_at
    ):
        raise ValueError("plan must be newer than last emergency notice")


def fetch_to_cache(path: str, group: str = "12.1"):
    """Atomically accept a valid plan or authoritative emergency notice."""
    data, captured = fetch_live()
    result = parse_provider_state(
        data, group, datetime.now(timezone.utc), captured
    )
    reject_provider_regression(path, result)
    # Keep the last DTEK plan: its own refresh may fail this time.
    atomic_write(path, build_cache(data, captured, stored_plan(path)))
    return result


def main() -> None:
    """Write an opt-in QA cache without touching Shelly or Telegram."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, help="Existing directory")
    parser.add_argument("--group", default="12.1")
    args = parser.parse_args()
    result = fetch_to_cache(args.output, args.group)
    print("YASNO cache updated (direct public HTTPS response)")
    print(f"Group {result.group} / day {result.day}")
    if isinstance(result, YasnoEmergency):
        print("EmergencyShutdowns: planning intervals suspended")
    else:
        print(
            "Planned outage forecast:",
            ", ".join(outage_windows(result.bars)) or "none published",
        )
    print("No Shelly or Telegram changes")


if __name__ == "__main__":
    main()
