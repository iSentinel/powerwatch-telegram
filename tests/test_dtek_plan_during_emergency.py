"""The schedule stays visible while YASNO reports emergency shutdowns."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from schedule_env import schedule_env
from test_app import APP, config
from test_qa_yasno_emergency_state import emergency_response
from test_yasno_handoff import fixture
from test_yasno_refresh import REFRESH
from test_yasno_widget_preview import settings

import schedule_preview
import yasno_handoff as HANDOFF
from outage_data_ua import plan_days
from outage_notice import planned_marks
from telegram_card_png import render_card_png
from telegram_channel_yasno import append_yasno_forecast
from telegram_widget_data import forecast_state
from yasno_cache import (
    atomic_write,
    build_cache,
    fetch_to_cache,
    read_dtek_plan,
    refresh_dtek_plan,
    stored_plan,
)

KYIV = ZoneInfo("Europe/Kyiv")
# DTEK hours for group 12.1 on 23.12.2026, as published by the mirror.
HOURS = ["first", "no", *["yes"] * 3, "second", *["no"] * 7]
HOURS += ["yes", "second", *["no"] * 9]
BARS = "XOXXOOOOOOOXXXXXXXXXXXXXXXOOOXXXXXXXXXXXXXXXXXXX"


def mirror(now: datetime) -> dict:
    """Build a mirror file that DTEK last changed many hours ago."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    hours = {str(i): code for i, code in enumerate(HOURS, 1)}
    return {
        "regionId": "kyiv",
        "lastUpdated": (now - timedelta(hours=9)).isoformat(),
        "lastUpdateStatus": {"status": "parsed", "ok": True, "code": 200},
        "meta": {"schemaVersion": "1.0.0"},
        "fact": {"data": {str(int(midnight.timestamp())): {"GPV12.1": hours}}},
    }


def plan_record(now: datetime, checked: datetime) -> dict:
    """Return the DTEK part of the saved file."""
    return {
        "group": "12.1",
        "retrieved_at": checked.isoformat(),
        "days": {now.date().isoformat(): BARS},
    }


class DtekPlanTests(unittest.TestCase):
    """Cover the whole path from the mirror to the card and the text."""

    def setUp(self):
        """Save an emergency answer together with a fresh DTEK plan."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.now = datetime.now(KYIV)
        self.path = Path(tmp.name) / "yasno.json"
        self.save(self.now)

    def save(self, captured: datetime, checked: datetime | None = None):
        """Write one YASNO emergency answer and one DTEK plan."""
        plan = plan_record(self.now, checked or self.now)
        data = emergency_response(captured)
        atomic_write(str(self.path), build_cache(data, captured, plan))

    def state(self) -> dict:
        """Build the state that the channel picture is drawn from."""
        monitor = APP.Monitor(config(telegram_language="uk"))
        monitor.state.success(221.0, 50.0, 1.0)
        env = settings("")
        env["YASNO_TRUSTED_CACHE_FILE"] = str(self.path)
        with schedule_env(monitor, env):
            return json.loads(
                schedule_preview.private_graphic_preview_state(monitor)
            )

    def test_mirror_hours_become_half_hour_marks(self):
        """An old but unchanged mirror still gives today's schedule."""
        days = plan_days(mirror(self.now), "kyiv", "12.1")
        self.assertEqual(days, {self.now.date().isoformat(): BARS})
        broken = mirror(self.now)
        broken["lastUpdateStatus"]["ok"] = False
        with self.assertRaises(ValueError):
            plan_days(broken, "kyiv", "12.1")

    def test_card_shows_schedule_and_emergency_together(self):
        """Neither the schedule nor the warning replaces the other."""
        state = self.state()
        self.assertEqual(state["b"], BARS)
        self.assertEqual(state["n"], "emergency")
        self.assertEqual(state["src"], "community")
        for style in ("v4", "v5"):
            with (
                self.subTest(style=style),
                patch.dict(os.environ, {"TELEGRAM_GRAPHIC_STYLE": style}),
            ):
                target = self.path.with_name(style + ".png")
                report = render_card_png(state, target)
                self.assertTrue(report["forecast_visible"])
                self.assertEqual(report["forecast_off_slots"], BARS.count("X"))

    def test_text_shows_schedule_and_emergency_together(self):
        """The text status names the emergency above the DTEK hours."""
        text = append_yasno_forecast("BASE", str(self.path), "12.1", "uk")
        self.assertIn("Аварійні відключення", text)
        self.assertIn("ДТЕК Київ · outage-data-ua", text)
        self.assertIn("05:30 - 13:00", text)

    def test_outdated_yasno_answer_leaves_schedule_visible(self):
        """An old emergency is not repeated, but the schedule remains."""
        self.save(self.now - timedelta(hours=3), self.now)
        state = self.state()
        self.assertEqual(state["b"], BARS)
        self.assertNotIn("n", state)
        text = append_yasno_forecast("BASE", str(self.path), "12.1", "uk")
        self.assertNotIn("Аварійні", text)
        self.assertIn("05:30 - 13:00", text)

    def test_unchecked_foreign_or_broken_plan_is_ignored(self):
        """A plan needs a recent check, the right group and 48 marks."""
        path = str(self.path)
        self.assertIsNone(read_dtek_plan(path, "1.1", self.now))
        tomorrow = self.now + timedelta(days=1)
        self.assertIsNone(read_dtek_plan(path, "12.1", tomorrow))
        self.save(self.now, self.now - timedelta(seconds=7201))
        self.assertIsNone(read_dtek_plan(path, "12.1", self.now))
        plan = plan_record(self.now, self.now)
        plan["days"] = {self.now.date().isoformat(): "X" * 47}
        data = emergency_response(self.now)
        atomic_write(path, build_cache(data, self.now, plan))
        self.assertIsNone(read_dtek_plan(path, "12.1", self.now))

    def test_old_plan_stays_visible_with_a_mark(self):
        """A plan for today is not hidden when its source stops answering."""
        self.save(self.now, self.now - timedelta(hours=3))
        state = self.state()
        self.assertEqual(state["b"], BARS)
        self.assertEqual(state["n"], "emergency")
        for style, drawing in (
            ("v4", "telegram_card_png.label"),
            ("v5", "telegram_card_v5.Painter.text"),
        ):
            with (
                self.subTest(style=style),
                patch.dict(os.environ, {"TELEGRAM_GRAPHIC_STYLE": style}),
                patch(drawing) as draw,
            ):
                target = self.path.with_name(style + ".png")
                report = render_card_png(state, target)
                self.assertTrue(report["forecast_visible"])
                drawn = str(draw.call_args_list).lower()
                self.assertIn("застарі", drawn)
        text = append_yasno_forecast("BASE", str(self.path), "12.1", "uk")
        self.assertIn("Графік застарів, перевірено", text)
        self.assertIn("05:30 - 13:00", text)

    def test_old_plan_sends_no_outage_warning(self):
        """Only a plan checked in the last two hours announces outages."""
        monitor = APP.Monitor(config(telegram_language="uk"))
        env = settings("")
        env["YASNO_TRUSTED_CACHE_FILE"] = str(self.path)
        for age, expected in ((1, BARS), (3, "")):
            self.save(self.now, self.now - timedelta(hours=age))
            with self.subTest(age=age), schedule_env(monitor, env):
                marks, emergency = planned_marks(monitor.cfg, self.now)
                self.assertEqual(marks, expected)
                self.assertTrue(emergency)

    def test_notice_with_slots_needs_the_dtek_source(self):
        """YASNO never sends slots with a notice, so refuse such a mix."""
        day = self.now.date().isoformat()
        stamp = self.now.timestamp()
        with self.assertRaises(ValueError):
            forecast_state(BARS, day, stamp, stamp, "yasno", "emergency")
        with self.assertRaises(ValueError):
            forecast_state(None, day, stamp, stamp, "community", "emergency")

    def test_new_yasno_answer_keeps_saved_plan(self):
        """A YASNO refresh must not drop the plan saved before it."""
        later = datetime.now(KYIV)
        answer = (emergency_response(later), later)
        with patch("yasno_cache.fetch_live", return_value=answer):
            fetch_to_cache(str(self.path), "12.1")
        self.assertEqual(
            stored_plan(str(self.path)), plan_record(self.now, self.now)
        )


class RefreshAndHandoffTests(unittest.TestCase):
    """One unavailable site must not stop the other schedule."""

    def run_once(self, path: Path, yasno: object, dtek: object) -> int:
        """Refresh from two fake sites and return the exit code."""
        with (
            patch("yasno_cache.fetch_live", side_effect=yasno),
            patch("yasno_cache.fetch_kyiv_snapshot", side_effect=dtek),
            patch(
                "svitlopulse.fetch_group", side_effect=OSError("site is down")
            ),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            return REFRESH.run_once(str(path), "12.1", 900)

    def test_each_site_may_fail_alone(self):
        """Only the loss of both sites is reported as a failure."""
        now = datetime.now(KYIV)
        down = OSError("site is down")
        yasno = [(emergency_response(now), now)]
        dtek = [(mirror(now), now)]
        for sites, code in (
            ((yasno, dtek), 0),
            ((down, dtek), 0),
            ((yasno, down), 0),
            ((down, down), 1),
        ):
            with (
                self.subTest(sites=sites),
                tempfile.TemporaryDirectory() as directory,
            ):
                source, _, _ = fixture(directory, age_s=1000)
                self.assertEqual(self.run_once(source, *sites), code)
                plan = read_dtek_plan(str(source), "12.1", datetime.now(KYIV))
                self.assertEqual(plan is not None, sites[1] is dtek)

    def refresh(self, path: Path, days: dict, checked: datetime) -> dict:
        """Save an answer of the mirror and return the saved record."""
        today = checked.date().isoformat()
        sources = dict.fromkeys(days, "outage-data-ua")
        with (
            patch("yasno_cache.datetime", wraps=datetime) as clock,
            patch(
                "yasno_cache.download_days", return_value=(days, sources)
            ) as download,
        ):
            clock.now.return_value = checked
            refresh_dtek_plan(str(path), "12.1")
        download.assert_called_once_with("12.1", today)
        return stored_plan(str(path))

    def test_answer_without_today_keeps_the_known_hours(self):
        """Hours that the source removed stay, with their old check time."""
        first = datetime(2026, 12, 30, 9, tzinfo=KYIV)
        today, yesterday = "2026-12-30", "2026-12-29"
        with tempfile.TemporaryDirectory() as directory:
            source, _, _ = fixture(directory, age_s=0)
            self.refresh(source, {yesterday: BARS, today: BARS}, first)
            # Two empty answers in a row must not make the hours look new.
            for hours in (1, 3):
                later = first + timedelta(hours=hours)
                saved = self.refresh(source, {}, later)
                self.assertEqual(saved["days"], {today: BARS})
            path = str(source)
            self.assertIsNone(read_dtek_plan(path, "12.1", later))
            plan = read_dtek_plan(path, "12.1", later, max_age_s=86400)
            self.assertEqual(plan.retrieved_at, first.timestamp())
            fresh = "O" * 48
            saved = self.refresh(source, {today: fresh}, later)
            self.assertEqual(
                (saved["days"], saved["kept"]), ({today: fresh}, {})
            )

    def test_text_names_the_backup_site(self):
        """The reader sees which site the hours came from."""
        now = datetime.now(KYIV)
        day = now.date().isoformat()
        with tempfile.TemporaryDirectory() as directory:
            source, _, _ = fixture(directory, age_s=7300)
            found = ({day: BARS}, {day: "SvitloPulse"})
            with patch("yasno_cache.download_days", return_value=found):
                message = REFRESH.refresh_plan(str(source), "12.1")
            text = append_yasno_forecast("BASE", str(source), "12.1", "uk")
        self.assertIn(f"{day}:SvitloPulse", message)
        self.assertIn("ДТЕК Київ · SvitloPulse", text)

    def test_handoff_passes_plan_when_yasno_answer_is_old(self):
        """The bot receives the DTEK plan during a long YASNO failure."""
        now = datetime.now(KYIV)
        with tempfile.TemporaryDirectory() as directory:
            source, target, gid = fixture(directory, age_s=7300)
            paths = (str(source), str(target), "12.1", gid, "install")
            with self.assertRaises(ValueError):
                HANDOFF.handoff(*paths)
            self.run_once(source, OSError("down"), [(mirror(now), now)])
            HANDOFF.handoff(*paths)
            plan = read_dtek_plan(str(target), "12.1", datetime.now(KYIV))
            self.assertEqual(plan.bars, BARS)


if __name__ == "__main__":
    unittest.main()
