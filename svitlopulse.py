"""Read the DTEK Kyiv schedule of one group from the SvitloPulse service.

SvitloPulse (https://svitlopulse.andrewboyko.name/api/) is an independent
site that collects the schedules of the suppliers. The bot asks it only when
the main source of the DTEK hours has none for today. The answer is a
forecast, not a measurement. Only the standard library is used, because the
schedule is downloaded outside of the container of the bot.
"""

from __future__ import annotations

import json
import re
import urllib.request
from datetime import date, datetime, timedelta, timezone

from yasno_schedule import KYIV, NoRedirect, parse_timestamp

SOURCE_NAME = "SvitloPulse"
OPERATOR = "dtek-kem"  # DTEK Kyiv Electric Networks
GROUP_URL = f"https://svitlopulse.andrewboyko.name/api/v1/groups/{OPERATOR}/"
MAX_BYTES = 64 * 1024
# The service renews its answer about every 30 seconds.
MAX_ANSWER_AGE_S = 600
HALF_HOUR = timedelta(minutes=30)
KIND_MARKS = {"on": "O", "off": "X", "maybe": "?"}


def fetch_group(group: str) -> tuple[object, datetime]:
    """Download the size-limited public answer for one group."""

    if not re.fullmatch(r"\d{1,2}\.\d", group):
        raise ValueError("unsupported outage group")
    opener = urllib.request.build_opener(NoRedirect())
    with opener.open(GROUP_URL + group, timeout=10) as response:
        raw = response.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("SvitloPulse answer is too large")
    return json.loads(raw), datetime.now(timezone.utc)


def check_answer(answer: object, group: str, now: datetime) -> dict:
    """Accept only a fresh plan in force for the right group."""

    if not isinstance(answer, dict):
        raise ValueError("SvitloPulse answer is not a JSON object")
    record, operator = answer.get("group"), answer.get("operator")
    if not isinstance(record, dict) or not isinstance(operator, dict):
        raise ValueError("SvitloPulse answer is incomplete")
    if record.get("key") != f"{OPERATOR}:{group}":
        raise ValueError("SvitloPulse answered for another group")
    age = (now - parse_timestamp(answer.get("at"))).total_seconds()
    if abs(age) > MAX_ANSWER_AGE_S or operator.get("stale") is not False:
        raise ValueError("SvitloPulse data is old")
    if record.get("plan_status") != "applies":
        raise ValueError("SvitloPulse has no schedule in force")
    return record


def slot_index(moment: datetime, day: date) -> int:
    """Return how many half hours of the day have passed, from 0 to 48."""

    midnight = datetime.combine(day, datetime.min.time())
    # Clock time without a zone, so that every day has 48 half hours.
    index, rest = divmod(
        moment.astimezone(KYIV).replace(tzinfo=None) - midnight, HALF_HOUR
    )
    if rest or not 0 <= index <= 48:
        raise ValueError("SvitloPulse period is outside of its day")
    return index


def day_marks(periods: object, day: date) -> str | None:
    """Turn the periods of one day into 48 half-hour marks.

    The service lists the outages; the time between them has power. An
    empty list may also mean that nothing is known, so it gives None.
    """

    if not isinstance(periods, list):
        raise ValueError("SvitloPulse day is not a list")
    marks = ["O"] * 48
    for period in periods:
        if (
            not isinstance(period, dict)
            or period.get("kind") not in KIND_MARKS
        ):
            raise ValueError("SvitloPulse period is unknown")
        start = slot_index(parse_timestamp(period.get("start")), day)
        end = slot_index(parse_timestamp(period.get("end")), day)
        if start >= end:
            raise ValueError("SvitloPulse period has no length")
        marks[start:end] = KIND_MARKS[period["kind"]] * (end - start)
    return "".join(marks) if periods else None


def group_days(answer: object, group: str, now: datetime) -> dict[str, str]:
    """Return the known days, today and tomorrow, keyed by their dates."""

    record = check_answer(answer, group, now)
    today = now.astimezone(KYIV).date()
    result = {}
    for name, day in (("today", today), ("tomorrow", today + timedelta(1))):
        marks = day_marks(record.get(name), day)
        if marks is not None:
            result[day.isoformat()] = marks
    return result
