"""Check that repeated background job failures are counted and reported."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from test_app import APP, config

import health_server
from telegram_i18n import LANGUAGES

JOBS = (
    "maybe_send_connection_notices",
    "maybe_outage_notice",
    "maybe_republish_for_emergency",
    "maybe_save_schedule",
    "maybe_daily_summary",
    "maybe_weekly_private_reports",
    "maybe_database_maintenance",
    "maybe_warn_disk_space",
    "maybe_cleanup_status",
    "maybe_alert_stuck_publish",
)
DISK_FULL = "OperationalError: database or disk is full"


class PeriodicFailureAlertTests(unittest.TestCase):
    """Run the periodic jobs with a failing database job."""

    def setUp(self):
        """Create a monitor with two administrators and mocked jobs."""

        scope = tempfile.TemporaryDirectory()
        self.addCleanup(scope.cleanup)
        self.monitor = APP.Monitor(
            config(
                database_path=Path(scope.name) / "qa.sqlite3",
                telegram_admin_user_ids=(11, 22),
            )
        )
        for job in JOBS:
            setattr(self.monitor, job, Mock())
        self.monitor.telegram.enabled = True
        self.monitor.telegram.send = Mock(return_value=1)
        self.monitor.maybe_database_maintenance.side_effect = (
            sqlite3.OperationalError("database or disk is full")
        )

    def run_at(self, *moments: float) -> None:
        """Run all periodic jobs once at each monotonic moment."""

        for moment in moments:
            with (
                patch.object(APP.time, "monotonic", return_value=moment),
                patch.object(APP.logger, "warning"),
            ):
                self.monitor.run_periodic_tasks()

    def test_failures_are_counted_per_job(self):
        """Only the failing job gets a non-zero counter."""

        self.run_at(1000.0, 1300.0)
        self.assertEqual(self.monitor.periodic_failures["database"], 2)
        self.assertEqual(self.monitor.periodic_failures["daily_summary"], 0)

    def test_metrics_list_every_job(self):
        """The metrics page shows a counter for each job, also zero."""

        self.run_at(1000.0)
        lines = health_server.periodic_job_metrics(self.monitor)
        self.assertEqual(len(lines), len(JOBS))
        self.assertIn(
            'shelly_periodic_job_failures_total{job="database"} 1', lines
        )
        self.assertIn(
            'shelly_periodic_job_failures_total{job="status_cleanup"} 0',
            lines,
        )
        self.monitor.storage.initialize()
        self.assertIn(
            lines[0] + "\n", health_server.metrics_text(self.monitor)
        )

    def test_two_failures_send_nothing(self):
        """A short row of failures is only logged and counted."""

        self.run_at(1000.0, 1300.0)
        self.monitor.telegram.send.assert_not_called()

    def test_third_failure_alerts_each_admin_once(self):
        """Every administrator gets one private message with the cause."""

        self.run_at(1000.0, 1300.0, 1600.0, 1900.0, 2200.0)
        calls = self.monitor.telegram.send.call_args_list
        self.assertEqual([c.kwargs["chat_id"] for c in calls], ["11", "22"])
        text = calls[0].args[0]
        self.assertIn("database", text)
        self.assertIn(DISK_FULL, text)

    def test_quiet_hour_ends_the_row(self):
        """Failures far apart are separate rows and do not add up."""

        quiet = APP.PERIODIC_FAILURE_QUIET_SEC
        self.run_at(1000.0, 1300.0, 1300.0 + quiet + 1.0)
        self.monitor.telegram.send.assert_not_called()

    def test_new_row_after_quiet_hour_alerts_again(self):
        """A job that breaks again later is reported again."""

        later = 1600.0 + APP.PERIODIC_FAILURE_QUIET_SEC + 1.0
        self.run_at(1000.0, 1300.0, 1600.0)
        self.run_at(later, later + 300.0, later + 600.0)
        self.assertEqual(self.monitor.telegram.send.call_count, 4)

    def test_other_error_text_stays_out_of_the_alert(self):
        """A non-storage error is reported by its type only."""

        self.monitor.maybe_database_maintenance.side_effect = RuntimeError(
            "test-token-must-stay-private"
        )
        self.run_at(1000.0, 1300.0, 1600.0)
        text = self.monitor.telegram.send.call_args.args[0]
        self.assertIn("RuntimeError", text)
        self.assertNotIn("test-token-must-stay-private", text)

    def test_failed_delivery_does_not_stop_other_admins(self):
        """One unreachable administrator cannot block the second one."""

        self.monitor.telegram.send.side_effect = [RuntimeError("down"), 1]
        self.run_at(1000.0, 1300.0, 1600.0)
        self.assertEqual(self.monitor.telegram.send.call_count, 2)

    def test_disabled_telegram_sends_nothing(self):
        """Without Telegram the failures are still counted."""

        self.monitor.telegram.enabled = False
        self.run_at(1000.0, 1300.0, 1600.0)
        self.monitor.telegram.send.assert_not_called()
        self.assertEqual(self.monitor.periodic_failures["database"], 3)

    def test_alert_text_exists_in_every_language(self):
        """All three languages fill in the job name and the cause."""

        for language in LANGUAGES:
            text = APP.tr(
                language, "periodic_failure_alert", job="database", error="E"
            )
            self.assertIn("database", text)
            self.assertIn("E", text)


if __name__ == "__main__":
    unittest.main()
