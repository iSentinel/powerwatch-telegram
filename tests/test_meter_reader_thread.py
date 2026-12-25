"""Tests for reading the meter apart from the main loop.

The meter is read in its own thread and the answers wait in a queue, so
a slow Telegram answer in the main loop must not lose measurements or
shift their time.
"""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_app import APP, config

import health_server

SAMPLE = (230.0, 50.0, 5.0)


def make_monitor(folder: str, **overrides) -> APP.Monitor:
    """Create a monitor with an empty database and without Telegram."""

    settings = {
        "database_path": Path(folder) / "reader.sqlite3",
        "offline_after_failures": 3,
        "recovery_after_successes": 1,
        "telegram_token": "",
        "telegram_chat_id": "",
    }
    settings.update(overrides)
    monitor = APP.Monitor(config(**settings))
    monitor.storage.initialize()
    return monitor


class CountingMeter:
    """A meter stand-in that counts reads and never uses the network."""

    def __init__(self, wanted: int = 1, first_delay: float = 0.0) -> None:
        """Remember after how many reads to raise the ``enough`` flag.

        ``first_delay`` makes the first read slow, like a real meter.
        """
        self.reads = 0
        self.wanted = wanted
        self.first_delay = first_delay
        self.enough = threading.Event()

    def read(self) -> tuple[float, float, float]:
        """Return a new voltage on every read: 231, 232, 233 and so on."""

        if self.reads == 0:
            time.sleep(self.first_delay)
        self.reads += 1
        if self.reads >= self.wanted:
            self.enough.set()
        return (230.0 + self.reads, 50.0, 1.0)


class MonitorTestCase(unittest.TestCase):
    """Shared preparation: a monitor on a temporary database."""

    overrides: dict[str, object] = {}

    def setUp(self):
        """Create the monitor and remove its folder after the test."""

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.monitor = make_monitor(folder.name, **self.overrides)
        self.base = time.time()

    def reading(self, seconds_ago: float, values=None, error=None):
        """Build an answer of the current client read some time ago."""

        return APP.MeterReading(
            self.base - seconds_ago, self.monitor.shelly, values, error
        )

    def good(self, seconds_ago: float):
        """Build a successful single-phase answer."""

        return self.reading(seconds_ago, {"L1": SAMPLE})

    def failed(self, seconds_ago: float):
        """Build the answer of a read that could not reach the meter."""

        return self.reading(seconds_ago, error=OSError("no route"))

    def queue(self, *readings) -> None:
        """Put answers into the queue the way the reader thread does."""

        with patch.object(APP.logger, "warning"):
            for reading in readings:
                self.monitor.queue_reading(reading)

    def process(self) -> None:
        """Handle the waiting answers without noisy outage log lines."""

        with patch.object(APP.logger, "warning"):
            self.monitor.process_readings()


class QueuedReadingTests(MonitorTestCase):
    """Answers that waited in the queue keep the time of their read."""

    def test_waiting_answers_are_stored_with_the_time_of_the_read(self):
        """Three answers that waited a minute keep their own times."""

        self.queue(self.good(60), self.good(50), self.good(40))
        self.process()
        stored = [row[0] for row in self.monitor.storage.recent(10)]
        expected = [self.base - 40, self.base - 50, self.base - 60]
        self.assertEqual(stored, expected)
        last = self.monitor.state.snapshot()["last_success"]
        self.assertEqual(last, self.base - 40)
        self.assertTrue(self.monitor.readings.empty())

    def test_outage_and_recovery_use_the_time_of_the_read(self):
        """An outage found in waiting answers starts and ends on time."""

        self.queue(self.good(100))
        self.queue(self.failed(90), self.failed(80), self.failed(70))
        self.process()
        snap = self.monitor.state.snapshot()
        self.assertEqual(snap["connectivity"], "offline")
        self.assertEqual(snap["offline_since"], self.base - 70)
        started = self.monitor.storage.open_outage_started("L1")
        self.assertEqual(started, self.base - 70)
        self.queue(self.good(30))
        self.process()
        snap = self.monitor.state.snapshot()
        self.assertEqual(snap["online_since"], self.base - 30)
        closed = self.monitor.storage.latest_closed_outage("L1")
        self.assertEqual(closed, (self.base - 70, self.base - 30))

    def test_answer_of_a_replaced_meter_client_is_ignored(self):
        """An answer read before the meter model changed is not stored."""

        old_answer = self.good(5)
        self.monitor.reconfigure_meter_type("pro3em")
        self.assertFalse(self.monitor.apply_reading(old_answer))
        self.assertIsNone(self.monitor.storage.latest("L1"))
        state = self.monitor.state.snapshot()["connectivity"]
        self.assertEqual(state, "starting")

    def test_answer_does_not_survive_a_switch_there_and_back(self):
        """The same model chosen again is still another configuration."""

        old_answer = self.good(5)
        model = self.monitor.meter_type
        self.monitor.reconfigure_meter_type("pro3em")
        self.monitor.reconfigure_meter_type(model)
        self.queue(old_answer)
        self.process()
        self.assertIsNone(self.monitor.storage.latest("L1"))
        # An answer of the new client of the same model is used.
        self.queue(self.good(1))
        self.process()
        self.assertEqual(self.monitor.storage.latest("L1")[0], self.base - 1)

    def test_one_step_poll_reads_and_handles_the_answer(self):
        """poll_cycle stores the answer of the current client at once."""

        self.monitor.shelly = CountingMeter()
        self.assertTrue(self.monitor.poll_cycle())
        self.assertEqual(self.monitor.storage.latest("L1")[1], 231.0)


class SwitchingMeter:
    """A meter stand-in whose model is changed while it is being read."""

    def __init__(self, monitor: APP.Monitor, model: str) -> None:
        """Remember which model the settings switch to during the read."""
        self.monitor = monitor
        self.model = model

    def read(self) -> tuple[float, float, float]:
        """Answer as a single-phase meter after the model was changed."""

        self.monitor.reconfigure_meter_type(self.model)
        return SAMPLE

    def read_phases(self) -> dict[str, tuple[float, float, float]]:
        """Answer as a three-phase meter after the model was changed."""

        self.monitor.reconfigure_meter_type(self.model)
        return {phase: SAMPLE for phase in ("L1", "L2", "L3")}


class ModelSwitchTests(MonitorTestCase):
    """The meter model can be changed at any moment of a read."""

    def assert_nothing_recorded(self) -> None:
        """Check that no phase got a measurement or a state change."""

        for phase, state in self.monitor.phase_states.items():
            self.assertIsNone(self.monitor.storage.latest(phase), phase)
            self.assertEqual(state.snapshot()["connectivity"], "starting")

    def test_single_phase_answer_is_dropped_after_switch_to_three(self):
        """A single-phase answer never reaches a three-phase setup."""

        self.monitor.shelly = SwitchingMeter(self.monitor, "pro3em")
        reading = self.monitor.read_meter()
        self.assertEqual(set(reading.values), {"L1"})
        self.assertFalse(self.monitor.apply_reading(reading))
        self.assert_nothing_recorded()

    def test_three_phase_answer_is_dropped_after_switch_to_single(self):
        """A three-phase answer never reaches a single-phase setup."""

        self.monitor.reconfigure_meter_type("pro3em")
        self.monitor.shelly = SwitchingMeter(self.monitor, "pro_em50")
        reading = self.monitor.read_meter()
        self.assertEqual(set(reading.values), {"L1", "L2", "L3"})
        self.assertFalse(self.monitor.apply_reading(reading))
        self.assert_nothing_recorded()

    def test_reader_never_sees_a_half_changed_model(self):
        """A read that starts in the middle of a change waits for its end.

        The change is paused right after the new model name is set and
        before the new client exists. A reader that asks for the setup at
        that moment must get the new model with the new client, not the
        new model with the old client.
        """

        seen: list[tuple[object, bool]] = []
        reader = threading.Thread(
            target=lambda: seen.append(self.monitor.meter_setup())
        )
        create = self.monitor.create_primary_client

        def paused_create():
            """Let the reader ask for the setup in the middle of it."""
            reader.start()
            reader.join(0.2)
            self.assertEqual(seen, [], "the reader must wait")
            return create()

        with patch.object(
            self.monitor, "create_primary_client", paused_create
        ):
            self.monitor.reconfigure_meter_type("pro3em")
        reader.join(5)
        self.assertEqual(seen, [(self.monitor.shelly, True)])
        self.assertIsInstance(self.monitor.shelly, APP.Pro3EMClient)


class ThreePhaseReadingTests(MonitorTestCase):
    """A waiting Pro3EM answer keeps one time for all three phases."""

    overrides = {"shelly_meter_type": "pro3em"}

    def test_all_phases_are_stored_with_the_time_of_the_read(self):
        """Every phase of one answer gets the same time of the read."""

        values = {phase: SAMPLE for phase in ("L1", "L2", "L3")}
        self.queue(self.reading(20, values))
        self.process()
        for phase in ("L1", "L2", "L3"):
            stored = self.monitor.storage.latest(phase)
            self.assertEqual(stored[0], self.base - 20, phase)
            state = self.monitor.phase_states[phase].snapshot()
            self.assertEqual(state["last_success"], self.base - 20, phase)

    def test_failed_read_marks_every_phase_with_its_time(self):
        """Three failed reads take all phases offline at the last one."""

        self.queue(self.failed(90), self.failed(80), self.failed(70))
        self.process()
        for phase in ("L1", "L2", "L3"):
            state = self.monitor.phase_states[phase].snapshot()
            self.assertEqual(state["offline_since"], self.base - 70, phase)


class FullQueueTests(unittest.TestCase):
    """A full queue throws new answers away and counts them."""

    def test_new_answer_is_dropped_and_counted_in_metrics(self):
        """The third answer does not fit a queue of two."""

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        with patch.object(APP, "READING_QUEUE_SIZE", 2):
            monitor = make_monitor(folder.name)
        answer = APP.MeterReading(time.time(), monitor.shelly, {"L1": SAMPLE})
        with patch.object(APP.logger, "warning") as warning:
            for _ in range(3):
                monitor.queue_reading(answer)
        self.assertEqual(monitor.readings.qsize(), 2)
        self.assertEqual(monitor.dropped_readings, 1)
        warning.assert_called_once()
        lines = health_server.metrics_text(monitor).splitlines()
        self.assertIn("shelly_meter_readings_dropped_total 1", lines)


class MainLoopTests(MonitorTestCase):
    """The real reader thread and main loop, with a meter stand-in."""

    overrides = {"poll_interval": 0.01}

    def setUp(self):
        """Use a counting meter and never leave the stop flag raised."""

        super().setUp()
        self.addCleanup(APP.STOP.clear)
        self.meter = CountingMeter(wanted=5)
        self.monitor.shelly = self.meter
        # Stored measurements seen by each status update of the main loop.
        self.seen: list[int] = []

    def stored(self) -> list[tuple[float, float, float]]:
        """Return the stored measurements, oldest first."""

        return self.monitor.storage.recent(1000)[::-1]

    def run_loop(self, status_update) -> float:
        """Run the service loop to its end and return how long it took."""

        started = time.monotonic()
        with (
            patch.object(self.monitor, "initialize"),
            patch.object(self.monitor, "update_status", status_update),
        ):
            self.monitor.run()
        took = time.monotonic() - started
        # Let the reader thread end before the stop flag is lowered again.
        for thread in threading.enumerate():
            if thread.name == "meter-reader":
                thread.join(5)
        return took

    def hang_once_then_stop(self) -> None:
        """Stand for Telegram: hang on the first call, stop on the second."""

        self.seen.append(len(self.stored()))
        if len(self.seen) == 1:
            # The main loop is held here until the meter was read 5 times.
            self.meter.enough.wait(5)
        else:
            APP.STOP.set()

    def test_slow_status_update_does_not_lose_measurements(self):
        """Answers read while the main loop hangs are all stored later."""

        self.run_loop(self.hang_once_then_stop)
        # The first status was built after the first answer was stored.
        self.assertGreaterEqual(self.seen[0], 1)
        # Everything read during the hang was stored before the next one.
        self.assertGreaterEqual(self.seen[1], 5)
        rows = self.stored()
        voltages = [row[1] for row in rows]
        expected = [231.0 + index for index in range(len(rows))]
        self.assertEqual(voltages, expected)
        times = [row[0] for row in rows]
        self.assertEqual(times, sorted(set(times)))

    def test_first_status_waits_for_the_first_meter_answer(self):
        """The first status is built from a fresh, stored measurement."""

        self.monitor.cfg = APP.replace(self.monitor.cfg, poll_interval=2.0)
        self.monitor.shelly = CountingMeter(first_delay=0.05)

        def note_and_stop() -> None:
            """Remember what the first status saw and stop the loop."""
            self.seen.append(len(self.stored()))
            APP.STOP.set()

        took = self.run_loop(note_and_stop)
        self.assertEqual(self.seen, [1])
        self.assertLess(took, 1.5)

    def test_stop_ends_the_main_loop_without_waiting_for_a_poll(self):
        """A stop request wakes a main loop that waits for the next poll."""

        self.monitor.cfg = APP.replace(self.monitor.cfg, poll_interval=5.0)
        took = self.run_loop(APP.STOP.set)
        self.assertLess(took, 3.0)


if __name__ == "__main__":
    unittest.main()
