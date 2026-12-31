"""The power summary never shows an old or missing value as a current one."""

from __future__ import annotations

import json
import time
import unittest

import test_offline_http_contract as http_contract
from test_app import APP

from power_summary import SUMMARY_PATH, power_summary

FIELDS = {
    "phase",
    "connection",
    "fresh",
    "voltage_v",
    "frequency_hz",
    "sample_at",
    "sample_age_s",
}


class PowerSummaryTests(unittest.TestCase):
    """Read the summary from the real local web server of the bot."""

    get = http_contract.OfflineHTTPContractTests.get

    def setUp(self) -> None:
        """Start the web server; L1 was measured and then went offline."""

        http_contract.OfflineHTTPContractTests.setUp(self)

    def summary(self) -> dict:
        """Return the summary as another device receives it."""

        status, body, headers = self.get(SUMMARY_PATH)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(headers["Cache-Control"], "no-store, max-age=0")
        return json.loads(body)

    def test_format_of_version_1_is_kept(self) -> None:
        """Devices rely on these names and on all three phases."""

        payload = self.summary()
        self.assertEqual(
            set(payload), {"api_version", "generated_at", "phases"}
        )
        self.assertEqual(payload["api_version"], 1)
        self.assertEqual(
            [item["phase"] for item in payload["phases"]], ["L1", "L2", "L3"]
        )
        for item in payload["phases"]:
            self.assertEqual(set(item), FIELDS)

    def test_offline_meter_has_no_voltage(self) -> None:
        """The last reading keeps its time, but its value is not shown."""

        item = self.summary()["phases"][0]
        self.assertEqual(item["connection"], "offline")
        self.assertFalse(item["fresh"])
        self.assertIsNone(item["voltage_v"])
        self.assertIsNone(item["frequency_hz"])
        self.assertIsNotNone(item["sample_at"])

    def test_measured_zero_is_not_an_unknown_value(self) -> None:
        """A meter with its own supply can really measure zero volts."""

        self.monitor.state = APP.RuntimeState()
        self.monitor.phase_states["L1"] = self.monitor.state
        self.monitor.state.success(0.0, 50.004, 1.0)
        item = self.summary()["phases"][0]
        self.assertTrue(item["fresh"])
        self.assertEqual(item["voltage_v"], 0.0)
        self.assertEqual(item["frequency_hz"], 50.0)

    def test_old_reading_of_an_online_meter_is_not_shown(self) -> None:
        """A reading that is too old is hidden even without an error."""

        state = APP.RuntimeState()
        self.monitor.phase_states["L1"] = state
        state.success(230.0, 50.0, 1.0, now=time.time() - 3600)
        item = self.summary()["phases"][0]
        self.assertEqual(item["connection"], "online")
        self.assertFalse(item["fresh"])
        self.assertIsNone(item["voltage_v"])
        self.assertGreaterEqual(item["sample_age_s"], 3600)

    def test_phase_that_is_not_set_up_has_no_values(self) -> None:
        """Every field is present, so a device needs no special case."""

        item = self.summary()["phases"][1]
        self.assertEqual(item["connection"], "not_configured")
        self.assertFalse(item["fresh"])
        for name in ("voltage_v", "frequency_hz", "sample_at", "sample_age_s"):
            self.assertIsNone(item[name])

    def test_times_are_written_in_utc(self) -> None:
        """The text does not depend on the time zone of the server."""

        payload = power_summary({}, 1767225600.9)
        self.assertEqual(payload["generated_at"], "2026-01-01T00:00:00Z")


if __name__ == "__main__":
    unittest.main()
