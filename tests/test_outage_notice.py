"""Check the message that warns the channel before a planned outage."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from test_app import APP, config
from test_qa_yasno_emergency_state import emergency_response
from test_yasno_schedule import response

from outage_notice import next_outage
from telegram_client import TelegramSendRefused
from yasno_cache import atomic_write, build_cache

KYIV = ZoneInfo("Europe/Kyiv")
CHANNEL = "-100123"
OTHER_CHANNEL = "-100456"
# The test schedule plans outages for 04:00-11:30 and 14:30-22:00.
BEFORE_OUTAGE = datetime(2026, 11, 8, 3, 31, tzinfo=KYIV)
LATE_EVENING = datetime(2026, 11, 8, 23, 40, tzinfo=KYIV)
FIRST_HOUR_OFF = "XX" + "O" * 46


class NextOutageTests(unittest.TestCase):
    """The rule that finds the outage, without a running bot."""

    def found(self, marks: str, hour: int, minute: int) -> str | None:
        """Return the found outage as text at this time of the day."""

        now = datetime(2026, 11, 8, hour, minute, tzinfo=KYIV)
        outage = next_outage(marks, now)
        return outage and f"{outage.start:%d %H:%M}-{outage.end:%d %H:%M}"

    def test_outage_is_found_in_the_half_hour_before_it(self):
        """Not earlier, and not once it has begun."""

        marks = "O" * 28 + "XXX" + "O" * 17
        expected = "08 14:00-08 15:30"
        self.assertIsNone(self.found(marks, 13, 29))
        self.assertEqual(self.found(marks, 13, 30), expected)
        self.assertEqual(self.found(marks, 13, 59), expected)
        self.assertIsNone(self.found(marks, 14, 0))

    def test_possible_outage_is_not_announced(self):
        """Only planned outages count, a possible one may come before."""

        self.assertIsNone(self.found("O" * 28 + "?" * 20, 13, 40))
        marks = "O" * 26 + "??" + "XX" + "O" * 18
        self.assertEqual(self.found(marks, 13, 40), "08 14:00-08 15:00")

    def test_outage_goes_on_after_midnight(self):
        """The end is taken from the plan of tomorrow when it is known."""

        evening = "O" * 46 + "XX"
        self.assertEqual(self.found(evening, 22, 45), "08 23:00-09 00:00")
        both = evening + FIRST_HOUR_OFF
        self.assertEqual(self.found(both, 22, 45), "08 23:00-09 01:00")
        self.assertIsNone(self.found(both, 23, 45))

    def test_last_half_hour_needs_the_plan_of_tomorrow(self):
        """Without it nothing is known about the time after midnight."""

        self.assertIsNone(self.found("O" * 48, 23, 45))
        both = "O" * 48 + FIRST_HOUR_OFF
        self.assertEqual(self.found(both, 23, 45), "09 00:00-09 01:00")


class ScheduleBotTestCase(unittest.TestCase):
    """A bot with a saved schedule, for this file and for other tests."""

    def setUp(self):
        """Save a schedule and start a bot that shows it in the channel."""

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.cache = str(self.folder / "yasno.json")
        self.monotonic = 1000.0
        self.save(response(BEFORE_OUTAGE), BEFORE_OUTAGE)
        self.monitor = self.start_bot()

    def save(self, data: dict, now: datetime, plan: dict | None = None):
        """Write the schedule file as if it was downloaded just now."""

        atomic_write(self.cache, build_cache(data, now, plan))

    def start_bot(self, channel: str = CHANNEL, **settings):
        """Start a bot on the same database, with the meter connected."""

        values = {
            "database_path": self.folder / "voltage.sqlite3",
            "telegram_language": "uk",
            "yasno_trusted_cache_file": self.cache,
            "yasno_group": "12.1",
            "telegram_yasno_status_enabled": True,
        }
        monitor = APP.Monitor(config(**(values | settings)))
        monitor.storage.initialize()
        monitor.state.connectivity = "online"
        monitor.telegram.enabled = True
        monitor.telegram.status_chat_id = channel
        monitor.telegram.send = Mock(return_value=1)
        return monitor


class OutageNoticeTests(ScheduleBotTestCase):
    """The running bot reads a saved schedule and writes to the channel."""

    def check(self, now: datetime = BEFORE_OUTAGE, monitor=None):
        """Run one check a minute after the last; return sent messages."""

        monitor = monitor or self.monitor
        monitor.telegram.send.reset_mock()
        self.monotonic += 60.0
        with (
            patch.object(APP.time, "time", return_value=now.timestamp()),
            patch.object(APP.time, "monotonic", return_value=self.monotonic),
        ):
            monitor.maybe_outage_notice()
        return monitor.telegram.send.call_args_list

    def test_message_names_the_time_and_is_sent_once(self):
        """A restart does not repeat it, the next outage gets its own."""

        (call,) = self.check()
        self.assertEqual(call.kwargs, {"chat_id": CHANNEL})
        self.assertIn("о 04:00", call.args[0])
        self.assertIn("о 11:30", call.args[0])
        self.assertIn("12.1", call.args[0])
        self.assertNotIn("аварійні", call.args[0])
        self.assertEqual(self.check(), [])
        self.assertEqual(self.check(monitor=self.start_bot()), [])
        later = BEFORE_OUTAGE.replace(hour=14, minute=5)
        self.save(response(later), later)
        (call,) = self.check(later)
        self.assertIn("о 14:30", call.args[0])

    def test_schedule_is_read_at_most_once_a_minute(self):
        """The main loop runs more often than the schedule changes."""

        self.check()
        with (
            patch.object(APP.time, "monotonic", return_value=self.monotonic),
            patch("outage_notice.planned_marks") as read,
        ):
            self.monitor.maybe_outage_notice()
        read.assert_not_called()

    def test_refused_message_is_tried_again(self):
        """Telegram said no, so the channel does not have the message."""

        self.monitor.telegram.send.side_effect = TelegramSendRefused("429")
        with self.assertRaises(TelegramSendRefused):
            self.check()
        self.monitor.telegram.send.side_effect = None
        self.assertEqual(len(self.check()), 1)

    def test_message_without_an_answer_is_not_repeated(self):
        """It may be in the channel already."""

        self.monitor.telegram.send.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.check()
        self.monitor.telegram.send.side_effect = None
        self.assertEqual(self.check(), [])

    def test_each_channel_gets_its_own_message(self):
        """A new channel has not seen it, the old one is not told twice."""

        self.check()
        for channel, messages in (
            (OTHER_CHANNEL, 1),
            (OTHER_CHANNEL, 0),
            (CHANNEL, 0),
        ):
            with self.subTest(channel=channel, messages=messages):
                calls = self.check(monitor=self.start_bot(channel))
                self.assertEqual(len(calls), messages)
                for call in calls:
                    self.assertEqual(call.kwargs, {"chat_id": channel})

    def test_each_schedule_group_gets_its_own_message(self):
        """The outage of another group may start at the same time."""

        data = response(BEFORE_OUTAGE)
        data["10.2"] = data["12.1"]
        self.save(data, BEFORE_OUTAGE)
        self.check()
        for group, messages in (("10.2", 1), ("10.2", 0), ("12.1", 0)):
            with self.subTest(group=group, messages=messages):
                calls = self.check(monitor=self.start_bot(yasno_group=group))
                self.assertEqual(len(calls), messages)
                for call in calls:
                    self.assertIn(group, call.args[0])

    def test_unanswered_message_stays_blocked_after_other_settings(self):
        """Another channel and its refusal do not unblock the first one."""

        self.monitor.telegram.send.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.check()
        other = self.start_bot(OTHER_CHANNEL)
        other.telegram.send.side_effect = TelegramSendRefused("403")
        with self.assertRaises(TelegramSendRefused):
            self.check(monitor=other)
        self.assertEqual(self.check(monitor=self.start_bot()), [])
        other.telegram.send.side_effect = None
        self.assertEqual(len(self.check(monitor=other)), 1)

    def test_nothing_is_sent_when_it_makes_no_sense(self):
        """Power is off already, or the schedule is not for the channel."""

        self.monitor.state.connectivity = "offline"
        self.assertEqual(self.check(), [])
        for settings in (
            {"telegram_outage_notice_enabled": False},
            {"telegram_yasno_status_enabled": False},
            {"yasno_group": ""},
        ):
            with self.subTest(settings=settings):
                monitor = self.start_bot(**settings)
                self.assertEqual(self.check(monitor=monitor), [])

    def test_emergency_shutdowns_are_mentioned(self):
        """The plan of DTEK is announced, but it may not apply."""

        plan = {
            "group": "12.1",
            "retrieved_at": BEFORE_OUTAGE.isoformat(),
            "days": {"2026-11-08": "O" * 8 + "X" * 40},
        }
        self.save(emergency_response(BEFORE_OUTAGE), BEFORE_OUTAGE)
        self.assertEqual(self.check(), [])
        self.save(emergency_response(BEFORE_OUTAGE), BEFORE_OUTAGE, plan)
        (call,) = self.check()
        self.assertIn("о 04:00", call.args[0])
        self.assertIn("аварійні", call.args[0])

    def test_old_schedule_is_not_used(self):
        """A file that was not updated for hours says nothing."""

        self.save(response(BEFORE_OUTAGE), BEFORE_OUTAGE - timedelta(hours=3))
        self.assertEqual(self.check(), [])

    def test_outage_at_midnight_comes_from_the_plan_of_tomorrow(self):
        """YASNO publishes it in the same answer as the plan for today."""

        data = response(LATE_EVENING)
        self.save(data, LATE_EVENING)
        self.assertEqual(self.check(LATE_EVENING), [])
        data["12.1"]["tomorrow"]["status"] = "ScheduleApplies"
        data["12.1"]["tomorrow"]["slots"] = [
            {"start": 0, "end": 60, "type": "Definite"},
            {"start": 60, "end": 1440, "type": "NotPlanned"},
        ]
        self.save(data, LATE_EVENING)
        (call,) = self.check(LATE_EVENING)
        self.assertIn("о 00:00", call.args[0])
        self.assertIn("о 01:00", call.args[0])

    def test_midnight_outage_of_the_dtek_plan(self):
        """The plan of DTEK is used on days when YASNO has none."""

        data = response(LATE_EVENING)
        data["12.1"]["today"]["status"] = "WaitingForSchedule"
        plan = {
            "group": "12.1",
            "retrieved_at": LATE_EVENING.isoformat(),
            "days": {"2026-11-08": "O" * 48, "2026-11-09": FIRST_HOUR_OFF},
        }
        self.save(data, LATE_EVENING, plan)
        self.assertEqual(len(self.check(LATE_EVENING)), 1)

    def test_button_in_the_settings_turns_it_off(self):
        """The choice is saved and shown on the schedule page."""

        keyboard = str(self.monitor.settings_keyboard("schedule"))
        self.assertIn("set:schedule:outage_notice_toggle", keyboard)
        before = self.monitor.settings_page_text("schedule")
        self.monitor.update_setting("outage_notice_toggle", "7")
        self.assertNotEqual(
            before, self.monitor.settings_page_text("schedule")
        )
        self.assertEqual(self.check(), [])


if __name__ == "__main__":
    unittest.main()
