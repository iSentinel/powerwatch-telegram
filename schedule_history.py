"""Save the outage schedule of each day and compare it with the facts.

`ScheduleHistory` is a part of the `Monitor` class of `app.py`, kept in its
own file. The supplier publishes only today and tomorrow, so the bot saves
the schedule while it is fresh. The weekly report then shows how long the
meter did not answer while the schedule planned an outage, and how long it
did not answer while the schedule promised power. Every half hour is
compared with the schedule that the bot knew when the half hour began.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from advanced_features import lost_connections
from outage_notice import planned_marks
from telegram_i18n import duration_text, tr
from yasno_schedule import KYIV

HALF_HOUR = 1800.0
# The schedule is saved again after this many seconds.
SCHEDULE_SAVE_SECONDS = 60.0
# Seven days back from now touch eight calendar days, the ninth is tomorrow.
SCHEDULE_HISTORY_DAYS = 9
# Start of the name under which the schedules of one group are saved, as a
# JSON object {"2026-12-24": "OOXX..."}.
SCHEDULE_HISTORY_KEY = "outage_schedule_history"
# A saved day has one letter for each half hour, like the picture card:
# "O" is power, "X" is a planned outage and "?" is a possible outage.
# A day without a saved schedule is treated as "?" as well.
UNKNOWN_DAY = "?" * 48


@dataclass
class ScheduleTime:
    """Seconds with one kind of plan, and how many had no connection."""

    total: float = 0.0
    lost: float = 0.0


def half_hour_index(local: datetime) -> int:
    """Return the number of the half hour of the day, from 0 to 47."""

    return local.hour * 2 + local.minute // 30


def updated_day(saved: str, fresh: str, begun: int) -> str:
    """Take the fresh schedule, but keep the half hours that have begun.

    `begun` is their number. For them the saved text stays as it is: the
    plan known at that time, or "?" when the bot did not have one.
    """

    return saved[:begun] + fresh[begun:]


def updated_history(
    history: dict[str, str], marks: str, now: datetime
) -> dict[str, str]:
    """Add the marks of today and, when published, of tomorrow.

    Tomorrow is saved in advance, because its first half hour begins at
    the same moment as the day itself.
    """

    today = now.date()
    plans = [(today, marks[:48], half_hour_index(now) + 1)]
    if marks[48:]:
        plans.append((today + timedelta(days=1), marks[48:], 0))
    days = dict(history)
    for date, fresh, begun in plans:
        day = date.isoformat()
        days[day] = updated_day(days.get(day, UNKNOWN_DAY), fresh, begun)
    return dict(sorted(days.items())[-SCHEDULE_HISTORY_DAYS:])


def compare_with_schedule(
    history: dict[str, str],
    lost: list[tuple[float, float]],
    since: float,
    until: float,
) -> dict[str, ScheduleTime]:
    """Split the time by the kind of plan and add up the lost connection.

    `lost` lists the periods without connection as start and end times.
    Kyiv is always a whole number of hours away from UTC, so half hours
    begin at the same moments in both, also when the clocks are changed.
    """

    result = {mark: ScheduleTime() for mark in "XO?"}
    start = since
    while start < until:
        end = min(start - start % HALF_HOUR + HALF_HOUR, until)
        local = datetime.fromtimestamp(start, KYIV)
        marks = history.get(local.date().isoformat(), UNKNOWN_DAY)
        spent = result[marks[half_hour_index(local)]]
        spent.total += end - start
        spent.lost += sum(
            max(0.0, min(end, finish) - max(start, begin))
            for begin, finish in lost
        )
        start = end
    return result


class ScheduleHistory:
    """The saved schedule part of `Monitor`."""

    def schedule_history_key(self) -> str:
        """Return the name of the saved schedules of the current group."""

        return f"{SCHEDULE_HISTORY_KEY}:{self.cfg.yasno_group}"

    def saved_schedules(self) -> dict[str, str]:
        """Return the saved schedule of each day, by date in Kyiv."""

        saved = self.storage.get_meta(self.schedule_history_key())
        return json.loads(saved or "{}")

    def maybe_save_schedule(self) -> None:
        """Save the fresh schedule, also while the power is off."""

        clock = time.monotonic()
        if clock < self.next_schedule_save:
            return
        self.next_schedule_save = clock + SCHEDULE_SAVE_SECONDS
        now = datetime.fromtimestamp(time.time(), KYIV)
        marks, _ = planned_marks(self.cfg, now)
        if not marks:
            return
        saved = self.saved_schedules()
        days = updated_history(saved, marks, now)
        if days != saved:
            key = self.schedule_history_key()
            self.storage.set_meta(key, json.dumps(days))

    def schedule_comparison_lines(
        self, since: float, until: float
    ) -> list[str]:
        """Compare the schedule with the lost connection of phase L1.

        There are no lines when no schedule was saved for this time.
        """

        lost = lost_connections(self.cfg.database_path, "L1", since, until)
        times = compare_with_schedule(
            self.saved_schedules(), lost, since, until
        )
        if not times["X"].total and not times["O"].total:
            return []
        lang = self.language
        label = self.phase_label("L1")
        lines = [tr(lang, "weekly_schedule_title", phase=label)]
        for mark, key in (
            ("X", "weekly_schedule_off"),
            ("O", "weekly_schedule_on"),
            ("?", "weekly_schedule_unknown"),
        ):
            if times[mark].total:
                total = duration_text(times[mark].total, lang)
                gone = duration_text(times[mark].lost, lang)
                lines.append(tr(lang, key, total=total, lost=gone))
        return lines
