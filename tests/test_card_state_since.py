"""Tests for the start time of the connection state shown on the card."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

from test_app import APP, config
from test_card_readability import CardTestCase
from test_telegram_card_v5 import KYIV, NOW, state

import runtime_state
import schedule_preview
from telegram_card_v5 import CARD_TEXT, SMALL_TEXT, Painter
from telegram_widget_data import health_state, widget_public_data


def at(day: int, hour: int, minute: int) -> int:
    """Return a Kyiv time in November 2026 as whole seconds."""

    return int(datetime(2026, 11, day, hour, minute, tzinfo=KYIV).timestamp())


class RuntimeStateSinceTests(unittest.TestCase):
    """The bot remembers when the meter came back after an outage."""

    def test_unknown_until_an_outage_ends(self):
        """A first successful read after start does not set the time."""

        runtime = runtime_state.RuntimeState()
        runtime.success(230.0, 50.0, 10.0)
        self.assertIsNone(runtime.snapshot()["online_since"])

    def test_set_on_recovery_and_cleared_on_outage(self):
        """The time appears when an outage ends and goes when one starts."""

        runtime = runtime_state.RuntimeState()
        runtime.success(230.0, 50.0, 10.0)
        runtime.error("timeout")
        self.assertIsNone(runtime.snapshot()["online_since"])
        before = time.time()
        runtime.success(230.0, 50.0, 10.0)
        since = runtime.snapshot()["online_since"]
        self.assertGreaterEqual(since, before)
        runtime.error("timeout")
        self.assertIsNone(runtime.snapshot()["online_since"])

    def test_restored_open_outage_has_no_online_time(self):
        """An outage restored after a restart clears the online time."""

        runtime = runtime_state.RuntimeState()
        runtime.restore_online_since(100.0)
        runtime.restore_outage(200.0, 3)
        self.assertIsNone(runtime.snapshot()["online_since"])


class RestoredSinceTests(unittest.TestCase):
    """After a restart the time comes from the recorded outages."""

    def setUp(self):
        """Create a database with one closed outage that ended at 1000."""

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = config(database_path=Path(tmp.name) / "qa.sqlite3")
        storage = APP.Storage(self.cfg.database_path, self.cfg.timezone)
        storage.initialize()
        storage.begin_outage(900.0)
        storage.end_outage(1000.0)
        self.storage = storage

    def restored(self, sample_age: float | None) -> float | None:
        """Start a monitor whose newest stored sample has the given age."""

        if sample_age is not None:
            self.storage.add(time.time() - sample_age, 230.0, 50.0)
        return self.restored_snapshot()["online_since"]

    def restored_snapshot(self) -> dict:
        """Create a monitor and restore its first phase from the database."""

        monitor = APP.Monitor(self.cfg)
        monitor.restore_phase("L1")
        return monitor.state.snapshot()

    def test_short_pause_restores_the_end_of_the_last_outage(self):
        """A quick restart keeps the time known."""

        self.assertEqual(self.restored(30.0), 1000.0)

    def test_long_pause_leaves_the_time_unknown(self):
        """An outage may have been missed, so nothing is claimed."""

        age = APP.ONLINE_SINCE_MAX_PAUSE_SEC + 60
        self.assertIsNone(self.restored(age))

    def test_sample_from_the_future_leaves_the_time_unknown(self):
        """After the clock jumped back the stored times are not trusted."""

        for ahead in (1.0, 3600.0, 86400.0):
            with self.subTest(ahead=ahead):
                self.assertIsNone(self.restored(-ahead))

    def test_outage_end_after_the_newest_sample_is_not_trusted(self):
        """An outage cannot end after the last stored measurement."""

        now = time.time()
        self.storage.begin_outage(now - 120)
        self.storage.end_outage(now - 10)
        self.assertIsNone(self.restored(30.0))

    def test_outage_end_in_the_future_is_not_trusted(self):
        """An outage that ends later than now is never shown."""

        now = time.time()
        self.storage.begin_outage(now + 600)
        self.storage.end_outage(now + 900)
        self.assertIsNone(self.restored(30.0))
        self.assertIsNone(self.restored(-1200.0))

    def test_outage_end_equal_to_the_newest_sample_is_trusted(self):
        """The sample that ends an outage carries the same time as its end."""

        now = time.time()
        self.storage.begin_outage(now - 120)
        self.storage.end_outage(now - 30)
        self.storage.add(now - 30, 230.0, 50.0)
        self.assertEqual(self.restored(None), now - 30)

    def test_no_stored_sample_leaves_the_time_unknown(self):
        """Without any measurement the length of the pause is unknown."""

        self.assertIsNone(self.restored(None))

    def test_open_outage_leaves_the_online_time_unknown(self):
        """While an outage lasts only its own start is restored."""

        self.storage.begin_outage(2000.0)
        snap = self.restored_snapshot()
        self.assertIsNone(snap["online_since"])
        self.assertEqual(snap["offline_since"], 2000.0)

    def test_card_state_of_a_running_bot_carries_the_start(self):
        """The state built for the picture card includes the restored time."""

        self.storage.add(time.time() - 30, 230.0, 50.0)
        monitor = APP.Monitor(self.cfg)
        monitor.restore_phase("L1")
        monitor.state.success(230.0, 50.0, 10.0)
        card_state = json.loads(
            schedule_preview.private_graphic_preview_state(monitor)
        )
        self.assertEqual(card_state["s"], "online")
        self.assertEqual(card_state["c"], 1000)

    def test_latest_closed_outage_returns_start_and_end(self):
        """The newest closed outage is reported, an open one is ignored."""

        self.storage.begin_outage(2000.0)
        self.assertEqual(self.storage.latest_closed_outage(), (900.0, 1000.0))
        self.assertIsNone(self.storage.latest_closed_outage("L2"))


class WidgetStateSinceTests(unittest.TestCase):
    """The card state carries the start of the connection state."""

    def test_online_state_carries_its_start(self):
        """A connected meter reports when it came back."""

        health = {
            "connectivity": "online",
            "last_success": NOW - 5,
            "voltage": 221.4,
            "online_since": NOW - 3600.4,
        }
        self.assertEqual(health_state(health, NOW)["c"], int(NOW - 3600.4))

    def test_offline_state_carries_its_start(self):
        """A disconnected meter reports when the outage began."""

        health = {"connectivity": "offline", "offline_since": NOW - 900}
        expected = {"s": "offline", "c": int(NOW - 900)}
        self.assertEqual(health_state(health, NOW), expected)

    def test_unknown_or_invalid_start_is_left_out(self):
        """A missing, future or non-numeric start adds nothing."""

        for value in (None, NOW + 60, "yesterday", True, float("nan")):
            health = {"connectivity": "offline", "offline_since": value}
            with self.subTest(value=value):
                self.assertEqual(health_state(health, NOW), {"s": "offline"})

    def test_other_states_carry_no_start(self):
        """Starting, recovering and stale states say nothing about time."""

        health = {"connectivity": "recovering", "online_since": NOW - 60}
        self.assertEqual(health_state(health, NOW), {"s": "unknown"})
        stale = {
            "connectivity": "online",
            "last_success": NOW - 600,
            "online_since": NOW - 3600,
        }
        self.assertEqual(health_state(stale, NOW), {"s": "stale"})

    def test_three_phase_state_fits_the_size_limit(self):
        """Three starts and a full schedule stay inside the public limit."""

        health = {
            "connectivity": "online",
            "last_success": NOW - 5,
            "voltage": 221.4,
            "frequency": 50.0,
            "online_since": NOW - 3600,
        }
        payload = state()
        encoded = widget_public_data(
            health,
            group="12.1",
            bars=payload["b"],
            day=payload["d"],
            forecast_updated=NOW - 120,
            now=NOW,
            phases={"L2": dict(health), "L3": dict(health)},
            voltage_limits=(190.0, 207.0, 253.0, 255.0),
        )
        decoded = json.loads(encoded)
        self.assertEqual(decoded["c"], int(NOW - 3600))
        self.assertEqual(decoded["p"]["L3"]["c"], int(NOW - 3600))


class CardSinceTests(CardTestCase):
    """The status pill names the start of the state when it is known."""

    def pill(self, payload: dict) -> str:
        """Render a card and return the text of its status pill."""

        texts = [call[2] for call in self.drawn(payload)]
        names = [
            CARD_TEXT[payload["l"]][key]
            for key in ("online", "offline", "stale", "unknown", "partial")
        ]
        found = [text for text in texts if text.startswith(tuple(names))]
        return found[0]

    def test_same_day_start_shows_the_time(self):
        """A state that began today shows hours and minutes."""

        expected = {
            "uk": "НА ЗВ'ЯЗКУ  з 11:32",
            "ru": "НА СВЯЗИ  с 11:32",
            "en": "CONNECTED  since 11:32",
        }
        for language, text in expected.items():
            payload = state()
            payload.update(l=language, c=at(12, 11, 32))
            with self.subTest(language=language):
                self.assertEqual(self.pill(payload), text)

    def test_earlier_day_start_shows_the_date_too(self):
        """An outage that began yesterday shows the day and the month."""

        payload = state(online=False)
        payload["c"] = at(11, 23, 5)
        self.assertEqual(self.pill(payload), "НЕМАЄ ЗВ'ЯЗКУ  з 11.11 23:05")

    def test_unknown_or_invalid_start_shows_only_the_state(self):
        """Without a valid start the pill keeps its plain wording."""

        for value in (None, "soon", NOW + 3600, -5, True):
            payload = state()
            payload["c"] = value
            with self.subTest(value=value):
                self.assertEqual(self.pill(payload), "НА ЗВ'ЯЗКУ")

    def test_stale_reading_shows_no_start(self):
        """An old reading says nothing about how long the state lasts."""

        payload = state()
        payload.update(t=NOW - 61, c=at(12, 11, 32))
        self.assertEqual(self.pill(payload), "ЗАСТАРІЛІ ДАНІ")

    def three_phase(self, second: dict, third: dict) -> dict:
        """Build a three-phase state with the given other two phases."""

        payload = state()
        payload.update(c=at(12, 9, 0), p={"L2": second, "L3": third})
        return payload

    def test_shared_state_starts_when_the_last_phase_joined(self):
        """Three connected phases show the latest of their starts."""

        fresh = {"s": "online", "v": 230.0, "t": NOW - 3}
        payload = self.three_phase(
            {**fresh, "c": at(12, 11, 32)}, {**fresh, "c": at(12, 10, 15)}
        )
        self.assertEqual(self.pill(payload), "НА ЗВ'ЯЗКУ  з 11:32")

    def test_one_unknown_phase_start_hides_the_shared_start(self):
        """The shared start is not guessed from two phases out of three."""

        fresh = {"s": "online", "v": 230.0, "t": NOW - 3}
        payload = self.three_phase({**fresh, "c": at(12, 11, 32)}, fresh)
        self.assertEqual(self.pill(payload), "НА ЗВ'ЯЗКУ")

    def test_mixed_phases_show_no_start(self):
        """Different phase states have no common start."""

        fresh = {"s": "online", "v": 230.0, "t": NOW - 3, "c": at(12, 8, 0)}
        payload = self.three_phase(fresh, {"s": "offline", "c": at(12, 9, 0)})
        self.assertEqual(self.pill(payload), "ЧАСТКОВІ ДАНІ")

    def test_longest_pill_does_not_reach_the_title(self):
        """A state name with a date and a time still clears the title."""

        for language, labels in CARD_TEXT.items():
            painter = Painter(language)
            title_end = 63 + painter.measure(labels["title"], 34, "semibold")
            since = labels["since"].format(time="11.11 23:05")
            for status in ("online", "offline"):
                text = f"{labels[status]}  {since}"
                width = painter.measure(text, SMALL_TEXT, "semibold")
                with self.subTest(language=language, status=status):
                    self.assertGreater(834 - width, title_end + 20)


if __name__ == "__main__":
    unittest.main()
