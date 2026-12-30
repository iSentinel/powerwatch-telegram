"""Clock rollback must not turn a cached measurement into live voltage."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import health_server as health


class SampleClockTest(unittest.TestCase):
    """Exercise the same phase snapshot across the monitoring endpoints."""

    def setUp(self):
        """Use a healthy L1 at the boundary and a future L2 sample."""
        self.monitor = Mock()
        self.monitor.cfg = SimpleNamespace(stale_after=15)
        self.monitor.active_phases.return_value = ["L1", "L2"]
        self.monitor.phase_states = {}
        for phase, ts in (("L1", 85), ("L2", 101)):
            state = Mock()
            state.snapshot.side_effect = lambda ts=ts: dict(
                connectivity="online",
                last_success=ts,
                voltage=0.0,
                frequency=50.0,
                outage_count=0,
            )
            self.monitor.phase_states[phase] = state

    @patch("health_server.time.time", return_value=100)
    def test_rollback(self, _clock):
        """Hide live L2 while retaining the measured zero."""
        status, data = health.readiness(self.monitor)
        self.assertEqual(status, 503)
        self.assertEqual(data["unready_phases"], ["L2"])
        rows = health.dashboard_rows(self.monitor)
        self.assertEqual(rows[0]["voltage"], 0.0)
        self.assertEqual(rows[1]["state"], "stale")
        snap = health.phase_service_snapshot(self.monitor, "L2")
        self.assertEqual(snap["voltage"], 0.0)
        self.assertIsNone(snap["live_voltage"])
        self.assertIsNone(snap["live_frequency"])
        self.assertIsNone(snap["sample_age_seconds"])
        self.assertIn(
            'shelly_voltage_volts{phase="L2"} NaN',
            health.phase_metrics(self.monitor, "L2"),
        )

    def test_time_boundaries(self):
        """Verify expiry and recovery as wall time catches up."""
        snap = self.monitor.phase_states["L2"].snapshot()
        for now, expected in ((100, 503), (101, 200), (116, 200), (117, 503)):
            code, _ = health.phase_readiness(self.monitor, snap, now)
            self.assertEqual(code, expected)
