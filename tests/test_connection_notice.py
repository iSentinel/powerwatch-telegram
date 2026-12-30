"""Notices about the connection to the meter survive Telegram errors."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from test_app import APP, config

import connection_notice

TIMEOUT = requests.exceptions.ReadTimeout("no answer")
BAD_GATEWAY = {"ok": False, "error_code": 502, "description": "Bad Gateway"}
FORBIDDEN = {"ok": False, "error_code": 403, "description": "Forbidden"}
TOO_MANY = {
    "ok": False,
    "error_code": 429,
    "description": "Too Many Requests",
    "parameters": {"retry_after": 0},
}
SENT = {"ok": True, "result": {"message_id": 900}}


class FakeTelegram:
    """Answer the requests of the bot like the servers of Telegram."""

    def __init__(self) -> None:
        """Start as a working service."""
        self.alive = True
        self.send_answers: list[object] = []
        self.texts: list[str] = []

    def post(self, url: str, json: dict, timeout: float) -> Mock:
        """Handle one request; an exception is raised like a real one."""
        answer: object = SENT if self.alive else TIMEOUT
        if url.endswith("/sendMessage"):
            self.texts.append(json["text"])
            if self.send_answers:
                answer = self.send_answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return Mock(json=Mock(return_value=answer))


class ConnectionNoticeTests(unittest.TestCase):
    """Use the real Telegram client with a made-up service behind it."""

    def setUp(self) -> None:
        """Create a bot with its own database."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cfg = config(
            database_path=Path(folder.name) / "notice.sqlite3",
            telegram_token="token",
            telegram_chat_id="123",
            telegram_status_chat_id="-100123",
            availability_alerts_enabled=True,
            telegram_language="en",
        )
        self.service = FakeTelegram()
        self.monitor = self.start_bot()
        self.now = time.time()

    def start_bot(self) -> object:
        """Start the bot again with the same database."""
        monitor = APP.Monitor(self.cfg)
        monitor.storage.initialize()
        monitor.telegram.api_session = Mock(post=self.service.post)
        # test_app.py replaces this check for all tests; here it must be real.
        monitor.telegram.get_me = lambda: monitor.telegram.call("getMe", {})
        return monitor

    def retry(self, monitor: object | None = None) -> None:
        """Run the background job as if a minute has passed."""
        monitor = monitor or self.monitor
        monitor.next_connection_notice = 0.0
        monitor.maybe_send_connection_notices()

    def waiting(self, phase: str = "L1") -> str | None:
        """Return the saved notice of a phase."""
        return self.monitor.storage.get_meta(self.monitor.notice_key(phase))

    def test_working_telegram_gets_the_notice_once(self):
        """A delivered notice is short, not late and not repeated."""
        self.monitor.report_connection_lost("L1", self.now)
        self.retry()
        self.assertEqual(len(self.service.texts), 1)
        self.assertNotIn("late", self.service.texts[0])
        self.assertIsNone(self.waiting())

    def test_notice_waits_for_telegram_even_after_a_restart(self):
        """Nothing is lost during a long failure, and the time is named."""
        self.service.alive = False
        self.monitor.report_connection_lost("L1", self.now - 3600)
        for _ in range(10):
            self.retry()
        self.assertEqual(self.service.texts, [])
        self.service.alive = True
        self.retry(self.start_bot())
        self.assertEqual(len(self.service.texts), 1)
        self.assertIn("unreachable", self.service.texts[0])
        self.assertIn("This message is late", self.service.texts[0])
        self.assertIsNone(self.waiting())

    def test_retry_is_not_made_on_every_pass(self):
        """The main loop runs often, but Telegram is asked once a minute."""
        self.service.alive = False
        self.monitor.telegram.get_me = Mock(side_effect=RuntimeError("down"))
        self.monitor.report_connection_lost("L1", self.now)
        for _ in range(20):
            self.monitor.maybe_send_connection_notices()
        self.monitor.telegram.get_me.assert_called_once()

    def test_unclear_answers_are_repeated_a_few_times(self):
        """A failed send may have arrived, so repeats are limited."""
        for error in (TIMEOUT, BAD_GATEWAY):
            with self.subTest(error=error):
                self.service.texts.clear()
                self.service.send_answers = [error]
                self.monitor.report_connection_lost("L1", self.now)
                self.assertIsNotNone(self.waiting())
                self.retry()
                self.assertEqual(len(self.service.texts), 2)
                self.assertIsNone(self.waiting())
                self.service.texts.clear()
                self.service.send_answers = [error] * 10
                self.monitor.report_connection_lost("L1", self.now)
                for _ in range(10):
                    self.retry()
                self.assertEqual(
                    len(self.service.texts), connection_notice.MAX_SENDS
                )
                self.assertIsNone(self.waiting())
                self.service.send_answers = []

    def test_clear_refusal_is_repeated_until_it_works(self):
        """Telegram posted nothing, so waiting longer cannot repeat a post."""
        for error in (FORBIDDEN, TOO_MANY):
            with self.subTest(code=error["error_code"]):
                self.service.send_answers = [error] * 20
                self.monitor.report_connection_lost("L1", self.now)
                pause = self.monitor.next_connection_notice - time.monotonic()
                self.assertGreater(pause, connection_notice.RETRY_SECONDS)
                while self.service.send_answers:
                    self.retry()
                    self.assertIsNotNone(self.waiting())
                self.retry()
                self.assertIsNone(self.waiting())

    def test_return_replaces_an_unsent_loss(self):
        """The channel never reads "unreachable" about a working meter."""
        self.service.alive = False
        self.monitor.report_connection_lost("L1", self.now - 1200)
        self.monitor.report_connection_back("L1", self.now, 1200)
        self.service.alive = True
        self.retry()
        self.assertEqual(len(self.service.texts), 1)
        self.assertIn("connection restored", self.service.texts[0])

    def test_return_of_l1_is_left_to_the_status_post(self):
        """After a delivered loss only L2 and L3 announce their return."""
        for phase, count in (("L1", 1), ("L2", 2)):
            with self.subTest(phase=phase):
                self.service.texts.clear()
                self.monitor.report_connection_lost(phase, self.now)
                self.monitor.report_connection_back(phase, self.now, 60)
                self.assertEqual(len(self.service.texts), count)

    def test_old_or_unwanted_notices_are_thrown_away(self):
        """Neither a day-old notice nor one that was turned off is sent."""
        self.service.alive = False
        self.monitor.report_connection_lost("L1", self.now)
        self.monitor.availability_alerts_enabled = False
        self.service.alive = True
        self.retry()
        self.assertIsNone(self.waiting())
        self.monitor.availability_alerts_enabled = True
        old = {"at": self.now - 25 * 3600, "duration": None, "sends": 0}
        self.monitor.storage.set_meta(
            self.monitor.notice_key("L1"), json.dumps(old)
        )
        self.retry()
        self.assertIsNone(self.waiting())
        self.assertEqual(self.service.texts, [])

    def test_failed_telegram_does_not_stop_a_three_phase_bot(self):
        """A Telegram error on L2 or L3 must not end the main loop."""
        self.service.alive = False
        self.cfg = replace(self.cfg, shelly_meter_type="pro3em")
        self.monitor = self.start_bot()
        failed = APP.MeterReading(
            self.now, self.monitor.shelly, error=RuntimeError("no route")
        )
        for _ in range(self.cfg.offline_after_failures):
            self.monitor.readings.put(failed)
        self.monitor.process_readings()
        for phase in connection_notice.PHASES:
            self.assertIsNotNone(self.waiting(phase))

    def test_late_text_exists_in_every_language(self):
        """The event time is added in each language of the bot."""
        notice = {"at": self.now, "duration": 60.0}
        for language in ("ru", "uk", "en"):
            self.monitor.language = language
            with self.subTest(language=language):
                text = self.monitor.connection_notice_text("L2", notice, 600)
                self.assertIn("🕒", text)
                self.assertIn("L2", text)

    def test_background_job_is_connected(self):
        """The main loop runs the retry."""
        with patch.object(
            self.monitor, "maybe_send_connection_notices"
        ) as job:
            self.monitor.run_periodic_tasks()
        job.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
