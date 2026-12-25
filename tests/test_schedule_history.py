"""Check the comparison of the outage schedule with the lost connection."""

from __future__ import annotations

import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from unittest.mock import patch

from test_app import APP
from test_outage_notice import (
    BEFORE_OUTAGE,
    KYIV,
    LATE_EVENING,
    ScheduleBotTestCase,
)
from test_yasno_schedule import response

from schedule_history import compare_with_schedule, updated_day
from telegram_i18n import LANGUAGES

DAY = datetime(2026, 11, 8, tzinfo=KYIV)
# The schedule of `response`: outages at 04:00-11:30 and 14:30-22:00.
MARKS = "O" * 8 + "X" * 15 + "O" * 6 + "X" * 15 + "O" * 4
# The same day saved for the first time at 03:31.
SAVED = "?" * 8 + MARKS[8:]


def at(clock: str) -> float:
    """Return the moment of the test day at this time in Kyiv."""

    hour, minute = map(int, clock.split(":"))
    return DAY.replace(hour=hour, minute=minute).timestamp()


def minutes(times: dict) -> dict[str, tuple[int, int]]:
    """Return the total and the lost time of each mark in minutes."""

    return {
        mark: (round(spent.total / 60), round(spent.lost / 60))
        for mark, spent in times.items()
    }


class CompareTests(unittest.TestCase):
    """The arithmetic, without a running bot."""

    def compare(self, marks: str, lost: list, since: str, until: str) -> dict:
        """Compare one day; `lost` has the times as text."""

        periods = [(at(begin), at(end)) for begin, end in lost]
        history = {"2026-11-08": marks}
        times = compare_with_schedule(history, periods, at(since), at(until))
        return minutes(times)

    def test_lost_time_is_split_by_the_plan(self):
        """An outage that starts early and ends late is not all planned."""

        found = self.compare(MARKS, [("03:50", "11:42")], "00:10", "12:00")
        self.assertEqual(found, {"X": (450, 450), "O": (260, 22), "?": (0, 0)})

    def test_planned_outage_may_not_happen(self):
        """The planned time is counted also without a lost connection.

        The report may start in the middle of a half hour.
        """

        found = self.compare(MARKS, [("16:05", "16:15")], "14:10", "17:00")
        self.assertEqual(found, {"X": (150, 10), "O": (20, 0), "?": (0, 0)})

    def test_possible_outage_and_missing_day_are_unknown(self):
        """Neither of them says whether there should be power."""

        marks = "O" * 46 + "??"
        lost = [(at("22:30"), DAY.timestamp() + 25 * 3600)]
        until = DAY.timestamp() + 26 * 3600
        times = compare_with_schedule(
            {"2026-11-08": marks}, lost, at("22:00"), until
        )
        self.assertEqual(
            minutes(times), {"X": (0, 0), "O": (60, 30), "?": (180, 120)}
        )

    def test_days_when_the_clocks_change(self):
        """Such a day has 23 or 25 hours, all of them are counted once."""

        for date, hours, planned in (
            ("2026-03-29", 23, 60),
            ("2026-10-25", 25, 180),
        ):
            day = datetime.fromisoformat(date).replace(tzinfo=KYIV)
            end = (day + timedelta(days=1)).timestamp()
            marks = "OOOOXXXX" + "O" * 40
            times = compare_with_schedule(
                {date: marks}, [], day.timestamp(), end
            )
            total = minutes(times)
            self.assertEqual(total["X"], (planned, 0))
            self.assertEqual(total["O"][0], hours * 60 - planned)

    def test_past_half_hours_are_not_rewritten(self):
        """A later schedule changes only what has not begun yet."""

        self.assertEqual(updated_day("OOOO", "XXXX", 0), "XXXX")
        self.assertEqual(updated_day("OOOO", "XXXX", 1), "OXXX")
        self.assertEqual(updated_day("OOOO", "XXXX", 4), "OOOO")


class ScheduleHistoryTests(ScheduleBotTestCase):
    """The running bot saves the schedule and uses it in the report.

    The bot of these tests starts at 03:31, so it does not know the plan
    of the first eight half hours of that day.
    """

    def save_two_days(self, now: datetime) -> None:
        """Write a schedule that has the same plan for tomorrow."""

        data = response(now)
        days = data["12.1"]
        days["tomorrow"] |= {
            "status": "ScheduleApplies",
            "slots": days["today"]["slots"],
        }
        self.save(data, now)

    def run_job(self, now: datetime) -> dict[str, str]:
        """Run the job a minute after the last; return the saved days."""

        self.monotonic += 60.0
        with (
            patch.object(APP.time, "time", return_value=now.timestamp()),
            patch.object(APP.time, "monotonic", return_value=self.monotonic),
        ):
            self.monitor.maybe_save_schedule()
        return self.monitor.saved_schedules()

    def report(self, now: float) -> str:
        """Return the weekly report as it is at this moment."""

        with patch.object(APP.time, "time", return_value=now):
            return self.monitor.weekly_summary_text()

    def lose_connection(self, begin: str, end: str | None) -> None:
        """Save one lost connection of phase L1; no end means it goes on."""

        path = self.monitor.cfg.database_path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "INSERT INTO outages(started_at,ended_at,phase) "
                "VALUES(?,?,'L1')",
                (at(begin), end and at(end)),
            )

    def test_schedule_is_saved_also_while_the_power_is_off(self):
        """The outage itself must not stop the bot from saving it."""

        self.monitor.state.connectivity = "offline"
        self.assertEqual(self.run_job(BEFORE_OUTAGE), {"2026-11-08": SAVED})

    def test_late_start_does_not_invent_a_plan_for_the_past(self):
        """The first schedule comes at 16:10, in the middle of an outage."""

        now = DAY.replace(hour=16, minute=10)
        self.save(response(now), now)
        self.lose_connection("15:00", None)
        self.assertEqual(
            self.run_job(now), {"2026-11-08": "?" * 33 + MARKS[33:]}
        )
        self.assertNotIn("📋", self.report(at("16:20")))
        text = self.report(at("17:00"))
        self.assertIn("світла немає: 30хв 0с, з них без зв'язку 30хв 0с", text)
        self.assertNotIn("💡", text)
        self.assertIn("графіка не було: 167г 30хв, з них", text)
        self.assertIn("з них без зв'язку 1г 30хв", text)

    def test_restart_keeps_the_plan_that_was_known(self):
        """The bot is off from 03:32 to 10:10, the schedule is the same."""

        self.run_job(BEFORE_OUTAGE)
        now = DAY.replace(hour=10, minute=10)
        self.save(response(now), now)
        self.monitor = self.start_bot()
        self.assertEqual(self.run_job(now), {"2026-11-08": SAVED})

    def test_plan_of_tomorrow_is_saved_before_midnight(self):
        """So the first half hour of a day has a plan when it begins."""

        self.save_two_days(LATE_EVENING)
        saved = self.run_job(LATE_EVENING)
        self.assertEqual(saved["2026-11-09"], MARKS)
        midnight = DAY + timedelta(days=1, seconds=20)
        data = response(midnight)
        data["12.1"]["today"]["slots"] = [
            {"start": 0, "end": 1440, "type": "Definite"}
        ]
        self.save(data, midnight)
        saved = self.run_job(midnight)
        self.assertEqual(saved["2026-11-09"], "O" + "X" * 47)

    def test_changed_schedule_keeps_the_past(self):
        """At 05:10 the supplier cancels every outage of the day."""

        self.run_job(BEFORE_OUTAGE)
        now = DAY.replace(hour=5, minute=10)
        data = response(now)
        data["12.1"]["today"]["slots"] = [
            {"start": 0, "end": 1440, "type": "NotPlanned"}
        ]
        self.save(data, now)
        self.assertEqual(
            self.run_job(now), {"2026-11-08": "?" * 8 + "XXX" + "O" * 37}
        )

    def test_old_schedule_is_not_saved(self):
        """A file that was not updated for hours says nothing new."""

        self.save(response(BEFORE_OUTAGE), BEFORE_OUTAGE - timedelta(hours=3))
        self.assertEqual(self.run_job(BEFORE_OUTAGE), {})

    def test_each_schedule_group_has_its_own_days(self):
        """After a change of the group the old schedule does not count."""

        self.run_job(BEFORE_OUTAGE)
        data = response(BEFORE_OUTAGE)
        slots = [{"start": 0, "end": 1440, "type": "NotPlanned"}]
        today = data["12.1"]["today"] | {"slots": slots}
        data["10.2"] = data["12.1"] | {"today": today}
        self.save(data, BEFORE_OUTAGE)
        self.monitor = self.start_bot(yasno_group="10.2")
        self.assertEqual(self.monitor.saved_schedules(), {})
        self.assertEqual(
            self.run_job(BEFORE_OUTAGE), {"2026-11-08": "?" * 8 + "O" * 40}
        )
        self.monitor = self.start_bot()
        self.assertEqual(self.monitor.saved_schedules(), {"2026-11-08": SAVED})

    def test_only_the_days_of_one_report_are_kept(self):
        """The saved text does not grow with time."""

        for number in range(10):
            now = BEFORE_OUTAGE + timedelta(days=number)
            self.save_two_days(now)
            saved = self.run_job(now)
        self.assertEqual(
            list(saved), [f"2026-11-{day:02d}" for day in range(10, 19)]
        )

    def test_report_compares_the_schedule_with_the_facts(self):
        """The planned time, the time with power and the unknown time."""

        self.run_job(BEFORE_OUTAGE)
        self.lose_connection("03:50", "11:40")
        self.lose_connection("15:00", None)
        text = self.report(at("16:00"))
        self.assertIn("світла немає: 9г 0хв, з них без зв'язку 8г 30хв", text)
        self.assertIn("світло є: 3г 0хв, з них без зв'язку 10хв 0с", text)
        self.assertIn(
            "графіка не було: 156г 0хв, з них без зв'язку 10хв", text
        )

    def test_report_without_a_saved_schedule_is_unchanged(self):
        """There is nothing to compare with, so no lines are added."""

        self.lose_connection("03:50", "11:00")
        self.assertNotIn("📋", self.report(at("16:00")))

    def test_unknown_time_is_left_out_when_there_is_none(self):
        """After a full week every half hour has a plan."""

        for number in range(8):
            now = BEFORE_OUTAGE + timedelta(days=number)
            self.save_two_days(now)
            self.run_job(now)
        for language in LANGUAGES:
            self.monitor.language = language
            text = self.report((now + timedelta(hours=1)).timestamp())
            self.assertIn("🪫", text)
            self.assertIn("💡", text)
            self.assertNotIn("❔", text)


if __name__ == "__main__":
    unittest.main()
