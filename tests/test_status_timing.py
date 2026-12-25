"""Check how soon the status is updated after a change on any phase."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from test_app import APP, config

import app_config
import status_publisher
from status_timing import PhaseStatus, status_interval

NORMAL = PhaseStatus("online", 230.0, "normal")


class StatusIntervalTests(unittest.TestCase):
    """The rules for one status, without a running bot."""

    def interval(self, now: PhaseStatus, steady: float = 60.0) -> float:
        """Return the interval when only L2 differs from the sent status."""

        sent = {"L1": NORMAL, "L2": NORMAL}
        return status_interval(sent, {"L1": NORMAL, "L2": now}, steady)

    def test_size_of_the_change_sets_the_interval(self):
        """5 V is fast, 2 V is medium, less keeps the usual interval."""

        cases = (
            (PhaseStatus("online", 235.0, "normal"), 10.0),
            (PhaseStatus("online", 225.0, "normal"), 10.0),
            (PhaseStatus("online", 234.9, "normal"), 15.0),
            (PhaseStatus("online", 228.0, "normal"), 15.0),
            (PhaseStatus("online", 231.9, "normal"), 60.0),
            (PhaseStatus("online", 230.5, "warning_high"), 10.0),
            (PhaseStatus("offline"), 10.0),
        )
        for now, expected in cases:
            with self.subTest(now=now):
                self.assertEqual(self.interval(now), expected)

    def test_unchanged_offline_phase_keeps_the_usual_interval(self):
        """A phase that stays lost does not hurry the updates."""

        lost = {"L1": PhaseStatus("offline")}
        self.assertEqual(status_interval(lost, lost, 60.0), 60.0)

    def test_fastest_phase_decides(self):
        """One big change is enough, small ones elsewhere do not slow it."""

        now = {
            "L1": PhaseStatus("online", 232.0, "normal"),
            "L2": PhaseStatus("online", 236.0, "normal"),
        }
        sent = {"L1": NORMAL, "L2": NORMAL}
        self.assertEqual(status_interval(sent, now, 60.0), 10.0)

    def test_new_phase_is_shown_soon(self):
        """A phase the sent status did not have counts as a change."""

        self.assertEqual(status_interval({}, {"L1": NORMAL}, 60.0), 10.0)

    def test_change_is_never_slower_than_the_usual_interval(self):
        """A usual interval of 5 seconds stays 5 seconds."""

        small = PhaseStatus("online", 232.0, "normal")
        self.assertEqual(self.interval(small, steady=5.0), 5.0)


class AdaptiveStatusTests(unittest.TestCase):
    """The running bot compares phases with the last sent status."""

    def setUp(self):
        """Create a three-phase bot that sent its status at second 100."""

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.monitor = APP.Monitor(
            config(
                shelly_meter_type="pro3em",
                database_path=Path(folder.name) / "status.sqlite3",
                telegram_adaptive_status_enabled=True,
                telegram_min_edit_interval=10.0,
                telegram_interval=60.0,
                poll_interval=10.0,
            )
        )
        self.monitor.telegram.enabled = True
        self.monitor.storage.get_meta = Mock(return_value=None)
        for phase in ("L1", "L2", "L3"):
            self.set_phase(phase, 230.0)
        self.send_status(100.0)

    def set_phase(self, phase, voltage, connectivity="online"):
        """Give one phase a fixed measurement."""

        state = self.monitor.phase_states[phase]
        state.voltage, state.connectivity = voltage, connectivity

    def send_status(self, now, delivered=True):
        """Run one status update at this second."""

        with (
            patch.object(APP.time, "monotonic", return_value=now),
            patch.object(
                status_publisher, "channel_status_text", return_value="text"
            ),
            patch.object(
                self.monitor, "upsert_status_message", return_value=delivered
            ) as upsert,
        ):
            self.monitor.update_status()
        return upsert.called

    def wait(self, now):
        """Return how long the main loop waits at this second."""

        with patch.object(APP.time, "monotonic", return_value=now):
            return self.monitor.loop_wait()

    def change_settings(self, **values):
        """Replace settings of the running bot."""

        self.monitor.cfg = APP.replace(self.monitor.cfg, **values)

    def test_every_phase_can_hurry_the_update(self):
        """A change of 5 V on L2 or L3 is sent after 10 seconds."""

        for start, phase in ((100.0, "L2"), (110.0, "L3")):
            with self.subTest(phase=phase):
                self.set_phase(phase, 235.0)
                self.assertFalse(self.send_status(start + 9.9))
                self.assertTrue(self.send_status(start + 10.0))

    def test_small_change_waits_for_the_usual_interval(self):
        """Less than 2 V is sent with the next regular update."""

        self.set_phase("L1", 231.9)
        self.assertFalse(self.send_status(159.9))
        self.assertTrue(self.send_status(160.0))

    def test_level_uses_the_limits_of_the_settings_menu(self):
        """A limit changed in Telegram counts, not only the one in .env."""

        self.monitor.warning_high = 231.0
        self.set_phase("L2", 231.5)
        self.assertTrue(self.send_status(110.0))

    def test_failed_update_keeps_the_comparison(self):
        """Only a delivered status becomes the new point of comparison."""

        self.set_phase("L2", 236.0)
        self.assertTrue(self.send_status(110.0, delivered=False))
        self.assertTrue(self.send_status(111.0))
        self.assertFalse(self.send_status(125.0))

    def test_shortest_gap_of_the_settings_is_kept(self):
        """TELEGRAM_MIN_EDIT_INTERVAL_SEC is stronger than 10 seconds."""

        self.change_settings(telegram_min_edit_interval=20.0)
        self.set_phase("L2", 236.0)
        self.assertEqual(self.wait(112.0), 8.0)
        self.assertFalse(self.send_status(119.9))
        self.assertTrue(self.send_status(120.0))

    def test_loop_wakes_up_when_the_status_is_due(self):
        """The wait ends at the due time, not at the next reading."""

        self.set_phase("L2", 236.0)
        self.assertEqual(self.wait(108.0), 2.0)
        self.assertEqual(self.wait(110.0), 10.0)
        self.set_phase("L2", 230.0)
        self.assertEqual(self.wait(108.0), 10.0)

    def test_first_status_is_sent_right_after_the_computer_starts(self):
        """The clock counts from the start of the computer, so it is low."""

        for adaptive in (True, False):
            with self.subTest(adaptive=adaptive):
                monitor = APP.Monitor(
                    config(telegram_adaptive_status_enabled=adaptive)
                )
                with patch.object(APP.time, "monotonic", return_value=5.0):
                    self.assertTrue(monitor.telegram_due(230.0, "online"))
                    self.assertGreater(monitor.loop_wait(), 0)

    def test_mode_is_off_by_default(self):
        """Without the setting L2 waits for the usual interval."""

        self.change_settings(telegram_adaptive_status_enabled=False)
        self.set_phase("L2", 240.0)
        self.assertFalse(self.send_status(130.0))
        self.assertEqual(self.wait(108.0), 10.0)
        self.assertFalse(config().telegram_adaptive_status_enabled)

    def test_setting_is_read_from_the_environment(self):
        """The variable turns the mode on and off."""

        for value, expected in (("true", True), ("false", False)):
            env = {"TELEGRAM_ADAPTIVE_STATUS_ENABLED": value}
            with self.subTest(value=value), patch.dict(os.environ, env):
                loaded = app_config.telegram_settings()
                self.assertIs(
                    loaded["telegram_adaptive_status_enabled"], expected
                )


if __name__ == "__main__":
    unittest.main()
