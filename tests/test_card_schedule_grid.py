"""Tests for the hourly schedule grid of the picture card."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from PIL import ImageColor
from test_card_readability import CardTestCase, three_phase
from test_telegram_card_v5 import state

from telegram_card_v5 import (
    CARD_TEXT,
    PAST_COLORS,
    SCALE,
    SLOT_COLORS,
    Painter,
    hatch,
    hourly_tile,
    marker,
)

# The first tile of the grid: its left edge, top edge and half width.
LEFT, TOP, HALF = 64, 413, 65


def tile(bars: str, current: int = 0, dimmed: bool = False) -> Painter:
    """Draw the tile of midnight hour on an empty card."""

    painter = Painter()
    hourly_tile(painter, bars, 0, current, dimmed)
    return painter


def strip_color(painter: Painter, half: int, inside: int = 32) -> tuple:
    """Read the color of the strip that the hour label leaves free.

    The default point lies between the slanted lines of every state.
    """

    x = LEFT + half * HALF + inside
    return painter.image.getpixel((x * SCALE, (TOP + 30) * SCALE))


class ScheduleGridTests(CardTestCase):
    """The grid is readable without color vision and for each half-hour."""

    def lines_drawn(self, draw, *args) -> int:
        """Count the lines that one drawing function adds."""

        painter = Painter()
        with patch.object(painter, "line") as line:
            draw(painter, *args)
        return line.call_count

    def test_each_state_has_its_own_density_of_lines(self):
        """Power is plain, possible has few lines, outage has many."""

        for draw in (hatch, marker):
            counts = [
                self.lines_drawn(draw, LEFT, TOP, kind) for kind in "O?X"
            ]
            with self.subTest(draw=draw.__name__):
                self.assertEqual(counts[0], 0)
                self.assertGreater(counts[1], 0)
                self.assertGreater(counts[2], counts[1])

    def test_lines_stay_inside_their_half_hour(self):
        """The lines of one half never enter the neighbouring half."""

        for kind in "X?":
            painter = Painter()
            with patch.object(painter, "line") as line:
                hatch(painter, LEFT, TOP, kind)
            for call in line.call_args_list:
                (start, _), (end, _) = call.args[:2]
                with self.subTest(kind=kind, start=start):
                    self.assertGreaterEqual(start - 2, LEFT)
                    self.assertLessEqual(end + 2, LEFT + HALF)

    def test_change_in_the_middle_of_an_hour_is_not_covered(self):
        """Both colors meet under the hour label, not only at the edges."""

        painter = tile("OX" * 24)
        green = ImageColor.getrgb(SLOT_COLORS["O"])
        red = ImageColor.getrgb(SLOT_COLORS["X"])
        self.assertEqual(strip_color(painter, 0), green)
        self.assertEqual(strip_color(painter, 1), red)
        # Four pixels before the border the strip is still green.
        self.assertEqual(strip_color(painter, 0, HALF - 6), green)

    def test_dimmed_tile_uses_quiet_colors_for_the_future(self):
        """A schedule that may not apply does not look like a promise."""

        for kind in "OX?":
            with self.subTest(kind=kind):
                bright = strip_color(tile(kind * 48), 1)
                quiet = strip_color(tile(kind * 48, dimmed=True), 1)
                self.assertEqual(bright, ImageColor.getrgb(SLOT_COLORS[kind]))
                self.assertEqual(quiet, ImageColor.getrgb(PAST_COLORS[kind]))

    def test_only_an_emergency_dims_the_grid(self):
        """The card passes the emergency notice on to every tile."""

        for payload, expected in (
            (state(), {False}),
            (three_phase("uk"), {True}),
        ):
            with patch(
                "telegram_card_v5.hourly_tile", wraps=hourly_tile
            ) as draw:
                self.drawn(payload)
            self.assertEqual(draw.call_count, 24)
            dimmed = {bool(call.args[4]) for call in draw.call_args_list}
            self.assertEqual(dimmed, expected)

    def test_card_has_no_technical_names(self):
        """Subscribers see plain words, not a device or project name."""

        for language, labels in CARD_TEXT.items():
            texts = [call[2] for call in self.drawn(three_phase(language))]
            with self.subTest(language=language):
                self.assertIn(labels["meter"], texts)
                joined = " ".join(texts)
                self.assertIn(labels["source_dtek"], joined)
                self.assertNotIn("outage-data-ua", joined)
                self.assertNotIn("SHELLY", joined)


if __name__ == "__main__":
    unittest.main()
