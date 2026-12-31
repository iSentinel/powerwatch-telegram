"""Administrators learn about a filling disk before the bot stops."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from test_app import APP, config

import disk_space

HOUR = 3600.0


class DiskSpaceTests(unittest.TestCase):
    """Run the check at chosen moments with chosen free space."""

    def setUp(self) -> None:
        """Create a bot with one administrator."""

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.monitor = APP.Monitor(
            config(
                database_path=Path(folder.name) / "disk.sqlite3",
                telegram_token="token",
                telegram_chat_id="123",
                telegram_admin_user_ids=(11,),
            )
        )
        self.monitor.telegram.send = Mock(return_value=1)

    def check(self, hour: float, free_mb: int) -> int:
        """Run the job once and return how many messages were sent so far."""

        usage = Mock(free=free_mb * disk_space.MEGABYTE)
        with (
            patch.object(
                disk_space.time, "monotonic", return_value=hour * HOUR
            ),
            patch.object(disk_space.shutil, "disk_usage", return_value=usage),
            patch.object(disk_space.logger, "warning"),
        ):
            self.monitor.maybe_warn_disk_space()
        return self.monitor.telegram.send.call_count

    def test_enough_space_is_silent(self):
        """The limit itself is still enough."""

        self.assertEqual(self.check(1, disk_space.LOW_SPACE_MB), 0)

    def test_low_space_is_reported_once_a_day(self):
        """The message is private and names the free space."""

        self.assertEqual(self.check(1, 1000), 0)
        self.assertEqual(self.check(2, 120), 1)
        call = self.monitor.telegram.send.call_args
        self.assertEqual(call.kwargs["chat_id"], "11")
        self.assertIn("120", call.args[0])
        self.assertEqual(self.check(10, 110), 1)
        self.assertEqual(self.check(26, 100), 2)

    def test_text_exists_in_every_language(self):
        """A missing translation would stop the message."""

        for number, language in enumerate(("ru", "uk", "en"), start=1):
            self.monitor.language = language
            self.assertEqual(self.check(number * 30, 5), number)

    def test_job_is_connected(self):
        """The main loop runs the check."""

        with patch.object(self.monitor, "maybe_warn_disk_space") as job:
            self.monitor.run_periodic_tasks()
        job.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
