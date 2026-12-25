"""Status delivery observations must not be confused with meter liveness."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_app import APP, config

import health_server
from storage import RECOVERY_ROTATION_PENDING_KEY


class StatusDeliveryHealthTests(unittest.TestCase):
    """Use real disposable SQLite and mocked Telegram status operations."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.monitor = APP.Monitor(
            config(database_path=Path(folder.name) / "status.sqlite3")
        )
        self.monitor.storage.initialize()
        self.monitor.telegram.enabled = True

    def test_pending_visible_even_if_polling_works(self):
        monitor = self.monitor
        monitor.telegram_last_poll_success = APP.time.monotonic()
        monitor.storage.set_meta("telegram_graphic_publish_pending", "")
        state = health_server.service_snapshot(monitor)[
            "telegram_status_delivery"
        ]
        self.assertTrue(state["graphic_pending"])
        self.assertTrue(state["reconciliation_required"])
        self.assertFalse(state["text_pending"])
        self.assertIsNone(state["last_success_age_seconds"])
        self.assertIn(
            "shelly_telegram_status_reconciliation_required 1",
            health_server.metrics_text(monitor),
        )
        monitor.storage.delete_meta("telegram_graphic_publish_pending")
        monitor.storage.set_meta(
            "telegram_legacy_text_confirm_pending", "private-marker"
        )
        state = health_server.status_delivery_snapshot(monitor)
        self.assertTrue(state["text_pending"])
        self.assertNotIn("private-marker", json.dumps(state))

    def test_recovery_rotation_wait_is_visible(self):
        """Waiting for a new card after recovery shows in health/metrics."""

        monitor = self.monitor
        state = health_server.status_delivery_snapshot(monitor)
        self.assertFalse(state["recovery_rotation_pending"])
        monitor.storage.set_meta(RECOVERY_ROTATION_PENDING_KEY, "1000")
        state = health_server.status_delivery_snapshot(monitor)
        self.assertTrue(state["recovery_rotation_pending"])
        # Waiting for the notice is not an uncertain send.
        self.assertFalse(state["reconciliation_required"])
        self.assertIn(
            "shelly_telegram_status_recovery_rotation_pending 1",
            health_server.metrics_text(monitor),
        )

    def test_success_age_survives_retry_cadence_reset(self):
        monitor = self.monitor
        with patch.object(APP.time, "monotonic", return_value=100.0):
            monitor.finish_voltage_status_update()
        monitor.last_telegram = 0.0
        with patch.object(APP.time, "monotonic", return_value=130.0):
            state = health_server.status_delivery_snapshot(monitor)
            self.assertEqual(state["last_success_age_seconds"], 30.0)
            self.assertFalse(state["reconciliation_required"])
            self.assertIn(
                "shelly_telegram_status_success_age_seconds 30.000",
                health_server.metrics_text(monitor),
            )

    def test_unreadable_metadata_is_unknown_not_clear(self):
        with patch.object(
            APP.sqlite3, "connect", side_effect=sqlite3.OperationalError
        ):
            state = health_server.status_delivery_snapshot(self.monitor)
            self.assertIsNone(state["reconciliation_required"])
            self.assertIn(
                "shelly_telegram_status_reconciliation_required NaN",
                health_server.status_delivery_metrics(self.monitor),
            )

    def test_missing_database_is_not_created(self):
        path = self.monitor.storage.path.with_name("missing.sqlite3")
        self.monitor.storage.path = path
        state = health_server.status_delivery_snapshot(self.monitor)
        self.assertIsNone(state["reconciliation_required"])
        self.assertFalse(path.exists())

    def test_disabled_does_not_open_database(self):
        self.monitor.telegram.enabled = False
        with patch.object(APP.sqlite3, "connect") as connect:
            state = health_server.status_delivery_snapshot(self.monitor)
        connect.assert_not_called()
        self.assertFalse(state["enabled"])
        self.assertIsNone(state["reconciliation_required"])


if __name__ == "__main__":
    unittest.main()
