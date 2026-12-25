"""Tests for text that stays readable when Telegram shrinks the card."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_telegram_card_v5 import NOW, state

from telegram_card_png import render_card_png
from telegram_card_v5 import (
    BACKGROUND,
    CARD_TEXT,
    SMALL_TEXT,
    Painter,
    plural_form,
)
from telegram_widget_data import local_day_start

# A day that changes state every half hour for a while: more than six
# periods, with all three kinds of slots.
BUSY_DAY = "XXOO??OOXXXXOOOO??XXOOOOXXXXOOOOXX??OOOOXXXXOOOO"
# Each phase tile is 288 px wide and keeps 16 px free on both sides.
TILE_TEXT_WIDTH = 288 - 2 * 16


def three_phase(language: str) -> dict:
    """Build a three-phase state with an emergency notice and a busy day."""

    payload = state()
    payload.update(
        l=language,
        b=BUSY_DAY,
        src="community",
        n="emergency",
        a=local_day_start(payload["d"]),
        u=int(payload["u"]),
        e=round(payload["e"]),
        limits=[190, 207, 253, 255],
        p={
            "L2": {"s": "online", "v": 199.4, "f": 50.0, "t": NOW - 4},
            "L3": {"s": "online", "v": 221.0, "t": NOW - 400},
        },
    )
    return payload


class CardTestCase(unittest.TestCase):
    """Render v5 cards into a disposable folder and record their text."""

    def setUp(self):
        """Render into a disposable folder with the v5 style selected."""

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.target = Path(tmp.name) / "card.png"
        env = patch.dict(os.environ, {"TELEGRAM_GRAPHIC_STYLE": "v5"})
        env.start()
        self.addCleanup(env.stop)

    def drawn(self, payload: dict) -> list[tuple]:
        """Render a card and return the arguments of every text drawn."""

        original = Painter.text
        with patch.object(
            Painter, "text", autospec=True, side_effect=original
        ) as writer:
            render_card_png(payload, self.target, now=NOW)
        return [call.args[1:] for call in writer.call_args_list]


class CardReadabilityTests(CardTestCase):
    """Check text sizes, wording and fit of the v5 card."""

    def sample_states(self, language: str) -> list[dict]:
        """Cover one phase, three phases, no meter and no schedule."""

        single = state()
        single["l"] = language
        offline = state(online=False)
        offline["l"] = language
        empty = state()
        empty.update(l=language, u=NOW - 7201)
        return [single, offline, empty, three_phase(language)]

    def test_no_text_is_smaller_than_the_readable_size(self):
        """Every piece of text is drawn at SMALL_TEXT or larger."""

        for language in CARD_TEXT:
            for number, payload in enumerate(self.sample_states(language)):
                with self.subTest(language=language, state=number):
                    sizes = [call[3] for call in self.drawn(payload)]
                    self.assertGreaterEqual(min(sizes), SMALL_TEXT)

    def test_word_form_follows_the_number(self):
        """Ukrainian and Russian use three forms, English uses two."""

        slavic = ("one", "few", "many")
        expected = {
            1: "one",
            2: "few",
            4: "few",
            5: "many",
            11: "many",
            12: "many",
            14: "many",
            21: "one",
            22: "few",
            25: "many",
            43: "few",
            111: "many",
        }
        for count, form in expected.items():
            with self.subTest(count=count):
                self.assertEqual(plural_form(count, slavic), form)
        english = ("one", "many")
        self.assertEqual(plural_form(1, english), "one")
        self.assertEqual(plural_form(2, english), "many")
        self.assertEqual(plural_form(21, english), "many")

    def test_more_periods_label_in_every_language(self):
        """Three hidden periods are named with the right word form."""

        expected = {
            "uk": "ЩЕ 3 ІНТЕРВАЛИ",
            "ru": "ЕЩЁ 3 ИНТЕРВАЛА",
            "en": "3 MORE PERIODS",
        }
        for language, label in expected.items():
            payload = state()
            # Eight three-hour periods: five are listed, three are hidden.
            payload.update(l=language, b=("X" * 6 + "O" * 6) * 4)
            with self.subTest(language=language):
                texts = [call[2] for call in self.drawn(payload)]
                self.assertIn(label, texts)

    def test_phase_tile_labels_fit_the_tile(self):
        """Every label a phase tile can show is narrower than the tile."""

        qualities = ("normal", "low", "high", "critical_low", "critical_high")
        for language, labels in CARD_TEXT.items():
            painter = Painter(language)
            wording = [
                labels.get("phase_" + key, labels[key])
                for key in (*qualities, "quality_unknown")
            ]
            wording += [labels[key] for key in ("offline", "stale", "unknown")]
            for label in wording:
                with self.subTest(language=language, label=label):
                    width = painter.measure(label, SMALL_TEXT, "semibold")
                    self.assertLessEqual(width, TILE_TEXT_WIDTH)

    def test_phase_tiles_use_the_short_wording(self):
        """Three phases show the short label, one phase shows the full one."""

        texts = [call[2] for call in self.drawn(three_phase("ru"))]
        self.assertIn("В норме", texts)
        self.assertNotIn("Напряжение в норме", texts)
        single = state()
        single.update(l="ru", limits=[190, 207, 253, 255])
        texts = [call[2] for call in self.drawn(single)]
        self.assertIn("Напряжение в норме", texts)

    def test_status_pill_does_not_reach_the_title(self):
        """The widest connection label leaves the title untouched."""

        for language, labels in CARD_TEXT.items():
            painter = Painter(language)
            title_end = 63 + painter.measure(labels["title"], 34, "semibold")
            for status in ("online", "offline", "stale", "unknown", "partial"):
                width = painter.measure(labels[status], SMALL_TEXT, "semibold")
                with self.subTest(language=language, status=status):
                    self.assertGreater(834 - width, title_end + 20)

    def test_emergency_warning_is_one_readable_banner(self):
        """The warning is drawn once, in dark text, inside the banner."""

        for language, labels in CARD_TEXT.items():
            calls = self.drawn(three_phase(language))
            banner = [
                call for call in calls if call[2] == labels["emergency_plan"]
            ]
            with self.subTest(language=language):
                self.assertEqual(len(banner), 1)
                x, _, label, size, color, weight = banner[0]
                self.assertEqual((size, color), (SMALL_TEXT, BACKGROUND))
                width = Painter(language).measure(label, size, weight)
                self.assertGreater(x, 64 + 10)
                self.assertLess(x + width, 898 - 10)

    def test_no_banner_without_an_emergency(self):
        """A normal day has neither the warning text nor its banner."""

        original = Painter.rect
        with patch.object(
            Painter, "rect", autospec=True, side_effect=original
        ) as drawing:
            texts = [call[2] for call in self.drawn(state())]
        boxes = [call.args[1] for call in drawing.call_args_list]
        self.assertNotIn(CARD_TEXT["uk"]["emergency_plan"], texts)
        self.assertNotIn((64, 708, 898, 744), boxes)


if __name__ == "__main__":
    unittest.main()
