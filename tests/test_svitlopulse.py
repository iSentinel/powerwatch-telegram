"""Check the backup source of the DTEK hours without any network calls."""

from __future__ import annotations

import copy
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import svitlopulse
import yasno_cache

NOW = datetime(2026, 12, 30, 12, tzinfo=ZoneInfo("Europe/Kyiv"))
TODAY, TOMORROW = "2026-12-30", "2026-12-31"
MARKS = "X" * 5 + "O" * 7 + "X" * 17 + "O" * 3 + "?" * 16


def period(start: str, end: str, kind: str = "off") -> dict:
    """Return one period in the form of the service."""
    return {"start": f"{start}+02:00", "end": f"{end}+02:00", "kind": kind}


def answer() -> dict:
    """Return an answer in the form seen on 30 December 2026."""
    return {
        "at": NOW.isoformat(),
        "group": {
            "key": "dtek-kem:12.1",
            "plan_status": "applies",
            "today": [
                period(f"{TODAY}T00:00:00", f"{TODAY}T02:30:00"),
                period(f"{TODAY}T06:00:00", f"{TODAY}T14:30:00"),
                period(f"{TODAY}T16:00:00", f"{TOMORROW}T00:00:00", "maybe"),
            ],
            "tomorrow": [],
        },
        "operator": {"id": "dtek-kem", "stale": False},
    }


class AnswerTests(unittest.TestCase):
    """Only a clear and fresh answer becomes a schedule."""

    def days(self, data: object) -> dict[str, str]:
        """Read the answer at the fixed time of these tests."""
        return svitlopulse.group_days(data, "12.1", NOW)

    def test_periods_become_half_hour_marks(self):
        """An empty tomorrow is unknown, not a day without outages."""
        data = answer()
        self.assertEqual(self.days(data), {TODAY: MARKS})
        data["group"]["tomorrow"] = [
            period(f"{TOMORROW}T00:00:00", f"{TOMORROW}T00:30:00")
        ]
        self.assertEqual(self.days(data)[TOMORROW], "X" + "O" * 47)

    def test_answers_that_must_not_be_used(self):
        """Refuse old, foreign, suspended and broken schedules."""
        old = (NOW - timedelta(minutes=11)).isoformat()
        bad_period = period(f"{TODAY}T01:10:00", f"{TODAY}T02:00:00")
        reverse = period(f"{TODAY}T03:00:00", f"{TODAY}T02:00:00")
        other_day = period("2026-12-29T01:00:00", "2026-12-29T02:00:00")
        unknown = period(f"{TODAY}T01:00:00", f"{TODAY}T02:00:00", "new")
        for part, key, value in (
            (None, "at", old),
            (None, "at", None),
            (None, "group", None),
            ("operator", "stale", True),
            ("group", "key", "dtek-kem:1.1"),
            ("group", "plan_status", "emergency"),
            ("group", "today", None),
            ("group", "today", [bad_period]),
            ("group", "today", [reverse]),
            ("group", "today", [other_day]),
            ("group", "today", [unknown]),
        ):
            data = copy.deepcopy(answer())
            (data[part] if part else data)[key] = value
            with self.subTest(key=key, value=value):
                self.assertRaises(ValueError, self.days, data)

    def test_group_cannot_change_the_address(self):
        """A wrong group is refused before any request."""
        with patch("urllib.request.build_opener") as opener:
            self.assertRaises(ValueError, svitlopulse.fetch_group, "../1.1")
        opener.assert_not_called()


class SourceOrderTests(unittest.TestCase):
    """The backup is asked only when the main site has no hours today."""

    def download(self, main: object, backup: object) -> tuple:
        """Return the result and how often the backup was asked."""
        with (
            patch("yasno_cache.main_source_days", side_effect=[main]),
            patch(
                "yasno_cache.backup_source_days", side_effect=[backup]
            ) as asked,
        ):
            result = yasno_cache.download_days("12.1", TODAY)
        return result, asked.call_count

    def test_order_and_names_of_the_sites(self):
        """The hours of the main site win and each day keeps its source."""
        down = OSError("site is down")
        first, second = "outage-data-ua", "SvitloPulse"
        hours, other = "X" * 48, "O" * 48
        both = (
            {TODAY: other, TOMORROW: hours},
            {TODAY: second, TOMORROW: first},
        )
        for main, backup, result, calls in (
            ({TODAY: hours}, down, ({TODAY: hours}, {TODAY: first}), 0),
            (down, {TODAY: other}, ({TODAY: other}, {TODAY: second}), 1),
            ({TOMORROW: hours}, {TODAY: other, TOMORROW: other}, both, 1),
            (
                {TOMORROW: hours},
                down,
                ({TOMORROW: hours}, {TOMORROW: first}),
                1,
            ),
        ):
            with self.subTest(main=main, backup=backup):
                self.assertEqual(self.download(main, backup), (result, calls))
        self.assertRaises(OSError, self.download, down, down)


if __name__ == "__main__":
    unittest.main()
