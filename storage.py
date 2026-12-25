"""Keep measurements, outages and settings in the SQLite database.

`Storage` creates and upgrades the database, saves new data and reads it
back. It opens the database through `writer_fence.py`, so nothing is
saved while an update of the bot has the database closed for writing.
"""

from __future__ import annotations

import math
import secrets
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from writer_fence import fenced_connect

SCHEMA_VERSION = 3
# Name of the saved time when a new status post after an outage became due.
RECOVERY_ROTATION_PENDING_KEY = "telegram_recovery_rotation_pending_at"
# Name of the saved mark of a status post that Telegram has not confirmed.
GRAPHIC_PUBLISH_PENDING_KEY = "telegram_graphic_publish_pending"
# The hourly rollup reads this many seconds of measurements per step.
# Small steps keep SQLite's temporary sort file far below the 16 MB
# /tmp of the container, even with one-second polling on three phases.
ROLLUP_CHUNK_SEC = 6 * 3600
SCHEMA_SQL = """
                CREATE TABLE IF NOT EXISTS measurements (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    voltage REAL NOT NULL,
                    frequency REAL NOT NULL,
                    phase TEXT NOT NULL DEFAULT 'L1'
                );
                CREATE INDEX IF NOT EXISTS idx_measurements_ts
                ON measurements(ts);
                CREATE INDEX IF NOT EXISTS idx_measurements_phase_ts
                ON measurements(phase, ts);
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS outages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at REAL NOT NULL,
                    ended_at REAL,
                    phase TEXT NOT NULL DEFAULT 'L1'
                );
                CREATE INDEX IF NOT EXISTS idx_outages_started
                ON outages(started_at);
                CREATE INDEX IF NOT EXISTS idx_outages_phase_started
                ON outages(phase, started_at);
                CREATE TABLE IF NOT EXISTS settings_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    user_id TEXT NOT NULL,
                    setting TEXT NOT NULL,
                    old_value TEXT,
                    new_value TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_settings_audit_ts
                ON settings_audit(ts);
                CREATE TABLE IF NOT EXISTS telegram_status_cleanup (
                    chat_id TEXT NOT NULL,
                    message_id INTEGER NOT NULL,
                    needs_unpin INTEGER NOT NULL,
                    retry_at REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY(chat_id, message_id)
                );
                CREATE TABLE IF NOT EXISTS hourly_aggregates (
                    phase TEXT NOT NULL,
                    hour_ts REAL NOT NULL,
                    samples INTEGER NOT NULL,
                    min_v REAL NOT NULL,
                    max_v REAL NOT NULL,
                    avg_v REAL NOT NULL,
                    PRIMARY KEY(phase, hour_ts)
                );
"""


class Storage:
    """SQLite storage for measurements and metadata."""

    def __init__(self, path: Path, timezone: str) -> None:
        """Initialize the database path and local timezone."""
        self.path = path
        self.zone = ZoneInfo(timezone)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def connect(self) -> sqlite3.Connection:
        """Open SQLite with WAL and a busy timeout."""

        db = fenced_connect(self.path, timeout=10)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA busy_timeout=5000")
        return db

    def existing_schema_version(self, db: sqlite3.Connection) -> int:
        """Return an existing schema version without mutating the database."""

        table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
        ).fetchone()
        if not table:
            return 0
        row = db.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
        return int(row[0]) if row else 0

    def migrate_phase_schema(
        self, db: sqlite3.Connection, current: int
    ) -> None:
        """Add phase columns to legacy v1/v2 tables before creating indexes."""

        if current not in {1, 2}:
            return
        measurement_cols = {
            row[1] for row in db.execute("PRAGMA table_info(measurements)")
        }
        if "phase" not in measurement_cols:
            db.execute(
                "ALTER TABLE measurements ADD COLUMN phase TEXT NOT NULL "
                "DEFAULT 'L1'"
            )
        has_outages = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='outages'"
        ).fetchone()
        if not has_outages:
            return
        outage_cols = {
            row[1] for row in db.execute("PRAGMA table_info(outages)")
        }
        if "phase" not in outage_cols:
            db.execute(
                "ALTER TABLE outages ADD COLUMN phase TEXT NOT NULL "
                "DEFAULT 'L1'"
            )

    def initialize(self) -> None:
        """Create or migrate the schema without downgrading future versions."""

        with closing(self.connect()) as db, db:
            current = self.existing_schema_version(db)
            if current > SCHEMA_VERSION:
                raise RuntimeError(
                    f"database schema {current} is newer than {SCHEMA_VERSION}"
                )
            self.migrate_phase_schema(db, current)
            db.executescript(SCHEMA_SQL)
            self.set_meta("schema_version", str(SCHEMA_VERSION), db)

    def add(
        self, ts: float, voltage: float, frequency: float, phase: str = "L1"
    ) -> None:
        """Insert one valid measurement."""

        with closing(self.connect()) as db, db:
            db.execute(
                "INSERT INTO measurements(ts, voltage, frequency, phase) "
                "VALUES(?,?,?,?)",
                (ts, voltage, frequency, phase),
            )

    def add_phases(
        self,
        ts: float,
        readings: dict[str, tuple[float, float, float]],
    ) -> None:
        """Commit one Pro3EM poll's available phases atomically."""

        if not readings:
            return
        if set(readings) - {"L1", "L2", "L3"}:
            raise ValueError("unsupported Pro3EM phase")
        rows = [
            (ts, sample[0], sample[1], phase)
            for phase, sample in readings.items()
        ]
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute(
                "SELECT phase, voltage, frequency FROM measurements "
                "WHERE ts=?",
                (ts,),
            ).fetchall()
            if old:
                expected = {(phase, v, f) for _, v, f, phase in rows}
                if len(old) != len(rows) or set(old) != expected:
                    raise ValueError("conflicting Pro3EM poll-cycle replay")
                return
            db.executemany(
                "INSERT INTO measurements(ts, voltage, frequency, phase) "
                "VALUES(?,?,?,?)",
                rows,
            )

    def set_meta(
        self,
        key: str,
        value: str,
        db: sqlite3.Connection | None = None,
    ) -> None:
        """Store one metadata value."""

        if db is not None:
            db.execute(
                """
                INSERT INTO meta(key,value) VALUES(?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """,
                (key, value),
            )
            return
        with closing(self.connect()) as conn, conn:
            self.set_meta(key, value, conn)

    def reserve_text_post(self) -> str | None:
        """Persist one exclusive intent before sending remote status text."""

        token = secrets.token_hex(16)
        taken = self.reserve_status_post(
            "telegram_legacy_text_confirm_pending", f"send:{token}"
        )
        return token if taken else None

    def reserve_status_post(self, key: str, value: str) -> bool:
        """Allow only one uncertain text or photo send at a time."""

        with closing(self.connect()) as db, db:
            cursor = db.execute(
                "INSERT INTO meta(key,value) "
                "SELECT ?,? WHERE NOT EXISTS ("
                "SELECT 1 FROM meta WHERE key IN (?,?))",
                (
                    key,
                    value,
                    "telegram_legacy_text_confirm_pending",
                    "telegram_graphic_publish_pending",
                ),
            )
            return cursor.rowcount == 1

    def bind_text_post(
        self,
        key: str,
        message_id: int,
        chat_id: str,
        pending_token: str | None = None,
        mark: tuple[str, str] | None = None,
    ) -> None:
        """Atomically commit text identity and clear its exact send intent."""

        intent = None
        if pending_token is not None:
            intent = (
                "telegram_legacy_text_confirm_pending",
                f"send:{pending_token}",
            )
        self.bind_status_post(key, message_id, chat_id, "text", intent, mark)

    def bind_status_post(
        self,
        key: str,
        message_id: int,
        chat_id: str,
        kind: str,
        intent: tuple[str, str] | None,
        mark: tuple[str, str] | None = None,
    ) -> None:
        """Commit the new identity, cleanup, and send receipt together.

        ``mark`` is one more name and value to save in the same step, for
        example what the new post shows. Either all is saved or nothing.
        """

        if key not in {"telegram_message_id", "telegram_status_message_id"}:
            raise ValueError("unsupported Telegram status key")
        if type(message_id) is not int or message_id <= 0:
            raise ValueError("invalid Telegram message ID")
        if not isinstance(chat_id, str) or not chat_id.strip():
            raise ValueError("invalid Telegram status destination")
        if kind not in {"text", "photo"}:
            raise ValueError("invalid status media kind")
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if intent is not None:
                pending_key, expected = intent
                if self.get_meta(pending_key, db) != expected:
                    raise ValueError("status send intent changed")
                self.queue_previous_status(db, key, message_id, chat_id)
                db.execute("DELETE FROM meta WHERE key=?", (pending_key,))
            self.set_meta(key, str(message_id), db)
            self.set_meta(
                "telegram_status_media_identity",
                f"{kind}:{chat_id}:{message_id}",
                db,
            )
            if mark is not None:
                self.set_meta(*mark, db)

    def queue_previous_status(
        self, db: sqlite3.Connection, key: str, new_id: int, chat_id: str
    ) -> None:
        """Record cleanup only for a previous post bound to this exact chat."""

        old_id = self.get_meta(key, db)
        if not old_id or not old_id.isascii() or not old_id.isdecimal():
            return
        old = int(old_id)
        if not 0 < old < new_id:
            return
        marker = self.get_meta("telegram_status_media_identity", db)
        if marker not in {
            f"text:{chat_id}:{old_id}",
            f"photo:{chat_id}:{old_id}",
        }:
            return
        pinned = self.get_meta("telegram_status_pinned_id", db) == old_id
        db.execute(
            "INSERT OR IGNORE INTO telegram_status_cleanup "
            "(chat_id,message_id,needs_unpin) VALUES(?,?,?)",
            (chat_id, old, int(pinned)),
        )
        if pinned:
            db.execute(
                "DELETE FROM meta WHERE key='telegram_status_pinned_id'"
            )

    def next_status_cleanup(
        self, chat_id: str, now: float, message_id: int | None
    ) -> tuple[int, int] | None:
        """Find one due cleanup for the configured chat."""

        with closing(self.connect()) as db:
            return db.execute(
                "SELECT message_id,needs_unpin FROM telegram_status_cleanup "
                "WHERE chat_id=? AND retry_at<=? "
                "AND (? IS NULL OR message_id=?) "
                "ORDER BY retry_at,message_id LIMIT 1",
                (chat_id, now, message_id, message_id),
            ).fetchone()

    def advance_status_cleanup(
        self, chat_id: str, message_id: int, step: str, retry_at: float = 0
    ) -> None:
        """Record completed unpin or delete, or delay a failed attempt."""

        with closing(self.connect()) as db, db:
            if step == "unpin":
                db.execute(
                    "UPDATE telegram_status_cleanup SET needs_unpin=0 "
                    "WHERE chat_id=? AND message_id=?",
                    (chat_id, message_id),
                )
            elif step == "delete":
                db.execute(
                    "DELETE FROM telegram_status_cleanup "
                    "WHERE chat_id=? AND message_id=?",
                    (chat_id, message_id),
                )
            else:
                db.execute(
                    "UPDATE telegram_status_cleanup SET retry_at=? "
                    "WHERE chat_id=? AND message_id=?",
                    (retry_at, chat_id, message_id),
                )

    def get_meta(
        self, key: str, db: sqlite3.Connection | None = None
    ) -> str | None:
        """Read metadata using the supplied transaction when available."""

        if db is None:
            with closing(self.connect()) as conn:
                return self.get_meta(key, conn)
        row = db.execute(
            "SELECT value FROM meta WHERE key=?", (key,)
        ).fetchone()
        return str(row[0]) if row else None

    def delete_meta(self, key: str) -> None:
        """Delete one metadata key."""

        with closing(self.connect()) as db, db:
            db.execute("DELETE FROM meta WHERE key=?", (key,))

    def release_status_post(self, key: str, value: str) -> bool:
        """Remove a send marker, but only if it still holds this value.

        The value check keeps a newer marker, written by another send,
        from being removed by mistake.
        """

        with closing(self.connect()) as db, db:
            cursor = db.execute(
                "DELETE FROM meta WHERE key=? AND value=?", (key, value)
            )
            return cursor.rowcount == 1

    def audit_setting(
        self,
        user_id: str,
        setting: str,
        old_value: str | None,
        new_value: str,
        db: sqlite3.Connection | None = None,
    ) -> None:
        """Append one admin change, optionally in its settings transaction."""

        if db is None:
            with closing(self.connect()) as conn, conn:
                self.audit_setting(
                    user_id, setting, old_value, new_value, conn
                )
            return
        db.execute(
            "INSERT INTO settings_audit("
            "ts,user_id,setting,old_value,new_value) VALUES(?,?,?,?,?)",
            (time.time(), user_id, setting, old_value, new_value),
        )

    def audit_recent(self, limit: int = 10) -> list[tuple]:
        """Return newest settings audit records."""

        with closing(self.connect()) as db, db:
            return db.execute(
                "SELECT ts,user_id,setting,old_value,new_value "
                "FROM settings_audit "
                "ORDER BY ts DESC LIMIT ?",
                (limit,),
            ).fetchall()

    def rollup_hourly(
        self,
        before: float | None = None,
        db: sqlite3.Connection | None = None,
        resume: bool = False,
    ) -> int:
        """Summarize closed hours in small steps and keep larger rollups.

        Each step reads at most ROLLUP_CHUNK_SEC of measurements, so
        SQLite never has to sort the whole table in its temporary folder.
        With resume=True the work starts at the newest stored summary
        instead of the oldest measurement.
        """

        if db is None:
            with closing(self.connect()) as conn, conn:
                return self.rollup_hourly(before, conn, resume)
        moment = time.time() if before is None else before
        cutoff = math.floor(moment / 3600) * 3600
        start = self.newest_rollup_hour(db, cutoff) if resume else 0.0
        changed = 0
        while True:
            hour = self.next_measured_hour(db, start, cutoff)
            if hour is None:
                return changed
            start = min(hour + ROLLUP_CHUNK_SEC, cutoff)
            changed += self.rollup_range(db, hour, start)

    @staticmethod
    def newest_rollup_hour(db: sqlite3.Connection, cutoff: float) -> float:
        """Return the newest summarized hour before cutoff, or zero."""

        row = db.execute(
            "SELECT MAX(hour_ts) FROM hourly_aggregates WHERE hour_ts<?",
            (cutoff,),
        ).fetchone()
        return 0.0 if row[0] is None else float(row[0])

    @staticmethod
    def next_measured_hour(
        db: sqlite3.Connection, start: float, cutoff: float
    ) -> float | None:
        """Return the hour of the first measurement in [start, cutoff)."""

        row = db.execute(
            "SELECT MIN(ts) FROM measurements WHERE ts>=? AND ts<?",
            (start, cutoff),
        ).fetchone()
        if row[0] is None:
            return None
        return math.floor(float(row[0]) / 3600) * 3600

    @staticmethod
    def rollup_range(db: sqlite3.Connection, start: float, end: float) -> int:
        """Summarize the measurements with start <= ts < end by hour."""

        cursor = db.execute(
            """
            INSERT INTO hourly_aggregates
                (phase,hour_ts,samples,min_v,max_v,avg_v)
            SELECT phase,CAST(ts/3600 AS INT)*3600,
                   COUNT(*),MIN(voltage),MAX(voltage),AVG(voltage)
            FROM measurements WHERE ts>=? AND ts<?
            GROUP BY phase,CAST(ts/3600 AS INT)
            ON CONFLICT(phase,hour_ts) DO UPDATE SET
                samples=excluded.samples, min_v=excluded.min_v,
                max_v=excluded.max_v, avg_v=excluded.avg_v
            WHERE excluded.samples >= hourly_aggregates.samples
            """,
            (start, end),
        )
        return int(cursor.rowcount)

    def database_maintenance(self) -> dict[str, object]:
        """Checkpoint WAL, optimize SQLite and vacuum only when worthwhile."""

        with closing(self.connect()) as db:
            db.execute("PRAGMA wal_checkpoint(PASSIVE)")
            db.execute("PRAGMA optimize")
            pages = int(db.execute("PRAGMA page_count").fetchone()[0])
            free = int(db.execute("PRAGMA freelist_count").fetchone()[0])
        ratio = free / pages if pages else 0.0
        vacuumed = False
        if ratio >= 0.25:
            with closing(self.connect()) as db:
                db.execute("VACUUM")
            vacuumed = True
        return {"pages": pages, "free_pages": free, "vacuumed": vacuumed}

    def day_stats(
        self, now: float, phase: str = "L1"
    ) -> dict[str, float | int | None]:
        """Return current-day voltage statistics."""

        current = datetime.fromtimestamp(now, self.zone)
        start = current.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        with closing(self.connect()) as db, db:
            row = db.execute(
                """
                SELECT COUNT(*), MIN(voltage), MAX(voltage), AVG(voltage)
                FROM measurements WHERE ts >= ? AND ts < ? AND phase=?
                """,
                (start.timestamp(), end.timestamp(), phase),
            ).fetchone()
        return {
            "count": int(row[0]),
            "min": row[1],
            "max": row[2],
            "avg": row[3],
        }

    def range_stats(
        self, start: float, end: float, phase: str = "L1"
    ) -> dict[str, float | int | None]:
        """Return voltage statistics for one exact time interval."""

        with closing(self.connect()) as db, db:
            row = db.execute(
                "SELECT COUNT(*),MIN(voltage),MAX(voltage),AVG(voltage) "
                "FROM measurements WHERE ts>=? AND ts<=? AND phase=?",
                (start, end, phase),
            ).fetchone()
        return {
            "count": int(row[0]),
            "min": row[1],
            "max": row[2],
            "avg": row[3],
        }

    def recent(
        self, limit: int = 12, phase: str = "L1"
    ) -> list[tuple[float, float, float]]:
        """Return recent measurements newest first."""

        with closing(self.connect()) as db, db:
            rows = db.execute(
                """
                SELECT ts, voltage, frequency FROM measurements
                WHERE phase=? ORDER BY ts DESC LIMIT ?
                """,
                (phase, limit),
            ).fetchall()
        return [(float(a), float(b), float(c)) for a, b, c in rows]

    def latest(self, phase: str = "L1") -> tuple[float, float, float] | None:
        """Return the newest valid measurement, if any."""

        rows = self.recent(1, phase)
        return rows[0] if rows else None

    def begin_outage(self, started_at: float, phase: str = "L1") -> bool:
        """Open one outage and return whether a new row was created."""

        with closing(self.connect()) as db, db:
            row = db.execute(
                "SELECT id FROM outages WHERE ended_at IS NULL AND phase=? "
                "ORDER BY started_at DESC LIMIT 1",
                (phase,),
            ).fetchone()
            if row:
                return False
            db.execute(
                "INSERT INTO outages(started_at, phase) VALUES(?,?)",
                (started_at, phase),
            )
            return True

    def open_outage_started(self, phase: str = "L1") -> float | None:
        """Return the start of the currently open outage."""

        with closing(self.connect()) as db, db:
            row = db.execute(
                "SELECT started_at FROM outages "
                "WHERE ended_at IS NULL AND phase=? "
                "ORDER BY started_at DESC LIMIT 1",
                (phase,),
            ).fetchone()
        return float(row[0]) if row else None

    def end_outage(self, ended_at: float, phase: str = "L1") -> float | None:
        """Close the current outage and return its duration."""

        with closing(self.connect()) as db, db:
            row = db.execute(
                "SELECT id, started_at FROM outages "
                "WHERE ended_at IS NULL AND phase=? "
                "ORDER BY started_at DESC LIMIT 1",
                (phase,),
            ).fetchone()
            if not row:
                return None
            db.execute(
                "UPDATE outages SET ended_at=? WHERE id=?",
                (ended_at, int(row[0])),
            )
        return max(0.0, ended_at - float(row[1]))

    def outage_total(self, phase: str = "L1") -> int:
        """Return the number of recorded outage events."""

        with closing(self.connect()) as db, db:
            row = db.execute(
                "SELECT COUNT(*) FROM outages WHERE phase=?", (phase,)
            ).fetchone()
        return int(row[0])

    def latest_closed_outage(
        self, phase: str = "L1"
    ) -> tuple[float, float] | None:
        """Return the start and end of the newest closed outage, if any."""

        with closing(self.connect()) as db, db:
            row = db.execute(
                "SELECT started_at, ended_at FROM outages "
                "WHERE ended_at IS NOT NULL AND phase=? "
                "ORDER BY ended_at DESC LIMIT 1",
                (phase,),
            ).fetchone()
        return (float(row[0]), float(row[1])) if row else None

    def latest_closed_outage_duration(self, phase: str = "L1") -> float | None:
        """Return the duration of the newest closed outage, if any."""

        outage = self.latest_closed_outage(phase)
        if outage is None:
            return None
        return max(0.0, outage[1] - outage[0])

    def outage_stats(
        self, now: float, phase: str = "L1"
    ) -> dict[str, float | int]:
        """Return outage count and overlap duration for the current day."""

        current = datetime.fromtimestamp(now, self.zone)
        start = current.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        with closing(self.connect()) as db, db:
            rows = db.execute(
                "SELECT started_at, ended_at FROM outages "
                "WHERE started_at <= ? AND COALESCE(ended_at, ?) > ? "
                "AND phase=?",
                (now, now, start.timestamp(), phase),
            ).fetchall()
        count = len(rows)
        duration = sum(
            max(
                0.0,
                min(
                    float(row[1]) if row[1] is not None else now,
                    now,
                    end.timestamp(),
                )
                - max(float(row[0]), start.timestamp()),
            )
            for row in rows
        )
        return {"count": count, "duration": duration}

    def prune(self, retention_days: int) -> int:
        """Archive and delete the same complete hours in one transaction."""

        cutoff = (time.time() - retention_days * 86400) // 3600 * 3600
        with closing(self.connect()) as db, db:
            self.rollup_hourly(cutoff, db)
            cursor = db.execute(
                "DELETE FROM measurements WHERE ts < ?", (cutoff,)
            )
            return int(cursor.rowcount)

    def integrity(self) -> str:
        """Run SQLite quick_check without writing to the database."""

        return database_integrity(self.path)


def database_integrity(path: Path) -> str:
    """Run SQLite quick_check through a read-only connection."""

    uri = f"{path.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as db:
        row = db.execute("PRAGMA quick_check").fetchone()
    return str(row[0])
