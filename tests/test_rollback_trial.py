"""Check the start of an older release on a copy of the database."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from app_config import load_config
from scripts import rollback_trial
from storage import Storage

CONTAINER = "shelly-voltage-bot"
IMAGES = ("image@installed", "image@older")
IMAGE_ENVIRONMENT = ["PATH=/usr/bin", "LANG=C.UTF-8"]
BOT_ENVIRONMENT = [
    *IMAGE_ENVIRONMENT,
    "RETENTION_DAYS=30",
    "HEALTH_HOST=0.0.0.0",
    "NOTE=a=b",
    "SHELLY_PASSWORD=private",
    "TELEGRAM_BOT_TOKEN=private",
]


class RollbackTrialTests(unittest.TestCase):
    """Use real databases; only Docker is replaced by a function."""

    def setUp(self) -> None:
        """Create a database with rows of each kind.

        The bot keeps measurements for 30 days. The voltage 229 is older
        than that, the voltage 228 is one hour younger.
        """

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name) / "home"
        self.home.mkdir()
        self.database = Path(folder.name) / "voltage.sqlite3"
        Storage(self.database, "Europe/Kyiv").initialize()
        now = time.time()
        self.change(
            self.database,
            "INSERT INTO measurements(ts,voltage,frequency,phase) VALUES"
            f"({now - 60},230,50,'L1'),"
            f"({now - 30 * 86400 + 3600},228,50,'L1'),"
            f"({now - 30 * 86400 - 1},229,50,'L1');"
            "INSERT INTO hourly_aggregates VALUES"
            f"('L1',{now - 200_000},9,229,231,230),"
            f"('L1',{now - 7200},9,229,231,230),"
            f"('L1',{now - 3600},9,229,231,230);"
            f"INSERT INTO outages(started_at,ended_at) VALUES({now},{now});"
            "INSERT INTO settings_audit(ts,user_id,setting,new_value) "
            f"VALUES({now},'7','quiet','1');"
            "INSERT INTO meta VALUES('telegram_setting_quiet','1'),"
            "('last_poll','1');",
        )
        self.calls = []
        self.environment = BOT_ENVIRONMENT
        self.older_release = ""
        self.error = None
        patcher = patch.object(rollback_trial.shutil, "chown")
        self.chown = patcher.start()
        self.addCleanup(patcher.stop)

    def change(self, database: Path, commands: str) -> None:
        """Run SQL commands and save the result."""

        with closing(sqlite3.connect(database)) as db, db:
            db.executescript(commands)

    def run_command(self, *args: str, **_options) -> str:
        """Answer like Docker; the older release runs `older_release`."""

        self.calls.append(args)
        if args[:3] == ("docker", "image", "inspect"):
            return json.dumps(IMAGE_ENVIRONMENT)
        if args[:2] == ("docker", "inspect"):
            return json.dumps(self.environment)
        if args[:2] == ("docker", "run"):
            settings = Path(args[args.index("--env-file") + 1])
            self.settings = settings.read_text().splitlines()
            data = args[args.index("--volume") + 1].partition(":")[0]
            self.change(Path(data) / "voltage.sqlite3", self.older_release)
            if self.error:
                raise self.error
        return ""

    def start(self) -> None:
        """Start the trial; the live database must never change."""

        before = self.database.read_bytes()
        try:
            rollback_trial.start_on_copy(
                self.run_command, self.database, CONTAINER, IMAGES, self.home
            )
        finally:
            self.assertEqual(self.database.read_bytes(), before)
            self.assertEqual(os.listdir(self.home), [])

    def test_older_release_gets_a_copy_without_network(self):
        """It has neither the network nor more rights than the bot."""

        self.start()
        command = self.calls[-1]
        self.assertEqual(command[:2], ("docker", "run"))
        for option in (
            "--rm",
            "--read-only",
            "--network none",
            "--cap-drop ALL",
            "--security-opt no-new-privileges:true",
        ):
            self.assertIn(option, " ".join(command))
        self.assertNotIn(str(self.database.parent) + ":", " ".join(command))
        self.assertIn("image@older", command)
        self.assertEqual(self.chown.call_count, 2)

    def test_settings_come_from_the_running_bot_without_passwords(self):
        """Values of the image, passwords and tokens are left out."""

        self.start()
        self.assertIn("RETENTION_DAYS=30", self.settings)
        self.assertIn("NOTE=a=b", self.settings)
        self.assertIn("HEALTH_HOST=127.0.0.1", self.settings)
        self.assertIn("TELEGRAM_BOT_TOKEN=0:rollback-trial", self.settings)
        text = "\n".join(self.settings)
        for absent in ("private", "SHELLY_PASSWORD", "0.0.0.0", "PATH=/usr"):
            self.assertNotIn(absent, text)

    def test_normal_work_of_the_older_release_is_accepted(self):
        """It adds rows, removes old ones and updates the newest hour."""

        self.older_release = (
            "DELETE FROM measurements WHERE voltage=229;"
            "INSERT INTO measurements(ts,voltage,frequency,phase) VALUES"
            "(1,231,50,'L1');"
            "UPDATE hourly_aggregates SET samples=10 "
            "WHERE hour_ts=(SELECT MAX(hour_ts) FROM hourly_aggregates);"
            "INSERT INTO outages(started_at) VALUES(5);"
            "UPDATE meta SET value='2' WHERE key='last_poll';"
        )
        self.start()

    def test_lost_history_is_refused(self):
        """Each kind of saved history is checked."""

        for table, lost, command in (
            ("measurements", 2, "DELETE FROM measurements"),
            ("hourly_aggregates", 2, "DELETE FROM hourly_aggregates"),
            ("outages", 1, "UPDATE outages SET ended_at=NULL"),
            ("settings_audit", 1, "DELETE FROM settings_audit"),
            (
                "meta",
                1,
                "UPDATE meta SET value='0' WHERE key='telegram_setting_quiet'",
            ),
        ):
            with self.subTest(table=table):
                self.assert_refused(command, f"{lost} rows of {table}")

    def assert_refused(self, command: str, message: str) -> None:
        """The older release runs this SQL command and is not accepted."""

        self.older_release = command + ";"
        with self.assertRaisesRegex(ValueError, message):
            self.start()

    def test_measurements_are_protected_for_the_set_number_of_days(self):
        """An older release may not delete them earlier than the bot."""

        delete_old = "DELETE FROM measurements WHERE voltage=228"
        self.assert_refused(delete_old, "1 rows of measurements")
        self.environment = [*BOT_ENVIRONMENT, "RETENTION_DAYS=29"]
        self.start()

    def test_days_that_are_not_set_mean_the_default_of_the_bot(self):
        """Then even the row that is older than 30 days is protected."""

        self.environment = [
            item for item in BOT_ENVIRONMENT if "RETENTION" not in item
        ]
        self.assert_refused("DELETE FROM measurements", "3 rows of measure")
        meter = {"SHELLY_HOST": "192.0.2.10"}
        with patch.dict(os.environ, meter, clear=True):
            self.assertEqual(
                rollback_trial.DEFAULT_RETENTION_DAYS,
                load_config().retention_days,
            )

    def test_only_the_newest_hourly_value_may_change(self):
        """The hour before it is complete and must stay."""

        self.assert_refused(
            "UPDATE hourly_aggregates SET samples=10 WHERE hour_ts>"
            "(SELECT MAX(hour_ts) FROM hourly_aggregates)-7200",
            "1 rows of hourly_aggregates",
        )

    def test_failed_start_is_explained(self):
        """An error of Docker or of the older release stops the rollback."""

        self.error = ValueError("command failed: docker (1)")
        with self.assertRaisesRegex(ValueError, "does not work with a copy"):
            self.start()


if __name__ == "__main__":
    unittest.main()
