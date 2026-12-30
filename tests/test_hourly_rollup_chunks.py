"""Check that the hourly rollup works in small steps and logs its errors."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from test_app import APP, config

from storage import ROLLUP_CHUNK_SEC

HOUR = 3600
DAY = 24 * HOUR


class ChunkedRollupTests(unittest.TestCase):
    """Compare the stepwise rollup with a plain one-pass summary."""

    def setUp(self):
        """Create an empty disposable database."""

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.storage = APP.Storage(Path(folder.name) / "rollup.db", "UTC")
        self.storage.initialize()

    def fill(self, start: int, end: int, step: int = 600) -> None:
        """Store one sample per step for two phases in [start, end)."""

        rows = [
            (stamp, 220.0 + (stamp // step) % 17 + offset, 50.0, phase)
            for stamp in range(start, end, step)
            for phase, offset in (("L1", 0.0), ("L2", 3.0))
        ]
        with closing(self.storage.connect()) as db, db:
            db.executemany(
                "INSERT INTO measurements(ts,voltage,frequency,phase) "
                "VALUES(?,?,?,?)",
                rows,
            )

    def aggregates(self) -> list[tuple]:
        """Read the stored hourly summaries."""

        with closing(self.storage.connect()) as db:
            return db.execute(
                "SELECT phase,hour_ts,samples,min_v,max_v,avg_v "
                "FROM hourly_aggregates ORDER BY phase,hour_ts"
            ).fetchall()

    def expected(self, cutoff: int) -> list[tuple]:
        """Summarize the raw table in one pass as the reference result."""

        with closing(self.storage.connect()) as db:
            return db.execute(
                "SELECT phase,CAST(ts/3600 AS INT)*3600,COUNT(*),"
                "MIN(voltage),MAX(voltage),AVG(voltage) "
                "FROM measurements WHERE ts<? "
                "GROUP BY phase,CAST(ts/3600 AS INT) ORDER BY 1,2",
                (cutoff,),
            ).fetchall()

    def ranges(self, before: int, resume: bool) -> list[tuple[int, int]]:
        """Run a rollup and return every (start, end) step it used."""

        real = APP.Storage.rollup_range
        seen: list[tuple[int, int]] = []

        def spy(db, start, end):
            seen.append((int(start), int(end)))
            return real(db, start, end)

        with patch.object(APP.Storage, "rollup_range", staticmethod(spy)):
            self.storage.rollup_hourly(before, resume=resume)
        return seen

    def test_stepwise_rollup_matches_one_pass_summary(self):
        """Many small steps give the same rows as one big query."""

        self.fill(HOUR, 3 * DAY + 1800)
        steps = self.ranges(3 * DAY + 1800, resume=False)
        self.assertGreater(len(steps), 1)
        self.assertEqual(self.aggregates(), self.expected(3 * DAY))

    def test_every_step_reads_a_bounded_time_range(self):
        """No step is wider than ROLLUP_CHUNK_SEC or passes the cutoff."""

        self.fill(HOUR, 3 * DAY)
        steps = self.ranges(3 * DAY, resume=False)
        self.assertEqual(steps[0][0], HOUR)
        self.assertEqual(steps[-1][1], 3 * DAY)
        for start, end in steps:
            self.assertLessEqual(end - start, ROLLUP_CHUNK_SEC)

    def test_open_hour_is_not_summarized(self):
        """The hour that contains the cutoff moment stays untouched."""

        self.fill(HOUR, 5 * HOUR)
        self.storage.rollup_hourly(4 * HOUR + 1200)
        hours = {row[1] for row in self.aggregates()}
        self.assertEqual(hours, {HOUR, 2 * HOUR, 3 * HOUR})

    def test_resume_starts_at_the_newest_summary(self):
        """The daily pass does not read hours summarized before."""

        self.fill(HOUR, 4 * DAY)
        self.storage.rollup_hourly(3 * DAY)
        steps = self.ranges(4 * DAY, resume=True)
        self.assertEqual(steps[0][0], 3 * DAY - HOUR)
        self.assertEqual(self.aggregates(), self.expected(4 * DAY))

    def test_resume_on_empty_summary_table_reads_everything(self):
        """A first daily pass still covers the oldest measurement."""

        self.fill(HOUR, DAY)
        steps = self.ranges(DAY, resume=True)
        self.assertEqual(steps[0][0], HOUR)
        self.assertEqual(self.aggregates(), self.expected(DAY))

    def test_long_gap_without_measurements_costs_no_steps(self):
        """An offline year is skipped instead of walked step by step."""

        self.fill(HOUR, 2 * HOUR)
        self.fill(400 * DAY, 400 * DAY + HOUR)
        steps = self.ranges(401 * DAY, resume=False)
        self.assertEqual(
            steps,
            [
                (HOUR, HOUR + ROLLUP_CHUNK_SEC),
                (400 * DAY, 400 * DAY + ROLLUP_CHUNK_SEC),
            ],
        )

    def test_empty_database_changes_nothing(self):
        """A rollup without measurements returns zero and stores no rows."""

        self.assertEqual(self.storage.rollup_hourly(DAY, resume=True), 0)
        self.assertEqual(self.aggregates(), [])

    def test_prune_archives_old_hours_missed_by_the_daily_pass(self):
        """Deleted hours are summarized even if newer summaries exist."""

        self.fill(HOUR, 3 * HOUR)
        self.fill(5 * HOUR, 6 * HOUR)
        with closing(self.storage.connect()) as db, db:
            APP.Storage.rollup_range(db, 5 * HOUR, 6 * HOUR)
        with patch.object(APP.time, "time", return_value=float(2 * DAY)):
            deleted = self.storage.prune(1)
        self.assertEqual(deleted, 36)
        hours = {row[1] for row in self.aggregates()}
        self.assertEqual(hours, {HOUR, 2 * HOUR, 5 * HOUR})


class PeriodicErrorTextTests(unittest.TestCase):
    """Check what a failed background job writes to the log."""

    def test_sqlite_error_text_is_reported(self):
        """The SQLite message is kept: it names the real cause."""

        error = sqlite3.OperationalError("database or disk is full")
        self.assertEqual(
            APP.periodic_error_text(error),
            "OperationalError: database or disk is full",
        )

    def test_writer_fence_code_is_reported(self):
        """Fence errors carry only a fixed code, so it is kept too."""

        error = APP.WriterFenceError("SVT_WRITER_LOCK_BUSY")
        self.assertEqual(
            APP.periodic_error_text(error),
            "WriterFenceError: SVT_WRITER_LOCK_BUSY",
        )

    def test_other_error_text_stays_private(self):
        """Network errors may quote secrets, so only the type is shown."""

        error = RuntimeError("test-token-must-stay-private")
        self.assertEqual(APP.periodic_error_text(error), "RuntimeError")

    def test_failed_database_job_logs_the_sqlite_message(self):
        """The periodic runner passes the storage message to the log."""

        scope = tempfile.TemporaryDirectory()
        self.addCleanup(scope.cleanup)
        monitor = APP.Monitor(
            config(database_path=Path(scope.name) / "qa.sqlite3")
        )
        for job in (
            "maybe_send_connection_notices",
            "maybe_daily_summary",
            "maybe_weekly_private_reports",
            "maybe_cleanup_status",
            "maybe_alert_stuck_publish",
        ):
            setattr(monitor, job, Mock())
        monitor.maybe_database_maintenance = Mock(
            side_effect=sqlite3.OperationalError("database or disk is full")
        )
        with patch.object(APP.logger, "warning") as warning:
            monitor.run_periodic_tasks()
        self.assertEqual(warning.call_count, 1)
        self.assertEqual(
            warning.call_args.args[1:],
            ("database", "OperationalError: database or disk is full"),
        )


if __name__ == "__main__":
    unittest.main()
