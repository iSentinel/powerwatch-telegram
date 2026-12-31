"""Checks of the local web page `/dashboard`."""

from __future__ import annotations

import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_app import APP, config

import dashboard_page as page
import health_server
from storage import Storage
from telegram_i18n import tr

# 15 June 2026, 12:00 in Kyiv.
NOW = 1_781_514_000.0
VIEW = page.PageView("en", "Europe/Kyiv", NOW, 207.0, 253.0)


def panel(**values: object) -> page.PhasePanel:
    """Return a phase that works, with the given differences."""

    fields = {"label": "L1", "state": "online", "voltage": 230.5, "age": 4.0}
    return page.PhasePanel(**{**fields, **values})


def steps(*numbers: int, low: float = 229, high: float = 231):
    """Return chart points at the given ten-minute steps of the day."""

    start = NOW - page.DAY
    return [
        page.Point(start + number * page.STEP, low, 230, high)
        for number in numbers
    ]


class PageTests(unittest.TestCase):
    """The page must be honest, safe and work without other files."""

    def test_page_shows_the_values_of_a_phase(self) -> None:
        """Voltage, frequency and age are written out."""

        html = page.dashboard_html(VIEW, [panel(frequency=50.0)])
        for text in ("230.5", "50.00 Hz", "Connected", 'name="viewport"'):
            self.assertIn(text, html)

    def test_page_needs_no_scripts_and_no_other_files(self) -> None:
        """The page must work when only the home network is left."""

        html = page.dashboard_html(VIEW, [panel(points=steps(1, 2))])
        for text in ("<script", "src=", "href=", "url(", "http://", "@import"):
            self.assertNotIn(text, html)

    def test_unknown_value_is_a_dash_and_not_zero(self) -> None:
        """A phase without measurements has no numbers."""

        html = page.dashboard_html(
            VIEW, [panel(state="starting", voltage=None, age=None)]
        )
        self.assertIn('<p class="volts">— ', html)
        self.assertIn("No measurements yet", html)
        self.assertNotIn("<svg", html)

    def test_names_cannot_change_the_page(self) -> None:
        """A name is shown as text, an unknown state is not trusted."""

        html = page.dashboard_html(
            VIEW,
            [panel(label="<b>L</b>", state='"><i>', points=steps(1))],
        )
        self.assertNotIn("<b>", html)
        self.assertNotIn("<i>", html)
        self.assertIn("&lt;b&gt;L&lt;/b&gt;", html)

    def test_every_language_has_every_text(self) -> None:
        """No text may fall back to its key or to another language."""

        source = Path(page.__file__).read_text(encoding="utf-8")
        keys = {f"web_{key}" for key in re.findall(r'text\("(\w+)"', source)}
        keys |= {f"web_{state}" for state in page.STATES}
        values = {"stamp": "", "value": "", "age": "", "phase": ""}
        for key in keys - {"web_volt"}:
            texts = {tr(lang, key, **values) for lang in ("ru", "uk", "en")}
            self.assertNotIn(key, texts)
            self.assertGreater(len(texts), 1, key)


class ChartTests(unittest.TestCase):
    """The chart must not invent or hide measurements."""

    def test_missing_measurements_leave_a_gap(self) -> None:
        """A line must not cross the time without measurements."""

        runs = page.without_gaps(steps(1, 2, 5, 6))
        self.assertEqual([len(run) for run in runs], [2, 2])
        html = page.dashboard_html(VIEW, [panel(points=steps(1, 2, 5, 6))])
        self.assertEqual(html.count('class="average"'), 2)

    def test_axis_is_common_and_holds_every_value(self) -> None:
        """Phases can be compared, and a short drop stays visible."""

        bottom, top, step = page.voltage_axis(
            [panel(points=steps(1)), panel(points=steps(1, low=95.0))]
        )
        self.assertLessEqual(bottom, 95)
        self.assertGreaterEqual(top, 231)
        self.assertEqual((top - bottom) % step, 0)

    def test_steady_voltage_does_not_look_like_a_jump(self) -> None:
        """A change of less than one volt stays small on the chart."""

        points = steps(1, low=229.9, high=230.1)
        bottom, top, _ = page.voltage_axis([panel(points=points)])
        self.assertGreaterEqual(top - bottom, page.MIN_SPAN)

    def test_warning_limit_is_drawn_only_inside_the_chart(self) -> None:
        """The dashed line appears when the voltage comes close to it."""

        calm = page.dashboard_html(VIEW, [panel(points=steps(1))])
        low = page.dashboard_html(VIEW, [panel(points=steps(1, low=200.0))])
        self.assertNotIn('class="limit"', calm)
        self.assertEqual(low.count('class="limit"'), 1)

    def test_clock_marks_follow_a_time_change(self) -> None:
        """Hours stay 0, 6, 12, 18 on the day the clocks go back."""

        # 25 October 2026, 20:00 in Kyiv. That night has one more hour.
        view = page.PageView("en", "Europe/Kyiv", 1_792_951_200.0, 207, 253)
        marks = page.clock_marks(view)
        self.assertEqual({mark.hour % 6 for mark in marks}, {0})
        self.assertEqual({mark.minute for mark in marks}, {0})


class HistoryTests(unittest.TestCase):
    """The page reads the history of the bot."""

    def setUp(self) -> None:
        """Create a database for one test."""

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "page.sqlite3"
        self.storage = Storage(self.path, "Europe/Kyiv")
        self.storage.initialize()

    def test_points_cover_one_phase_and_one_day(self) -> None:
        """Older, future and foreign measurements are not on the chart."""

        for age, volts, phase in (
            (60, 228.0, "L1"),
            (61, 232.0, "L1"),
            (60, 111.0, "L2"),
            (page.DAY + 5, 112.0, "L1"),
            (-3600, 113.0, "L1"),
        ):
            self.storage.add(NOW - age, volts, 50.0, phase)
        points = page.voltage_points(self.path, "L1", NOW)
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0][1:], (228.0, 230.0, 232.0))

    def test_losses_show_how_long_they_lasted(self) -> None:
        """A finished loss has a length, a running one says so."""

        self.storage.begin_outage(NOW - 7200, "L1")
        self.storage.end_outage(NOW - 3600, "L1")
        self.storage.begin_outage(NOW - 60, "L1")
        history = page.read_history(self.path, "L1", NOW)
        html = page.dashboard_html(VIEW, [panel(**history)])
        self.assertIn("15.06 11:59 · ongoing", html)
        self.assertIn("15.06 10:00 · 1h", html)

    def test_broken_database_keeps_the_current_voltage(self) -> None:
        """The page says that the history is missing, not that it is empty."""

        monitor = APP.Monitor(
            config(database_path=self.path, telegram_language="en")
        )
        monitor.state.success(229.4, 50.0, 1.0)
        with patch.object(
            page, "connect_ro", side_effect=sqlite3.OperationalError("busy")
        ):
            html = health_server.dashboard_text(monitor)
        self.assertIn("229.4", html)
        self.assertIn("The history cannot be read right now.", html)
        self.assertNotIn("No connection losses", html)


if __name__ == "__main__":
    unittest.main()
