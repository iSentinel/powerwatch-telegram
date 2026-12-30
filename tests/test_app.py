"""Unit tests for the hardware-validated single-file service."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import app_config
import health_server
import message_text
import reports
import runtime_state
import self_checks
import shelly_client
import telegram_client
from advanced_features import chart_png, export_csv, quality_stats
from status_publisher import message_missing
from storage import RECOVERY_ROTATION_PENDING_KEY
from telegram_client import message_not_modified
from telegram_i18n import duration_text
from voltage_events import RECOVERY_STATUS_STABLE_KEY, voltage_level

APP_PATH = Path(
    os.getenv("SVT_APP_PATH", Path(__file__).resolve().parents[1] / "app.py")
)
SPEC = importlib.util.spec_from_file_location("svt_app", APP_PATH)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("cannot load /app/app.py")
APP = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = APP
SPEC.loader.exec_module(APP)
# The bot asks Telegram "are you there?" before each new post. Tests must not
# use the network, so here the answer is always yes. A test that needs another
# answer replaces it for itself.
telegram_client.Telegram.get_me = Mock(return_value={"id": 1})


class ConfigTests(unittest.TestCase):
    """Validate configuration and secret-file behavior."""

    def test_secret_file_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            secret = Path(directory) / "token"
            secret.write_text("abc123\n")
            with patch.dict(
                os.environ,
                {
                    "TEST_DIRECT": "",
                    "TEST_FILE": str(secret),
                },
                clear=False,
            ):
                self.assertEqual(
                    app_config.secret_setting("TEST_DIRECT", "TEST_FILE"),
                    "abc123",
                )

    def test_timeout_validation(self):
        with (
            patch.dict(
                os.environ,
                {
                    "SHELLY_HOST": "192.0.2.10",
                    "SHELLY_TIMEOUT_SEC": "0",
                },
                clear=False,
            ),
            self.assertRaisesRegex(ValueError, "SHELLY_TIMEOUT_SEC"),
        ):
            APP.load_config()


class ShellyClientTests(unittest.TestCase):
    """Validate RPC request construction and configured timeout."""

    def test_read_uses_configured_timeout(self):
        cfg = config(shelly_timeout=7.5)
        client = APP.ShellyClient(cfg)
        response = Mock()
        response.json.return_value = {"voltage": 231.2, "freq": 50.0}
        response.raise_for_status.return_value = None
        client.session.get = Mock(return_value=response)

        voltage, frequency, _latency = client.read()

        self.assertEqual(voltage, 231.2)
        self.assertEqual(frequency, 50.0)
        self.assertEqual(client.session.get.call_args.kwargs["timeout"], 7.5)
        self.assertEqual(
            client.session.get.call_args.kwargs["params"], {"id": 0}
        )
        self.assertEqual(
            client.session.get.call_args.args[0],
            "http://192.0.2.10/rpc/EM1.GetStatus",
        )

    def test_digest_auth_is_used_only_with_password(self):
        plain = APP.ShellyClient(config(shelly_password=""))
        self.assertIsNone(plain.auth())

        protected = APP.ShellyClient(
            config(shelly_user="monitor", shelly_password="secret-marker")
        )
        auth = protected.auth()
        self.assertIsInstance(auth, shelly_client.HTTPDigestAuth)
        self.assertEqual(auth.username, "monitor")
        self.assertEqual(auth.password, "secret-marker")

        response = Mock()
        response.json.return_value = {"voltage": 229.9, "freq": 50.0}
        response.raise_for_status.return_value = None
        protected.session.get = Mock(return_value=response)
        protected.read()
        call = protected.session.get.call_args
        self.assertNotIn("secret-marker", call.args[0])
        self.assertIsInstance(
            call.kwargs["auth"], shelly_client.HTTPDigestAuth
        )

    def test_digest_challenge_is_reused_between_reads(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), DigestShellyHandler)
        server.challenges = 0
        server.signed = 0
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        host = f"127.0.0.1:{server.server_address[1]}"
        client = APP.ShellyClient(
            config(shelly_host=host, shelly_password="secret-marker")
        )
        client.session.trust_env = False  # Ignore proxy settings.
        for _ in range(3):
            self.assertEqual(client.read()[:2], (229.9, 50.0))
        # One 401 challenge for the first read only, then signed requests.
        self.assertEqual(server.challenges, 1)
        self.assertEqual(server.signed, 3)

    def test_single_phase_model_rpc_mapping(self):
        mapping = {
            "em_gen3": "EM1.GetStatus",
            "pm_mini_gen3": "PM1.GetStatus",
            "plus_pm_mini": "PM1.GetStatus",
            "plus_1pm": "Switch.GetStatus",
            "1pm_gen3": "Switch.GetStatus",
            "1pm_gen4": "Switch.GetStatus",
            "1pm_mini_gen3": "Switch.GetStatus",
            "1pm_mini_gen4": "Switch.GetStatus",
        }
        for meter_type, method in mapping.items():
            with self.subTest(meter_type=meter_type):
                client = APP.RpcMeterClient(
                    config(shelly_meter_type=meter_type), method
                )
                client.rpc = Mock(
                    return_value={"voltage": 229.5, "freq": 50.0}
                )
                voltage, frequency, _ = client.read()
                self.assertEqual((voltage, frequency), (229.5, 50.0))
                client.rpc.assert_called_once_with(method, {"id": 0})

    def test_single_phase_rpc_rejects_missing_measurement(self):
        client = APP.RpcMeterClient(config(), "PM1.GetStatus")
        client.rpc = Mock(return_value={"voltage": None, "freq": 50.0})
        with self.assertRaisesRegex(RuntimeError, "no voltage/frequency"):
            client.read()

    def test_pro3em_reads_all_phases_from_one_em_status(self):
        client = APP.Pro3EMClient(config(shelly_meter_type="pro3em"))
        client.rpc = Mock(
            return_value={
                "a_voltage": 231.1,
                "a_freq": 49.98,
                "b_voltage": 229.8,
                "b_freq": 50.01,
                "c_voltage": 232.4,
                "c_freq": 50.00,
            }
        )

        result = client.read_phases()

        client.rpc.assert_called_once_with("EM.GetStatus", {"id": 0})
        self.assertEqual(result["L1"][:2], (231.1, 49.98))
        self.assertEqual(result["L2"][:2], (229.8, 50.01))
        self.assertEqual(result["L3"][:2], (232.4, 50.0))

    def test_pro3em_common_component_errors_fail_closed(self):
        """Block three-phase samples despite plausible voltage readings."""

        for code in (
            "power_meter_failure",
            "phase_sequence",
            "ct_type_not_set",
        ):
            with self.subTest(code=code):
                client = APP.Pro3EMClient(config(shelly_meter_type="pro3em"))
                client.rpc = Mock(
                    return_value={
                        "a_voltage": 230.0,
                        "a_freq": 50.0,
                        "b_voltage": 231.0,
                        "b_freq": 50.0,
                        "c_voltage": 232.0,
                        "c_freq": 50.0,
                        "errors": [code],
                    }
                )
                with self.assertRaisesRegex(RuntimeError, code):
                    client.read_phases()

    def test_pro3em_phase_errors_fail_closed(self):
        """An individual phase error also invalidates the RPC cycle."""

        for field in ("a_errors", "b_errors", "c_errors", "n_errors"):
            with self.subTest(field=field):
                client = APP.Pro3EMClient(config(shelly_meter_type="pro3em"))
                client.rpc = Mock(
                    return_value={
                        "a_voltage": 230.0,
                        "a_freq": 50.0,
                        "b_voltage": 231.0,
                        "b_freq": 50.0,
                        "c_voltage": 232.0,
                        "c_freq": 50.0,
                        field: ["out_of_range:voltage"],
                    }
                )
                with self.assertRaisesRegex(RuntimeError, field):
                    client.read_phases()

    def test_pro3em_malformed_errors_fail_closed(self):
        """Do not silently ignore malformed common fault fields."""

        for raw in ("power_meter_failure", None, {"invalid": "shape"}):
            with self.subTest(error_type=type(raw).__name__):
                client = APP.Pro3EMClient(config(shelly_meter_type="pro3em"))
                client.rpc = Mock(return_value={"errors": raw})
                with self.assertRaisesRegex(RuntimeError, "invalid_format"):
                    client.read_phases()

    def test_pro3em_unknown_errors_are_redacted(self):
        """Unknown error text must reject samples without leaking data."""

        marker = "private-device-marker"
        client = APP.Pro3EMClient(config(shelly_meter_type="pro3em"))
        client.rpc = Mock(return_value={"errors": [marker]})
        with self.assertRaisesRegex(RuntimeError, "unknown_error") as err:
            client.read_phases()
        self.assertNotIn(marker, str(err.exception))

    def test_pro3em_empty_errors_and_flags_remain_valid(self):
        """Empty errors and separate alarm flags are not meter failures."""

        client = APP.Pro3EMClient(config(shelly_meter_type="pro3em"))
        client.rpc = Mock(
            return_value={
                "a_voltage": 230.0,
                "a_freq": 50.0,
                "b_voltage": 231.0,
                "b_freq": 50.0,
                "c_voltage": 232.0,
                "c_freq": 50.0,
                "errors": [],
                "a_errors": [],
                "b_errors": [],
                "c_errors": [],
                "a_flags": ["undervoltage"],
            }
        )
        readings = client.read_phases()
        self.assertEqual(sorted(readings), ["L1", "L2", "L3"])

    def test_pro3em_legacy_error_field_fails_closed(self):
        """Do not silently trust nonstandard legacy status fields."""

        client = APP.Pro3EMClient(config(shelly_meter_type="pro3em"))
        client.rpc = Mock(
            return_value={"total_errors": ["power_meter_failure"]}
        )
        with self.assertRaisesRegex(RuntimeError, "total_errors"):
            client.read_phases()

    def test_pro3em_skips_missing_phase_instead_of_zero(self):
        client = APP.Pro3EMClient(config(shelly_meter_type="pro3em"))
        client.rpc = Mock(
            return_value={
                "a_voltage": 230.0,
                "a_freq": 50.0,
                "b_voltage": None,
                "b_freq": 50.0,
                "c_voltage": 231.0,
                "c_freq": 50.0,
            }
        )

        result = client.read_phases()

        self.assertEqual(set(result), {"L1", "L3"})

    def test_production_code_contains_no_shelly_control_rpc(self):
        # Every module next to app.py is a part of the bot.
        modules = sorted(APP_PATH.parent.glob("*.py"))
        self.assertIn("shelly_client.py", [path.name for path in modules])
        source = "".join(path.read_text() for path in modules)
        forbidden = (
            "Switch.Set",
            "Switch.Toggle",
            "Shelly.Reboot",
            "Sys.SetConfig",
            "EM1.SetConfig",
            "EMData.SetConfig",
        )
        for rpc in forbidden:
            self.assertNotIn(rpc, source)


class StorageTests(unittest.TestCase):
    """Validate SQLite schema, samples, stats, and pruning."""

    def test_storage_stats_and_integrity(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = APP.Storage(
                Path(directory) / "data.sqlite3", "Europe/Kyiv"
            )
            storage.initialize()
            now = 1793389200.0
            storage.add(now, 220.0, 50.0)
            storage.add(now + 1, 230.0, 50.0)
            storage.add(now + 2, 240.0, 50.0)
            stats = storage.day_stats(now + 2)

            self.assertEqual(storage.integrity(), "ok")
            self.assertEqual(storage.get_meta("schema_version"), "3")
            self.assertEqual(stats["count"], 3)
            self.assertEqual(stats["min"], 220.0)
            self.assertEqual(stats["max"], 240.0)
            self.assertEqual(stats["avg"], 230.0)


class OutageStorageTests(unittest.TestCase):
    """Validate persistent outage lifecycle and daily statistics."""

    def test_schema_v1_migrates_without_losing_measurements(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "data.sqlite3"
            with closing(APP.sqlite3.connect(path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE measurements (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts REAL NOT NULL, voltage REAL NOT NULL,
                        frequency REAL NOT NULL
                    );
                    CREATE TABLE meta (
                        key TEXT PRIMARY KEY, value TEXT NOT NULL
                    );
                    INSERT INTO measurements(ts, voltage, frequency)
                    VALUES(100, 219.5, 50.0);
                    INSERT INTO meta(key, value) VALUES('schema_version', '1');
                    """
                )
            storage = APP.Storage(path, "Europe/Kyiv")
            storage.initialize()
            self.assertEqual(storage.get_meta("schema_version"), "3")
            self.assertEqual(storage.latest(), (100.0, 219.5, 50.0))
            self.assertTrue(storage.begin_outage(200.0))

    def test_future_schema_is_rejected_without_downgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "data.sqlite3"
            with closing(APP.sqlite3.connect(path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE meta (
                        key TEXT PRIMARY KEY, value TEXT NOT NULL
                    );
                    INSERT INTO meta(key, value)
                    VALUES('schema_version', '99');
                    """
                )
            storage = APP.Storage(path, "Europe/Kyiv")
            with self.assertRaises(RuntimeError):
                storage.initialize()
            with closing(APP.sqlite3.connect(path)) as db, db:
                value = db.execute(
                    "SELECT value FROM meta WHERE key='schema_version'"
                ).fetchone()[0]
            self.assertEqual(value, "99")

    def test_overnight_outage_counts_today(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = APP.Storage(
                Path(directory) / "data.sqlite3", "Europe/Kyiv"
            )
            storage.initialize()
            zone = ZoneInfo("Europe/Kyiv")
            now_dt = datetime(2026, 10, 31, 10, 0, tzinfo=zone)
            prior = datetime(2026, 10, 30, 23, 30, tzinfo=zone)
            self.assertTrue(storage.begin_outage(prior.timestamp()))
            stats = storage.outage_stats(now_dt.timestamp())
            self.assertEqual(stats["count"], 1)
            self.assertEqual(stats["duration"], 10 * 3600.0)

    def test_outage_journal_is_idempotent_and_closes(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = APP.Storage(
                Path(directory) / "data.sqlite3", "Europe/Kyiv"
            )
            storage.initialize()
            now = 1793441400.0
            self.assertTrue(storage.begin_outage(now - 30))
            self.assertFalse(storage.begin_outage(now - 10))
            self.assertEqual(storage.outage_total(), 1)
            self.assertEqual(storage.open_outage_started(), now - 30)
            stats = storage.outage_stats(now)
            self.assertEqual(stats["count"], 1)
            self.assertEqual(stats["duration"], 30.0)
            self.assertEqual(storage.end_outage(now), 30.0)
            self.assertIsNone(storage.end_outage(now + 1))
            self.assertIsNone(storage.open_outage_started())

    def test_latest_closed_outage_duration_ignores_open_outage(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = APP.Storage(
                Path(directory) / "data.sqlite3", "Europe/Kyiv"
            )
            storage.initialize()
            self.assertIsNone(storage.latest_closed_outage_duration())
            self.assertTrue(storage.begin_outage(100.0))
            self.assertEqual(storage.end_outage(130.0), 30.0)
            self.assertEqual(storage.latest_closed_outage_duration(), 30.0)
            self.assertTrue(storage.begin_outage(200.0))
            self.assertEqual(storage.latest_closed_outage_duration(), 30.0)
            self.assertEqual(storage.end_outage(250.0), 50.0)
            self.assertEqual(storage.latest_closed_outage_duration(), 50.0)


class TelegramTransportTests(unittest.TestCase):
    """Validate Telegram transport timeouts."""

    def test_identical_edit_is_successful(self):
        """An unchanged Telegram message must not interrupt command polling."""

        telegram = APP.Telegram(
            config(telegram_token="token", telegram_chat_id="123")
        )
        telegram.call = Mock(
            side_effect=RuntimeError("Bad Request: message is not modified")
        )
        telegram.edit(42, "same text")
        telegram.call.assert_called_once()
        self.assertEqual(telegram.call.call_args.args[0], "editMessageText")

    def test_identical_markup_clear_is_successful(self):
        """Repeated removal of inline controls is harmless."""

        telegram = APP.Telegram(
            config(telegram_token="token", telegram_chat_id="123")
        )
        telegram.call = Mock(
            side_effect=RuntimeError("Bad Request: message is not modified")
        )
        telegram.clear_reply_markup(42)
        self.assertEqual(
            telegram.call.call_args.args[0], "editMessageReplyMarkup"
        )

    def test_real_telegram_edit_errors_still_propagate(self):
        """Only already-current messages may be treated as success."""

        telegram = APP.Telegram(
            config(telegram_token="token", telegram_chat_id="123")
        )
        telegram.call = Mock(side_effect=RuntimeError("Forbidden"))
        with self.assertRaisesRegex(RuntimeError, "Forbidden"):
            telegram.edit(42, "new text")
        with self.assertRaisesRegex(RuntimeError, "Forbidden"):
            telegram.clear_reply_markup(42)

    def test_get_updates_http_timeout_exceeds_long_poll(self):
        cfg = config(telegram_token="token", telegram_chat_id="123")
        telegram = APP.Telegram(cfg)
        response = Mock()
        response.json.return_value = {"ok": True, "result": []}
        telegram.updates_session.post = Mock(return_value=response)

        telegram.updates(None)

        call = telegram.updates_session.post.call_args
        self.assertEqual(call.kwargs["json"]["timeout"], 20)
        self.assertGreater(call.kwargs["timeout"], 20)


class TelegramNotificationPolicyTests(unittest.TestCase):
    """Validate silent mode, quiet hours and low-voltage alerts."""

    def record_event_at(self, monitor, stamp, kind, voltage):
        """Use a stable test clock for all work triggered by one event."""

        with patch.object(APP.time, "time", return_value=stamp):
            monitor.record_voltage_event(kind, voltage, 50.0)

    def _stable_recovery_monitor(self, path: Path):
        """Create one monitor ready for stable recovery rotation tests."""

        monitor = APP.Monitor(
            config(
                database_path=path,
                telegram_token="token",
                telegram_chat_id="123",
                telegram_status_chat_id="-100999",
            )
        )
        monitor.storage.initialize()
        monitor.state.success(230.0, 50.0, 1.0)
        monitor.storage.add(900.0, 230.0, 50.0, "L1")
        monitor.telegram.quiet_now = Mock(return_value=False)
        monitor.telegram.edit = Mock()
        monitor.telegram.unpin = Mock()
        monitor.telegram.delete = Mock()
        return monitor

    def test_quiet_hours_wrap_midnight(self):
        cfg = config()
        zone = ZoneInfo(cfg.timezone)
        self.assertFalse(
            telegram_client.telegram_quiet_hours(
                cfg, datetime(2026, 11, 1, 22, 59, tzinfo=zone)
            )
        )
        self.assertTrue(
            telegram_client.telegram_quiet_hours(
                cfg, datetime(2026, 11, 1, 23, 0, tzinfo=zone)
            )
        )
        self.assertTrue(
            telegram_client.telegram_quiet_hours(
                cfg, datetime(2026, 11, 2, 6, 59, tzinfo=zone)
            )
        )
        self.assertFalse(
            telegram_client.telegram_quiet_hours(
                cfg, datetime(2026, 11, 2, 7, 0, tzinfo=zone)
            )
        )

    def test_default_messages_are_silent(self):
        telegram = APP.Telegram(
            config(telegram_token="token", telegram_chat_id="123")
        )
        response = Mock()
        response.json.return_value = {"ok": True, "result": {"message_id": 11}}
        telegram.api_session.post = Mock(return_value=response)
        with patch.object(telegram, "quiet_now", return_value=False):
            telegram.send("status")
        payload = telegram.api_session.post.call_args.kwargs["json"]
        self.assertTrue(payload["disable_notification"])

    def test_low_voltage_can_notify_during_day(self):
        telegram = APP.Telegram(
            config(telegram_token="token", telegram_chat_id="123")
        )
        response = Mock()
        response.json.return_value = {"ok": True, "result": {"message_id": 12}}
        telegram.api_session.post = Mock(return_value=response)
        with patch.object(telegram, "quiet_now", return_value=False):
            telegram.send("low", notify=True)
        payload = telegram.api_session.post.call_args.kwargs["json"]
        self.assertFalse(payload["disable_notification"])

    def test_quiet_hours_override_low_voltage_notification(self):
        telegram = APP.Telegram(
            config(telegram_token="token", telegram_chat_id="123")
        )
        response = Mock()
        response.json.return_value = {"ok": True, "result": {"message_id": 13}}
        telegram.api_session.post = Mock(return_value=response)
        with patch.object(telegram, "quiet_now", return_value=True):
            telegram.send("low", notify=True)
        payload = telegram.api_session.post.call_args.kwargs["json"]
        self.assertTrue(payload["disable_notification"])

    def test_low_voltage_alert_is_one_shot_until_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "low-voltage.sqlite3"
            monitor = APP.Monitor(
                config(
                    database_path=path,
                    telegram_token="token",
                    telegram_chat_id="123",
                    alert_dwell_sec=0,
                )
            )
            monitor.storage.initialize()
            monitor.telegram.quiet_now = Mock(return_value=False)
            monitor.replace_voltage_status = Mock(return_value=True)
            monitor.maybe_low_voltage_alert(179.9, 50.0)
            monitor.maybe_low_voltage_alert(175.0, 50.0)
            self.assertEqual(monitor.replace_voltage_status.call_count, 1)
            self.assertEqual(monitor.last_voltage_event[0], "low")
            monitor.maybe_low_voltage_alert(185.0, 50.0)
            self.assertEqual(monitor.replace_voltage_status.call_count, 2)
            self.assertEqual(monitor.last_voltage_event[0], "recovered")
            self.assertFalse(monitor.low_voltage_active)

    def test_voltage_event_updates_status_channel_not_private_chat(self):
        """Send the low-voltage header to the stable status chat."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "status-destination.sqlite3"
            monitor = APP.Monitor(
                config(
                    database_path=path,
                    telegram_token="token",
                    telegram_chat_id="123",
                    telegram_status_chat_id="-100999",
                    alert_dwell_sec=0,
                )
            )
            monitor.storage.initialize()
            monitor.state.success(179.3, 50.0, 1.0, recovery_after=1)
            monitor.storage.day_stats = Mock(
                return_value={
                    "count": 1,
                    "min": 179.3,
                    "max": 179.3,
                    "avg": 179.3,
                }
            )
            monitor.telegram.send = Mock(return_value=77)
            monitor.telegram.edit = Mock()
            monitor.maybe_low_voltage_alert(179.3, 50.0)
            self.assertEqual(monitor.telegram.send.call_count, 1)
            kwargs = monitor.telegram.send.call_args.kwargs
            self.assertEqual(kwargs["chat_id"], "-100999")
            self.assertTrue(
                monitor.telegram.send.call_args.args[0].startswith(
                    "🚨 Низкое напряжение сети"
                )
            )

    def test_voltage_event_survives_restart(self):
        """Restore the latest low-voltage event from SQLite metadata."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "event.sqlite3"
            monitor = APP.Monitor(config(database_path=path))
            monitor.storage.initialize()
            monitor.update_status = Mock()
            with patch.object(APP.time, "time", return_value=1234.5):
                monitor.record_voltage_event("low", 179.3, 50.0)
            restarted = APP.Monitor(config(database_path=path))
            restarted.storage.initialize()
            restarted.restore_voltage_event()
            self.assertEqual(
                restarted.last_voltage_event,
                ("low", 179.3, 50.0, 1234.5, "L1"),
            )

    def test_legacy_voltage_event_defaults_to_l1(self):
        """Restore pre-phase event metadata as an L1 transition."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy-event.sqlite3"
            monitor = APP.Monitor(config(database_path=path))
            monitor.storage.initialize()
            monitor.storage.set_meta(
                "last_voltage_event",
                '{"kind":"low","voltage":179.3,'
                '"frequency":50.0,"timestamp":1234.5}',
            )
            monitor.restore_voltage_event()
            self.assertEqual(
                monitor.last_voltage_event,
                ("low", 179.3, 50.0, 1234.5, "L1"),
            )

    def test_secondary_low_voltage_uses_status_header(self):
        """Route L2 low/recovery transitions through the stable status."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "secondary-event.sqlite3"
            monitor = APP.Monitor(
                config(
                    database_path=path,
                    shelly_meter_type="pro3em",
                    telegram_token="token",
                    telegram_chat_id="123",
                    alert_dwell_sec=0,
                )
            )
            monitor.storage.initialize()
            monitor.telegram.quiet_now = Mock(return_value=False)
            monitor.replace_voltage_status = Mock(return_value=True)
            monitor.maybe_secondary_low("L2", 179.0, 50.0, 100.0)
            self.assertEqual(monitor.last_voltage_event[0], "low")
            self.assertEqual(monitor.last_voltage_event[4], "L2")
            monitor.maybe_secondary_low("L2", 186.0, 50.0, 101.0)
            self.assertEqual(monitor.replace_voltage_status.call_count, 2)
            lines = message_text.voltage_event_lines(monitor)
            self.assertTrue(
                lines[0].startswith(
                    "🚨 L2: Напряжение всё ещё критически низкое"
                )
            )

    def test_low_voltage_event_is_rendered_in_status_header(self):
        """Recent recovered voltage remains visible in status context."""

        monitor = APP.Monitor(config())
        stamp = APP.time.time()
        monitor.state.success(186.1, 50.0, 1.0, recovery_after=1)
        monitor.storage.day_stats = Mock(
            return_value={"count": 1, "min": 179.3, "max": 220.0, "avg": 205.0}
        )
        monitor.last_voltage_event = ("recovered", 186.1, 50.0, stamp, "L1")
        text = message_text.multiphase_status_text(monitor)
        when = datetime.fromtimestamp(stamp, ZoneInfo("Europe/Kyiv")).strftime(
            "%H:%M"
        )
        self.assertTrue(
            text.startswith(
                f"🚨 Напряжение всё ещё критически низкое · {when}"
            )
        )
        self.assertIn("186.1 V · 50.00 Гц", text.splitlines()[1])

    def test_old_voltage_recovery_header_is_not_repeated(self):
        """A fresh status cannot repeat an old recovery notification."""

        monitor = APP.Monitor(config())
        stamp = APP.time.time()
        monitor.state.restore(stamp, 226.0, 50.0)
        monitor.storage.day_stats = Mock(
            return_value={"count": 1, "min": 200.0, "max": 230.0, "avg": 220.0}
        )
        monitor.last_voltage_event = (
            "recovered",
            226.0,
            50.0,
            stamp - 3600,
            "L1",
        )
        text = message_text.multiphase_status_text(monitor)
        self.assertNotIn("✅ Напряжение восстановилось", text)
        self.assertIn("L: 226.0 V", text)

    def test_voltage_status_notification_cooldown(self):
        """Only the first abnormal shared status is loud inside cooldown."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cooldown.sqlite3"
            monitor = APP.Monitor(
                config(
                    database_path=path,
                    telegram_token="token",
                    telegram_chat_id="123",
                    telegram_status_chat_id="-100999",
                    voltage_notification_cooldown_min=5,
                    voltage_status_edit_window_min=3,
                )
            )
            monitor.storage.initialize()
            monitor.state.restore(900.0, 260.0, 50.0)
            monitor.storage.add(900.0, 260.0, 50.0, "L1")
            monitor.telegram.quiet_now = Mock(return_value=False)
            monitor.telegram.send = Mock(side_effect=[101, 102, 103])
            monitor.telegram.unpin = Mock()
            monitor.telegram.delete = Mock()
            self.record_event_at(monitor, 1000.0, "warning_high", 254.0)
            self.record_event_at(monitor, 1240.0, "critical_high", 256.0)
            self.record_event_at(monitor, 1421.0, "warning_high", 254.0)
            notifications = [
                call.kwargs["notify"]
                for call in monitor.telegram.send.call_args_list
            ]
            self.assertEqual(notifications, [True, False, True])
            self.assertEqual(
                monitor.storage.get_meta("telegram_status_message_id"), "103"
            )
            self.assertEqual(monitor.telegram.delete.call_count, 2)

    def test_voltage_status_edits_same_message_inside_window(self):
        """Edit one alert post through recovery inside the edit window."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "edit-window.sqlite3"
            monitor = APP.Monitor(
                config(
                    database_path=path,
                    telegram_token="token",
                    telegram_chat_id="123",
                    telegram_status_chat_id="-100999",
                    voltage_status_edit_window_min=10,
                )
            )
            monitor.storage.initialize()
            monitor.state.restore(900.0, 230.0, 50.0)
            monitor.storage.add(900.0, 230.0, 50.0, "L1")
            monitor.telegram.quiet_now = Mock(return_value=False)
            monitor.telegram.send = Mock(return_value=301)
            monitor.telegram.edit = Mock()
            monitor.telegram.unpin = Mock()
            monitor.telegram.delete = Mock()
            self.record_event_at(monitor, 1000.0, "critical_high", 256.0)
            self.record_event_at(monitor, 1599.0, "recovered", 230.0)
            self.assertEqual(monitor.telegram.send.call_count, 1)
            monitor.telegram.edit.assert_called_once()
            self.assertEqual(monitor.telegram.edit.call_args.args[0], 301)
            self.assertEqual(
                monitor.storage.get_meta("telegram_status_message_id"), "301"
            )
            self.assertEqual(
                monitor.storage.get_meta(
                    "voltage_status_edit_window_started_at"
                ),
                "1000.0",
            )
            monitor.telegram.delete.assert_not_called()

    def test_voltage_status_replaces_message_after_window_expires(self):
        """Create a new recovery post after the edit window has expired."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "edit-window-expired.sqlite3"
            monitor = APP.Monitor(
                config(
                    database_path=path,
                    telegram_token="token",
                    telegram_chat_id="123",
                    telegram_status_chat_id="-100999",
                    voltage_status_edit_window_min=10,
                )
            )
            monitor.storage.initialize()
            monitor.state.restore(900.0, 230.0, 50.0)
            monitor.storage.add(900.0, 230.0, 50.0, "L1")
            monitor.telegram.quiet_now = Mock(return_value=False)
            monitor.telegram.send = Mock(side_effect=[401, 402])
            monitor.telegram.edit = Mock()
            monitor.telegram.unpin = Mock()
            monitor.telegram.delete = Mock()
            self.record_event_at(monitor, 1000.0, "critical_high", 256.0)
            monitor.storage.set_meta("telegram_status_pinned_id", "401")
            self.record_event_at(monitor, 1601.0, "recovered", 230.0)
            self.assertEqual(monitor.telegram.send.call_count, 2)
            monitor.telegram.edit.assert_not_called()
            monitor.telegram.unpin.assert_called_once_with(
                401, monitor.telegram.status_chat_id
            )
            monitor.telegram.delete.assert_called_once_with(
                401, monitor.telegram.status_chat_id
            )
            self.assertEqual(
                monitor.storage.get_meta("telegram_status_message_id"), "402"
            )

    def test_recovery_preserves_voltage_status_edit_window(self):
        """Keep repeated alert and recovery transitions in the same post."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "edit-window-reset.sqlite3"
            monitor = APP.Monitor(
                config(
                    database_path=path,
                    telegram_token="token",
                    telegram_chat_id="123",
                    telegram_status_chat_id="-100999",
                    voltage_status_edit_window_min=10,
                )
            )
            monitor.storage.initialize()
            monitor.state.restore(900.0, 230.0, 50.0)
            monitor.storage.add(900.0, 230.0, 50.0, "L1")
            monitor.telegram.quiet_now = Mock(return_value=False)
            monitor.telegram.send = Mock(side_effect=[501, 502])
            monitor.telegram.edit = Mock()
            monitor.telegram.unpin = Mock()
            monitor.telegram.delete = Mock()
            self.record_event_at(monitor, 1000.0, "critical_high", 256.0)
            self.record_event_at(monitor, 1060.0, "recovered", 230.0)
            self.record_event_at(monitor, 1070.0, "warning_high", 254.0)
            self.assertEqual(monitor.telegram.send.call_count, 1)
            self.assertEqual(monitor.telegram.edit.call_count, 2)
            self.assertEqual(
                monitor.storage.get_meta("telegram_status_message_id"), "501"
            )

    def test_recovery_shared_status_is_always_silent(self):
        """Recovery replaces the shared status without making a sound."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recovery-silent.sqlite3"
            monitor = APP.Monitor(
                config(
                    database_path=path,
                    telegram_token="token",
                    telegram_chat_id="123",
                    telegram_status_chat_id="-100999",
                )
            )
            monitor.storage.initialize()
            monitor.state.restore(900.0, 230.0, 50.0)
            monitor.storage.add(900.0, 230.0, 50.0, "L1")
            monitor.telegram.quiet_now = Mock(return_value=False)
            monitor.telegram.send = Mock(return_value=201)
            monitor.record_voltage_event("recovered", 230.0, 50.0)
            kwargs = monitor.telegram.send.call_args.kwargs
            self.assertFalse(kwargs["notify"])

    def test_stable_recovery_waits_full_fifteen_minutes(self):
        """Keep the recovery post before the stable period expires."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recovery-wait.sqlite3"
            monitor = self._stable_recovery_monitor(path)
            monitor.telegram.send = Mock(return_value=301)
            with patch.object(APP.time, "time", return_value=1000.0):
                monitor.record_voltage_event("recovered", 230.0, 50.0)
            with patch.object(APP.time, "time", return_value=1899.0):
                monitor.maybe_rotate_stable_recovery_status()
            self.assertEqual(monitor.telegram.send.call_count, 1)
            monitor.telegram.delete.assert_not_called()

    def test_stable_recovery_rotates_to_silent_current_status(self):
        """Replace a 15-minute recovery post with a silent plain status."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recovery-stable.sqlite3"
            monitor = self._stable_recovery_monitor(path)
            calls = []
            monitor.telegram.send = Mock(
                side_effect=lambda *a, **k: calls.append("send")
                or (301 if len(calls) == 1 else 302)
            )
            monitor.telegram.unpin.side_effect = lambda *a, **k: calls.append(
                "unpin"
            )
            monitor.telegram.delete.side_effect = lambda *a, **k: calls.append(
                "delete"
            )
            monitor.storage.set_meta("last_voltage_notification_at", "777")
            with patch.object(APP.time, "time", return_value=1000.0):
                monitor.record_voltage_event("recovered", 230.0, 50.0)
            monitor.storage.set_meta("telegram_status_pinned_id", "301")
            with patch.object(APP.time, "time", return_value=1900.0):
                monitor.maybe_rotate_stable_recovery_status()
            latest = monitor.telegram.send.call_args_list[-1]
            self.assertFalse(latest.kwargs["notify"])
            self.assertNotIn("восстанов", latest.args[0].lower())
            self.assertEqual(calls, ["send", "send", "unpin", "delete"])
            self.assertEqual(
                monitor.storage.get_meta("telegram_status_message_id"), "302"
            )
            self.assertIsNone(monitor.last_voltage_event)
            self.assertIsNone(
                monitor.storage.get_meta(RECOVERY_STATUS_STABLE_KEY)
            )
            self.assertEqual(
                monitor.storage.get_meta("last_voltage_notification_at"), "777"
            )

    def test_new_abnormal_transition_cancels_stable_recovery(self):
        """Cancel the 15-minute timer when voltage changes again."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recovery-reset.sqlite3"
            monitor = self._stable_recovery_monitor(path)
            monitor.telegram.send = Mock(return_value=301)
            self.record_event_at(monitor, 1000.0, "recovered", 230.0)
            self.record_event_at(monitor, 1100.0, "warning_high", 254.0)
            with patch.object(APP.time, "time", return_value=2100.0):
                monitor.maybe_rotate_stable_recovery_status()
            self.assertIsNone(
                monitor.storage.get_meta(RECOVERY_STATUS_STABLE_KEY)
            )
            self.assertEqual(monitor.telegram.send.call_count, 1)

    def test_legacy_recovery_restores_stable_timer(self):
        """Migrate a pre-0.5.9 recovered event into the stable timer."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy-recovery.sqlite3"
            monitor = self._stable_recovery_monitor(path)
            monitor.storage.set_meta("telegram_status_message_id", "301")
            payload = {
                "kind": "recovered",
                "voltage": 230.0,
                "frequency": 50.0,
                "timestamp": 1000.0,
                "phase": "L1",
            }
            monitor.storage.set_meta("last_voltage_event", json.dumps(payload))
            monitor.restore_voltage_event()
            monitor.restore_recovery_stability_timer()
            self.assertEqual(
                monitor.storage.get_meta(RECOVERY_STATUS_STABLE_KEY),
                "1000.0",
            )

    def test_legacy_abnormal_event_does_not_restore_recovery_timer(self):
        """Do not migrate an abnormal event into the recovery timer."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy-abnormal.sqlite3"
            monitor = self._stable_recovery_monitor(path)
            monitor.storage.set_meta("telegram_status_message_id", "301")
            payload = {
                "kind": "warning_high",
                "voltage": 254.0,
                "frequency": 50.0,
                "timestamp": 1000.0,
                "phase": "L1",
            }
            monitor.storage.set_meta("last_voltage_event", json.dumps(payload))
            monitor.restore_voltage_event()
            monitor.restore_recovery_stability_timer()
            self.assertIsNone(
                monitor.storage.get_meta(RECOVERY_STATUS_STABLE_KEY)
            )

    def test_stable_recovery_timer_survives_restart(self):
        """Resume the persisted recovery timer after a process restart."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recovery-restart.sqlite3"
            first = self._stable_recovery_monitor(path)
            first.telegram.send = Mock(return_value=301)
            with patch.object(APP.time, "time", return_value=1000.0):
                first.record_voltage_event("recovered", 230.0, 50.0)
            second = self._stable_recovery_monitor(path)
            second.telegram.send = Mock(return_value=302)
            second.restore_voltage_event()
            with patch.object(APP.time, "time", return_value=1900.0):
                second.maybe_rotate_stable_recovery_status()
            self.assertEqual(second.telegram.send.call_count, 1)
            self.assertEqual(
                second.storage.get_meta("telegram_status_message_id"), "302"
            )

    def test_stable_recovery_requires_current_normal_voltage(self):
        """Do not clear recovery text while current voltage is abnormal."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recovery-abnormal.sqlite3"
            monitor = self._stable_recovery_monitor(path)
            monitor.telegram.send = Mock(return_value=301)
            with patch.object(APP.time, "time", return_value=1000.0):
                monitor.record_voltage_event("recovered", 230.0, 50.0)
            monitor.state.restore(1200.0, 260.0, 50.0)
            with patch.object(APP.time, "time", return_value=2000.0):
                monitor.maybe_rotate_stable_recovery_status()
            self.assertEqual(monitor.telegram.send.call_count, 1)
            self.assertIsNotNone(
                monitor.storage.get_meta(RECOVERY_STATUS_STABLE_KEY)
            )

    def test_failed_stable_recovery_publish_keeps_old_status(self):
        """Keep recovery state when silent replacement cannot be sent."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recovery-failure.sqlite3"
            monitor = self._stable_recovery_monitor(path)
            monitor.telegram.send = Mock(return_value=301)
            with patch.object(APP.time, "time", return_value=1000.0):
                monitor.record_voltage_event("recovered", 230.0, 50.0)
            monitor.telegram.send.side_effect = RuntimeError("failed")
            with patch.object(APP.time, "time", return_value=1900.0):
                monitor.maybe_rotate_stable_recovery_status()
            self.assertEqual(
                monitor.storage.get_meta("telegram_status_message_id"), "301"
            )
            self.assertIsNotNone(
                monitor.storage.get_meta(RECOVERY_STATUS_STABLE_KEY)
            )
            monitor.telegram.delete.assert_not_called()

    def test_high_voltage_warning_critical_and_recovery_dwell(self):
        """Issue warnings only after their configured steady durations."""

        monitor = APP.Monitor(
            config(
                alerts_enabled=True,
                telegram_token="token",
                telegram_chat_id="123",
                alert_dwell_sec=15.0,
                alert_recovery_dwell_sec=30.0,
            )
        )
        monitor.record_voltage_event = Mock()
        self.assertEqual(monitor.runtime_voltage_level(252.9), "normal")
        self.assertEqual(monitor.runtime_voltage_level(253.0), "warning")
        self.assertEqual(monitor.runtime_voltage_level(255.0), "critical")
        readings = [
            (100.0, 253.5),
            (114.0, 253.5),
            (115.0, 253.5),
            (130.0, 255.5),
            (145.0, 255.5),
            (160.0, 250.0),
            (189.0, 250.0),
            (190.0, 250.0),
        ]
        for index, (now, voltage) in enumerate(readings):
            with patch.object(APP.time, "monotonic", return_value=now):
                monitor.maybe_alert(voltage, 50.0)
            expected = (0, 0, 1, 1, 2, 2, 2, 3)[index]
            self.assertEqual(monitor.record_voltage_event.call_count, expected)
        events = [
            call.args[0]
            for call in monitor.record_voltage_event.call_args_list
        ]
        self.assertEqual(
            events, ["warning_high", "critical_high", "recovered"]
        )

    def test_short_high_voltage_spike_does_not_alert(self):
        """Do not notify for a brief spike below the 15 second dwell."""

        monitor = APP.Monitor(
            config(
                alerts_enabled=True,
                telegram_token="token",
                telegram_chat_id="123",
                alert_dwell_sec=15.0,
            )
        )
        monitor.record_voltage_event = Mock()
        for now, voltage in ((100.0, 253.5), (110.0, 253.5), (111.0, 252.9)):
            with patch.object(APP.time, "monotonic", return_value=now):
                monitor.maybe_alert(voltage, 50.0)
        monitor.record_voltage_event.assert_not_called()
        self.assertIsNone(monitor.alert_candidate)

    def test_low_voltage_warning_critical_and_recovery_dwell(self):
        """Follow the configured low-voltage thresholds and delays."""

        monitor = APP.Monitor(
            config(
                telegram_token="token",
                telegram_chat_id="123",
                alerts_enabled=True,
                alert_dwell_sec=15.0,
                alert_recovery_dwell_sec=30.0,
            )
        )
        monitor.record_voltage_event = Mock()
        self.assertEqual(monitor.runtime_voltage_level(207.1), "normal")
        self.assertEqual(monitor.runtime_voltage_level(207.0), "warning")
        self.assertEqual(monitor.runtime_voltage_level(190.0), "critical")
        readings = (
            (100.0, 205.0),
            (114.0, 205.0),
            (115.0, 205.0),
            (130.0, 189.0),
            (145.0, 189.0),
            (160.0, 210.0),
            (189.0, 210.0),
            (190.0, 210.0),
        )
        counts = (0, 0, 1, 1, 2, 2, 2, 3)
        for (now, voltage), count in zip(readings, counts):
            with patch.object(APP.time, "monotonic", return_value=now):
                monitor.maybe_alert(voltage, 50.0)
            self.assertEqual(monitor.record_voltage_event.call_count, count)
        kinds = [
            call.args[0]
            for call in monitor.record_voltage_event.call_args_list
        ]
        self.assertEqual(kinds, ["warning_low", "critical_low", "recovered"])

    def test_short_low_voltage_spike_does_not_alert(self):
        """Do not warn when voltage recovers before the 15-second dwell."""

        monitor = APP.Monitor(
            config(
                telegram_token="token",
                telegram_chat_id="123",
                alerts_enabled=True,
                alert_dwell_sec=15.0,
            )
        )
        monitor.record_voltage_event = Mock()
        for now, voltage in ((100.0, 202.0), (110.0, 202.0), (111.0, 210.0)):
            with patch.object(APP.time, "monotonic", return_value=now):
                monitor.maybe_alert(voltage, 50.0)
        monitor.record_voltage_event.assert_not_called()
        self.assertIsNone(monitor.alert_candidate)

    def test_high_level_alert_routes_to_shared_status(self):
        """Route high-voltage transitions through shared status."""

        monitor = APP.Monitor(
            config(
                telegram_token="token",
                telegram_chat_id="123",
                alerts_enabled=True,
                alert_dwell_sec=0,
            )
        )
        monitor.record_voltage_event = Mock()
        with patch.object(APP.time, "monotonic", side_effect=[100.0, 100.0]):
            monitor.maybe_alert(254.0, 50.0)
            monitor.maybe_alert(254.0, 50.0)
        monitor.record_voltage_event.assert_called_once_with(
            "warning_high", 254.0, 50.0
        )

    def test_failed_status_publish_keeps_previous_message(self):
        """Keep the old shared status if replacement publishing fails."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "publish-failure.sqlite3"
            monitor = APP.Monitor(
                config(
                    database_path=path,
                    telegram_token="token",
                    telegram_chat_id="123",
                    telegram_status_chat_id="-100999",
                )
            )
            monitor.storage.initialize()
            monitor.storage.bind_text_post(
                monitor.status_message_key(),
                44,
                monitor.telegram.status_chat_id,
            )
            monitor.telegram.quiet_now = Mock(return_value=False)
            monitor.telegram.send = Mock(side_effect=RuntimeError("failed"))
            monitor.telegram.delete = Mock()
            monitor.record_voltage_event("warning_high", 254.0, 50.0)
            current = monitor.storage.get_meta("telegram_status_message_id")
            self.assertEqual(current, "44")
            monitor.telegram.delete.assert_not_called()

    def test_status_replacement_publishes_before_delete(self):
        """Publish the replacement before deleting the previous status."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "publish-order.sqlite3"
            monitor = APP.Monitor(
                config(
                    database_path=path,
                    telegram_token="token",
                    telegram_chat_id="123",
                    telegram_status_chat_id="-100999",
                )
            )
            monitor.storage.initialize()
            monitor.storage.bind_text_post(
                monitor.status_message_key(),
                44,
                monitor.telegram.status_chat_id,
            )
            monitor.storage.set_meta("telegram_status_pinned_id", "44")
            monitor.telegram.quiet_now = Mock(return_value=False)
            calls = []
            monitor.telegram.send = Mock(
                side_effect=lambda *args, **kwargs: calls.append("send") or 55
            )
            monitor.telegram.unpin = Mock(
                side_effect=lambda *args, **kwargs: calls.append("unpin")
            )
            monitor.telegram.delete = Mock(
                side_effect=lambda *args, **kwargs: calls.append("delete")
            )
            monitor.record_voltage_event("warning_high", 254.0, 50.0)
            self.assertEqual(calls, ["send", "unpin", "delete"])
            current = monitor.storage.get_meta("telegram_status_message_id")
            self.assertEqual(current, "55")


class TelegramDestinationTests(unittest.TestCase):
    """Validate separate control-chat and status-channel destinations."""

    def test_status_chat_falls_back_to_control_chat(self):
        tg = APP.Telegram(
            config(telegram_token="token", telegram_chat_id="123")
        )
        self.assertEqual(tg.status_chat_id, "123")

    def test_status_chat_can_be_separate_channel(self):
        tg = APP.Telegram(
            config(
                telegram_token="token",
                telegram_chat_id="123",
                telegram_status_chat_id="-100999",
            )
        )
        self.assertEqual(tg.status_chat_id, "-100999")

    def test_send_target_override_uses_channel(self):
        tg = APP.Telegram(
            config(
                telegram_token="token",
                telegram_chat_id="123",
                telegram_status_chat_id="-100999",
            )
        )
        response = Mock()
        response.json.return_value = {"ok": True, "result": {"message_id": 5}}
        tg.api_session.post = Mock(return_value=response)
        with patch.object(tg, "quiet_now", return_value=False):
            tg.send("status", chat_id=tg.status_chat_id)
        payload = tg.api_session.post.call_args.kwargs["json"]
        self.assertEqual(payload["chat_id"], "-100999")

    def test_update_status_uses_separate_meta_key_and_channel(self):
        monitor = APP.Monitor(
            config(
                telegram_token="token",
                telegram_chat_id="123",
                telegram_status_chat_id="-100999",
            )
        )
        monitor.state.restore(APP.time.time(), 220.0, 50.0)
        monitor.storage.get_meta = Mock(return_value=None)
        monitor.storage.set_meta = Mock()
        monitor.storage.reserve_text_post = Mock(return_value="fixture-token")
        monitor.storage.bind_text_post = Mock()
        monitor.storage.delete_meta = Mock()
        monitor.storage.day_stats = Mock(
            return_value={"count": 1, "min": 220.0, "max": 220.0, "avg": 220.0}
        )
        monitor.telegram.send = Mock(return_value=77)
        monitor.update_status()
        monitor.telegram.send.assert_called_once()
        self.assertEqual(
            monitor.telegram.send.call_args.kwargs["chat_id"], "-100999"
        )
        monitor.storage.bind_text_post.assert_called_once_with(
            "telegram_status_message_id",
            77,
            "-100999",
            pending_token="fixture-token",
            mark=None,
        )


class TelegramSettingsTests(unittest.TestCase):
    """Validate admin-only runtime Telegram settings."""

    def _monitor(self, admin_ids=("7",)):
        """Use real SQLite so callback tests also verify committed changes."""

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        monitor = APP.Monitor(
            config(
                database_path=Path(folder.name) / "settings.sqlite3",
                telegram_token="token",
                telegram_chat_id="123",
                telegram_admin_user_ids=admin_ids,
            )
        )
        monitor.storage.initialize()
        return monitor

    def _callback(self, data: str, message_id: int = 10) -> dict:
        """Build one authorized settings callback update."""

        return {
            "callback_query": {
                "id": "cb",
                "from": {"id": 7},
                "data": data,
                "message": {"message_id": message_id, "chat": {"id": 123}},
            }
        }

    def test_settings_command_admin_gets_keyboard(self):
        monitor = self._monitor()
        monitor.telegram.send = Mock(return_value=1)
        update = {
            "message": {
                "chat": {"id": 123},
                "from": {"id": 7},
                "text": "/settings",
            }
        }
        monitor.handle_update(update)
        kwargs = monitor.telegram.send.call_args.kwargs
        self.assertIn("reply_markup", kwargs)
        self.assertIsNotNone(kwargs["reply_markup"])

    def test_settings_command_non_admin_is_read_only(self):
        monitor = self._monitor()
        monitor.telegram.send = Mock(return_value=1)
        update = {
            "message": {
                "chat": {"id": 123},
                "from": {"id": 8},
                "text": "/settings",
            }
        }
        monitor.handle_update(update)
        self.assertIsNone(
            monitor.telegram.send.call_args.kwargs.get("reply_markup", None)
        )

    def test_non_admin_callback_cannot_change_settings(self):
        monitor = self._monitor()
        monitor.telegram.answer_callback = Mock()
        update = {
            "callback_query": {
                "id": "cb1",
                "from": {"id": 8},
                "data": "cfg:silent_toggle",
                "message": {"message_id": 9, "chat": {"id": 123}},
            }
        }
        monitor.handle_callback(update)
        self.assertEqual(monitor.storage.audit_recent(), [])
        monitor.telegram.answer_callback.assert_called_once_with(
            "cb1", "Только администратор"
        )

    def test_admin_callback_persists_and_applies_setting(self):
        monitor = self._monitor()
        monitor.telegram.answer_callback = Mock()
        monitor.telegram.edit = Mock()
        update = {
            "callback_query": {
                "id": "cb2",
                "from": {"id": 7},
                "data": "cfg:silent_toggle",
                "message": {"message_id": 10, "chat": {"id": 123}},
            }
        }
        monitor.handle_callback(update)
        self.assertFalse(monitor.telegram.silent_default)
        self.assertEqual(monitor.setting_value("silent"), "0")
        monitor.telegram.edit.assert_called_once()

    def test_compact_main_settings_has_five_buttons(self):
        monitor = self._monitor()
        rows = monitor.settings_keyboard()["inline_keyboard"]
        buttons = [button for row in rows for button in row]
        callbacks = {button["callback_data"] for button in buttons}
        self.assertEqual(len(buttons), 5)
        self.assertEqual(
            callbacks,
            {
                "cfg:nav:device",
                "cfg:nav:voltage",
                "cfg:nav:notifications",
                "cfg:nav:schedule",
                "cfg:nav:service",
            },
        )

    def test_navigation_does_not_persist_settings(self):
        monitor = self._monitor()
        monitor.telegram.answer_callback = Mock()
        monitor.telegram.edit = Mock()
        monitor.handle_callback(self._callback("cfg:nav:notifications"))
        self.assertEqual(monitor.storage.audit_recent(), [])
        monitor.telegram.answer_callback.assert_called_once_with("cb")
        text = monitor.telegram.edit.call_args.args[1]
        self.assertIn("Уведомления", text)

    def test_contextual_action_stays_on_current_page(self):
        monitor = self._monitor()
        monitor.telegram.answer_callback = Mock()
        monitor.telegram.edit = Mock()
        data = "cfg:set:notifications:silent_toggle"
        monitor.handle_callback(self._callback(data))
        self.assertEqual(monitor.setting_value("silent"), "0")
        self.assertIn("Уведомления", monitor.telegram.edit.call_args.args[1])

    def test_reset_requires_confirmation_page(self):
        monitor = self._monitor()
        service = monitor.settings_keyboard("service")["inline_keyboard"]
        service_data = {
            button["callback_data"] for row in service for button in row
        }
        self.assertIn("cfg:nav:reset", service_data)
        self.assertNotIn("cfg:set:service:reset", service_data)
        reset = monitor.settings_keyboard("reset")["inline_keyboard"]
        reset_data = {
            button["callback_data"] for row in reset for button in row
        }
        self.assertIn("cfg:set:service:reset", reset_data)
        self.assertIn("cfg:nav:service", reset_data)

    def test_legacy_settings_callback_remains_supported(self):
        monitor = self._monitor()
        monitor.telegram.answer_callback = Mock()
        monitor.telegram.edit = Mock()
        monitor.handle_callback(self._callback("cfg:silent_toggle"))
        self.assertEqual(monitor.setting_value("silent"), "0")
        self.assertIn(
            "Выберите раздел", monitor.telegram.edit.call_args.args[1]
        )

    def test_compact_pages_render_all_languages(self):
        monitor = self._monitor()
        expected = {
            "ru": "Уведомления",
            "uk": "Сповіщення",
            "en": "Notifications",
        }
        for language, title in expected.items():
            with self.subTest(language=language):
                monitor.language = language
                text = monitor.settings_page_text("notifications")
                self.assertIn(title, text)

    def test_reset_restores_environment_defaults(self):
        monitor = self._monitor()
        monitor.storage.set_meta("telegram_setting_low_v", "170")
        monitor.update_setting("reset")
        self.assertEqual(monitor.low_voltage_alert_v, 180.0)
        self.assertEqual(monitor.setting_value("low_v"), "180.0")


class TelegramLogicTests(unittest.TestCase):
    """Validate threshold and deleted-message detection logic."""

    def test_voltage_levels(self):
        cfg = config()
        self.assertEqual(voltage_level(230.0, cfg), "normal")
        self.assertEqual(voltage_level(205.0, cfg), "warning")
        self.assertEqual(voltage_level(180.0, cfg), "critical")
        self.assertEqual(voltage_level(256.0, cfg), "critical")

    def test_message_missing(self):
        self.assertTrue(
            message_missing(RuntimeError("message to edit not found"))
        )
        self.assertFalse(message_missing(RuntimeError("Too Many Requests")))

    def test_message_not_modified(self):
        exc = RuntimeError("Bad Request: message is not modified")
        self.assertTrue(message_not_modified(exc))
        self.assertFalse(message_not_modified(RuntimeError("other")))

    def test_rate_limit_is_retried_once(self):
        telegram = APP.Telegram(
            config(telegram_token="token", telegram_chat_id="-100123")
        )
        limited = Mock()
        limited.json.return_value = {
            "ok": False,
            "error_code": 429,
            "parameters": {"retry_after": 2},
        }
        success = Mock()
        success.json.return_value = {"ok": True, "result": {"id": 7}}
        telegram.api_session.post = Mock(side_effect=[limited, success])
        with patch.object(APP.time, "sleep") as sleeper:
            result = telegram.call("getMe", {})
        self.assertEqual(result, {"id": 7})
        self.assertEqual(telegram.api_session.post.call_count, 2)
        sleeper.assert_called_once_with(2.0)

    def test_user_id_parser(self):
        self.assertEqual(app_config.parse_user_ids("7, 8"), ("7", "8"))
        with self.assertRaises(ValueError):
            app_config.parse_user_ids("7,alice")

    def test_transport_error_does_not_expose_token(self):
        token = "redaction-marker-token"
        telegram = APP.Telegram(
            config(telegram_token=token, telegram_chat_id="-100123")
        )
        url = f"https://api.telegram.org/bot{token}/getMe"
        telegram.api_session.post = Mock(
            side_effect=APP.requests.ConnectionError(url)
        )
        with self.assertRaises(RuntimeError) as raised:
            telegram.call("getMe", {})
        self.assertIn("ConnectionError", str(raised.exception))
        self.assertNotIn(token, str(raised.exception))


class MonitorRegressionTests(unittest.TestCase):
    """Protect outage and stable-message behavior."""

    def test_failed_poll_does_not_store_fake_sample(self):
        monitor = APP.Monitor(config())
        monitor.shelly.read = Mock(side_effect=RuntimeError("unreachable"))
        monitor.storage.add = Mock()

        self.assertFalse(monitor.poll_cycle())
        monitor.storage.add.assert_not_called()
        self.assertEqual(monitor.state.snapshot()["last_error"], "read_error")

    def _telegram_monitor(self):
        monitor = APP.Monitor(
            config(telegram_token="token", telegram_chat_id="-100123")
        )
        monitor.state.success(231.7, 50.0, 12.0)
        monitor.storage.day_stats = Mock(
            return_value={
                "count": 1,
                "min": 231.7,
                "max": 231.7,
                "avg": 231.7,
            }
        )
        monitor.telegram.enabled = True
        monitor.telegram.send = Mock(return_value=99)
        monitor.telegram.edit = Mock()
        return monitor

    def test_existing_status_message_is_edited(self):
        monitor = self._telegram_monitor()
        monitor.storage.get_meta = Mock(
            side_effect=lambda key: (
                None
                if key
                in (
                    RECOVERY_ROTATION_PENDING_KEY,
                    "telegram_legacy_text_confirm_pending",
                )
                else "42"
            )
        )
        monitor.storage.set_meta = Mock()

        monitor.update_status()

        monitor.telegram.edit.assert_called_once()
        self.assertEqual(monitor.telegram.edit.call_args.args[0], 42)
        monitor.telegram.send.assert_not_called()
        monitor.storage.set_meta.assert_not_called()

    def test_message_not_modified_is_successful_update(self):
        monitor = self._telegram_monitor()
        monitor.storage.get_meta = Mock(
            side_effect=lambda key: (
                None
                if key
                in (
                    RECOVERY_ROTATION_PENDING_KEY,
                    "telegram_legacy_text_confirm_pending",
                )
                else "42"
            )
        )
        monitor.storage.set_meta = Mock()
        monitor.telegram.edit.side_effect = RuntimeError(
            "Bad Request: message is not modified"
        )

        monitor.update_status()

        monitor.telegram.send.assert_not_called()
        self.assertEqual(monitor.last_sent_voltage, 231.7)
        self.assertEqual(monitor.last_sent_connectivity, "online")
        self.assertGreater(monitor.last_telegram, 0)

    def test_minimum_edit_interval_throttles_status(self):
        monitor = self._telegram_monitor()
        monitor.last_sent_voltage = 231.7
        monitor.last_sent_connectivity = "online"
        monitor.last_telegram = APP.time.monotonic()
        self.assertFalse(monitor.telegram_due(240.0, "offline"))

    def test_update_offset_persistence(self):
        monitor = APP.Monitor(config())
        monitor.storage.get_meta = Mock(return_value="123")
        monitor.storage.set_meta = Mock()
        self.assertEqual(monitor.telegram_offset(), 123)
        monitor.remember_telegram_offset(124)
        monitor.storage.set_meta.assert_called_once_with(
            "telegram_update_offset", "124"
        )

    def test_command_acl_and_empty_message(self):
        monitor = APP.Monitor(
            config(
                telegram_token="token",
                telegram_chat_id="-100123",
                telegram_allowed_user_ids=("7",),
            )
        )
        monitor.telegram.send = Mock()
        denied = {
            "message": {
                "chat": {"id": -100123},
                "from": {"id": 8},
                "text": "/help",
            }
        }
        allowed = {
            "message": {
                "chat": {"id": -100123},
                "from": {"id": 7},
                "text": "/help",
            }
        }
        empty = {
            "message": {
                "chat": {"id": -100123},
                "from": {"id": 7},
                "text": "",
            }
        }
        monitor.handle_update(denied)
        monitor.handle_update(empty)
        monitor.telegram.send.assert_not_called()
        monitor.handle_update(allowed)
        monitor.telegram.send.assert_called_once()

    def test_availability_alert_is_sent_once_on_offline_transition(self):
        monitor = APP.Monitor(
            config(
                telegram_token="token",
                telegram_chat_id="-100123",
                availability_alerts_enabled=True,
            )
        )
        monitor.storage.initialize()
        monitor.telegram.send = Mock(return_value=1)
        monitor.shelly.read = Mock(side_effect=RuntimeError("unreachable"))
        monitor.storage.begin_outage = Mock(return_value=True)
        monitor.poll_cycle()
        monitor.poll_cycle()
        monitor.poll_cycle()
        monitor.poll_cycle()
        monitor.storage.begin_outage.assert_called_once()
        monitor.telegram.send.assert_called_once()
        self.assertIn("недоступен", monitor.telegram.send.call_args.args[0])

    def test_prolonged_outage_has_one_journal_entry_and_one_alert(self):
        """Repeated offline polls must not duplicate alerts or outages."""

        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "prolonged.sqlite3"
            monitor = APP.Monitor(
                config(
                    database_path=db_path,
                    telegram_token="token",
                    telegram_chat_id="123",
                    availability_alerts_enabled=True,
                )
            )
            monitor.storage.initialize()
            monitor.storage.add(APP.time.time() - 10, 235.7, 50.0)
            monitor.state.restore(APP.time.time() - 10, 235.7, 50.0)
            monitor.shelly.read = Mock(side_effect=RuntimeError("unavailable"))
            monitor.telegram.send = Mock(return_value=1)
            for _ in range(120):
                self.assertFalse(monitor.poll_cycle())
            self.assertEqual(monitor.storage.outage_total(), 1)
            self.assertIsNotNone(monitor.storage.open_outage_started())
            self.assertEqual(monitor.storage.latest()[1], 235.7)
            monitor.telegram.send.assert_called_once()
            message = monitor.telegram.send.call_args.args[0]
            self.assertIn("недоступен", message)
            self.assertNotIn("питание отключено", message.lower())
            with closing(monitor.storage.connect()) as db:
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM measurements").fetchone()[
                        0
                    ],
                    1,
                )
                self.assertEqual(
                    db.execute(
                        "SELECT COUNT(*) FROM measurements WHERE voltage=0"
                    ).fetchone()[0],
                    0,
                )

    def test_restarted_offline_monitor_does_not_repeat_outage_alert(self):
        """Restoring an open outage must not notify again on failed polls."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "restart.sqlite3"
            cfg = config(
                database_path=path,
                telegram_token="token",
                telegram_chat_id="123",
                availability_alerts_enabled=True,
            )
            original = APP.Monitor(cfg)
            original.storage.initialize()
            original.shelly.read = Mock(
                side_effect=RuntimeError("unavailable")
            )
            original.telegram.send = Mock(return_value=1)
            for _ in range(4):
                original.poll_cycle()
            self.assertEqual(original.storage.outage_total(), 1)
            original.telegram.send.assert_called_once()
            restarted = APP.Monitor(cfg)
            restarted.state.restore_outage(
                original.storage.open_outage_started(), 1
            )
            restarted.shelly.read = Mock(
                side_effect=RuntimeError("still unavailable")
            )
            restarted.telegram.send = Mock(return_value=2)
            for _ in range(20):
                self.assertFalse(restarted.poll_cycle())
            self.assertEqual(restarted.storage.outage_total(), 1)
            restarted.telegram.send.assert_not_called()

    def _recovery_monitor(self, path: Path):
        """Build a monitor with an open outage and mocked Telegram."""

        monitor = APP.Monitor(
            config(
                database_path=path,
                telegram_token="token",
                telegram_chat_id="123",
                telegram_status_chat_id="-100123",
                availability_alerts_enabled=True,
            )
        )
        monitor.storage.initialize()
        started = APP.time.time() - 60
        monitor.storage.begin_outage(started)
        monitor.state.restore_outage(started, 1)
        monitor.storage.bind_text_post(
            monitor.status_message_key(), 675, monitor.telegram.status_chat_id
        )
        monitor.shelly.read = Mock(return_value=(230.0, 50.0, 5.0))
        monitor.telegram.unpin = Mock()
        monitor.telegram.delete = Mock()
        monitor.telegram.send = Mock(return_value=900)
        monitor.telegram.edit = Mock()
        monitor.next_prune = APP.time.monotonic() + 1000
        return monitor

    def test_recovery_rotates_channel_status_message(self):
        """Replace the old status message after confirmed recovery."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recovery.sqlite3"
            monitor = self._recovery_monitor(path)
            monitor.poll_cycle()
            self.assertEqual(
                monitor.state.snapshot()["connectivity"], "recovering"
            )
            monitor.telegram.delete.assert_not_called()
            monitor.poll_cycle()
            self.assertEqual(
                monitor.state.snapshot()["connectivity"], "online"
            )
            monitor.telegram.unpin.assert_not_called()
            monitor.telegram.delete.assert_called_once_with(
                675, monitor.telegram.status_chat_id
            )
            self.assertEqual(
                monitor.storage.get_meta("telegram_status_message_id"), "900"
            )
            self.assertIsNotNone(monitor.last_recovery_duration)
            sent_text = monitor.telegram.send.call_args.args[0]
            self.assertIn("Связь с Shelly восстановлена", sent_text)
            self.assertNotIn("Питание восстановлено", sent_text)

    def test_recovery_publish_failure_blocks_ambiguous_retry(self):
        """Keep the prior status until an owner resolves a send failure."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recovery-send-failure.sqlite3"
            monitor = self._recovery_monitor(path)
            monitor.telegram.send.side_effect = [
                RuntimeError("network down"),
                901,
            ]
            monitor.poll_cycle()
            monitor.poll_cycle()
            self.assertEqual(
                monitor.storage.get_meta("telegram_status_message_id"), "675"
            )
            self.assertIsNotNone(
                monitor.storage.get_meta(RECOVERY_ROTATION_PENDING_KEY)
            )
            monitor.telegram.unpin.assert_not_called()
            monitor.telegram.delete.assert_not_called()
            monitor.update_status()
            self.assertEqual(monitor.telegram.send.call_count, 1)
            monitor.telegram.edit.assert_not_called()
            self.assertEqual(
                monitor.storage.get_meta("telegram_status_message_id"), "675"
            )
            self.assertIsNotNone(
                monitor.storage.get_meta(RECOVERY_ROTATION_PENDING_KEY)
            )
            self.assertTrue(
                monitor.storage.get_meta(
                    "telegram_legacy_text_confirm_pending"
                ).startswith("send:")
            )
            monitor.telegram.delete.assert_not_called()

    def test_recovery_send_uncertainty_survives_restart(self):
        """Never replay an uncertain send after a process restart."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recovery-retry-restart.sqlite3"
            original = self._recovery_monitor(path)
            original.telegram.send.side_effect = RuntimeError("unavailable")
            original.poll_cycle()
            original.poll_cycle()
            self.assertIsNotNone(
                original.storage.get_meta(RECOVERY_ROTATION_PENDING_KEY)
            )
            restarted = APP.Monitor(original.cfg)
            restarted.storage.initialize()
            restarted.state.success(230.0, 50.0, 5.0)
            restarted.telegram.send = Mock(return_value=902)
            restarted.telegram.unpin = Mock()
            restarted.telegram.delete = Mock()
            restarted.update_status()
            self.assertEqual(
                restarted.storage.get_meta("telegram_status_message_id"), "675"
            )
            restarted.telegram.send.assert_not_called()
            restarted.telegram.delete.assert_not_called()
            self.assertIsNotNone(
                restarted.storage.get_meta(RECOVERY_ROTATION_PENDING_KEY)
            )
            self.assertTrue(
                restarted.storage.get_meta(
                    "telegram_legacy_text_confirm_pending"
                ).startswith("send:")
            )

    def test_new_outage_cancels_pending_recovery_status_rotation(self):
        """Do not publish an outdated recovery after another disconnect."""

        with tempfile.TemporaryDirectory() as directory:
            monitor = self._recovery_monitor(
                Path(directory) / "recovery-cancel.sqlite3"
            )
            monitor.telegram.send.side_effect = RuntimeError("unavailable")
            monitor.poll_cycle()
            monitor.poll_cycle()
            self.assertIsNotNone(
                monitor.storage.get_meta(RECOVERY_ROTATION_PENDING_KEY)
            )
            monitor.state.error("offline again", offline_after=1)
            monitor.clear_voltage_event()
            self.assertIsNone(
                monitor.storage.get_meta(RECOVERY_ROTATION_PENDING_KEY)
            )
            monitor.telegram.send.reset_mock()
            monitor.update_status()
            monitor.telegram.send.assert_not_called()

    def test_recovery_publishes_before_deleting_previous_status(self):
        """Confirm the new post exists before cleanup begins."""

        with tempfile.TemporaryDirectory() as directory:
            monitor = self._recovery_monitor(
                Path(directory) / "recovery-order.sqlite3"
            )
            monitor.storage.set_meta("telegram_status_pinned_id", "675")
            order = []
            monitor.telegram.send.side_effect = lambda *a, **k: (
                order.append("send") or 900
            )
            monitor.telegram.unpin.side_effect = lambda *a, **k: (
                order.append("unpin")
            )
            monitor.telegram.delete.side_effect = lambda *a, **k: (
                order.append("delete")
            )
            monitor.poll_cycle()
            monitor.poll_cycle()
            self.assertEqual(order, ["send", "unpin", "delete"])
            self.assertEqual(
                monitor.storage.get_meta("telegram_status_message_id"), "900"
            )

    def test_confirmed_outage_clears_old_voltage_event(self):
        """Do not keep an old recovery header during a new outage."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "outage-event.sqlite3"
            monitor = APP.Monitor(config(database_path=path))
            monitor.storage.initialize()
            monitor.last_voltage_event = (
                "recovered",
                186.1,
                50.0,
                100.0,
                "L1",
            )
            monitor.storage.set_meta(
                "last_voltage_event",
                '{"kind":"recovered","voltage":186.1,'
                '"frequency":50.0,"timestamp":100.0}',
            )
            for _ in range(monitor.cfg.offline_after_failures):
                monitor.record_poll_failure(RuntimeError("unreachable"))
            self.assertIsNone(monitor.last_voltage_event)
            self.assertIsNone(monitor.storage.get_meta("last_voltage_event"))

    def test_secondary_outage_clears_matching_voltage_event(self):
        """Clear an L2 voltage header when L2 becomes unavailable."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "secondary-outage.sqlite3"
            monitor = APP.Monitor(
                config(database_path=path, shelly_meter_type="pro3em")
            )
            monitor.storage.initialize()
            monitor.last_voltage_event = ("low", 179.0, 50.0, 100.0, "L2")
            monitor.storage.set_meta(
                "last_voltage_event",
                '{"kind":"low","voltage":179.0,"frequency":50.0,'
                '"timestamp":100.0,"phase":"L2"}',
            )
            state = monitor.phase_states["L2"]
            for _ in range(monitor.cfg.offline_after_failures):
                monitor.record_secondary_failure(
                    "L2", state, RuntimeError("unreachable")
                )
            self.assertIsNone(monitor.last_voltage_event)
            self.assertIsNone(monitor.storage.get_meta("last_voltage_event"))

    def test_outages_command_uses_daily_journal(self):
        monitor = APP.Monitor(config())
        monitor.state.restore(100.0, 220.0, 50.0)
        monitor.storage.outage_stats = Mock(
            return_value={"count": 2, "duration": 3900.0}
        )
        with patch.object(
            reports, "outage_history", side_effect=APP.sqlite3.Error("fixture")
        ):
            text = monitor.command_text("/outages")
        self.assertIn("2", text)
        self.assertIn("1ч 5м", text)
        self.assertIn("Подтверждённая недоступность", text)
        self.assertIn("3 ошибок", text)
        self.assertIn("2 успешных опросов", text)

    def test_deleted_status_message_is_recreated(self):
        monitor = self._telegram_monitor()
        monitor.storage.get_meta = Mock(
            side_effect=lambda key: (
                None
                if key
                in {
                    "telegram_legacy_text_confirm_pending",
                    RECOVERY_ROTATION_PENDING_KEY,
                }
                else "42"
            )
        )
        monitor.storage.set_meta = Mock()
        monitor.storage.reserve_text_post = Mock(return_value="fixture-token")
        monitor.storage.bind_text_post = Mock()
        monitor.storage.delete_meta = Mock()
        monitor.telegram.edit.side_effect = RuntimeError(
            "message to edit not found"
        )

        monitor.update_status()

        monitor.telegram.send.assert_called_once()
        monitor.storage.bind_text_post.assert_called_once_with(
            "telegram_message_id",
            99,
            monitor.telegram.status_chat_id,
            pending_token="fixture-token",
            mark=None,
        )


class RestartObservabilityTests(unittest.TestCase):
    """Restore persisted outage observability after process restart."""

    def test_initialize_restores_last_closed_outage_with_open_outage(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "data.sqlite3"
            storage = APP.Storage(path, "Europe/Kyiv")
            storage.initialize()
            self.assertTrue(storage.begin_outage(100.0))
            self.assertEqual(storage.end_outage(140.0), 40.0)
            self.assertTrue(storage.begin_outage(200.0))
            monitor = APP.Monitor(config(database_path=path))
            with patch.object(APP, "start_health_server"):
                monitor.initialize()
            snap = monitor.state.snapshot()
            self.assertEqual(snap["outage_count"], 2)
            self.assertEqual(snap["connectivity"], "offline")
            self.assertEqual(snap["offline_since"], 200.0)
            self.assertEqual(snap["last_outage_duration"], 40.0)


class CliTests(unittest.TestCase):
    """Validate config-independent CLI commands."""

    def test_version_does_not_load_runtime_config(self):
        with (
            patch.object(sys, "argv", ["app.py", "version"]),
            patch.object(
                APP,
                "load_config",
                side_effect=AssertionError("config must not load"),
            ),
            patch("builtins.print") as printer,
        ):
            result = APP.main()
        self.assertEqual(result, 0)
        expected = (
            (Path(__file__).resolve().parents[1] / "VERSION")
            .read_text()
            .strip()
        )
        printer.assert_called_once_with(expected)

    def test_db_check_does_not_load_shelly_config(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "existing.sqlite3"
            storage = APP.Storage(path, "Europe/Kyiv")
            storage.initialize()
            with (
                patch.object(sys, "argv", ["app.py", "db-check"]),
                patch.dict(
                    os.environ, {"DATABASE_PATH": str(path)}, clear=False
                ),
                patch.object(
                    APP,
                    "load_config",
                    side_effect=AssertionError("config must not load"),
                ),
                patch("builtins.print") as printer,
            ):
                result = APP.main()
            self.assertEqual(result, 0)
            printer.assert_called_once_with("ok")

    def test_telegram_discover_lists_chat_without_exposing_token(self):
        cfg = config(telegram_token="secret-token")
        updates = [
            {
                "update_id": 12,
                "message": {
                    "chat": {
                        "id": 12345,
                        "type": "private",
                        "first_name": "User",
                    },
                    "text": "/start",
                },
            }
        ]
        with (
            patch.object(
                APP.Telegram, "get_me", return_value={"username": "bot"}
            ),
            patch.object(APP.Telegram, "call", return_value=updates),
            patch("builtins.print") as printer,
        ):
            result = self_checks.telegram_discover(cfg)
        payload = json.loads(printer.call_args.args[0])
        self.assertEqual(result, 0)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["chats"][0]["chat_id"], "12345")
        self.assertNotIn("secret-token", printer.call_args.args[0])

    def test_telegram_discover_waits_when_no_updates(self):
        cfg = config(telegram_token="secret-token")
        with (
            patch.object(
                APP.Telegram, "get_me", return_value={"username": "bot"}
            ),
            patch.object(APP.Telegram, "call", return_value=[]),
            patch("builtins.print") as printer,
        ):
            result = self_checks.telegram_discover(cfg)
        payload = json.loads(printer.call_args.args[0])
        self.assertEqual(result, 2)
        self.assertEqual(payload["status"], "waiting_for_update")
        self.assertEqual(payload["chats"], [])

    def test_db_check_missing_database_is_fail_closed_and_read_only(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "missing.sqlite3"
            with (
                patch.object(sys, "argv", ["app.py", "db-check"]),
                patch.dict(
                    os.environ, {"DATABASE_PATH": str(path)}, clear=False
                ),
                patch.object(
                    APP,
                    "load_config",
                    side_effect=AssertionError("config must not load"),
                ),
                patch("sys.stderr"),
            ):
                result = APP.main()
            self.assertEqual(result, 2)
            self.assertFalse(path.exists())


class DoctorTests(unittest.TestCase):
    """Validate partial diagnostics during a real-world Shelly outage."""

    def test_doctor_continues_when_shelly_is_offline(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = config(database_path=Path(directory) / "doctor.sqlite3")
            with (
                patch.object(
                    APP.ShellyClient,
                    "read",
                    side_effect=RuntimeError("offline"),
                ),
                patch("builtins.print") as printer,
            ):
                result = self_checks.doctor(cfg)
            payload = json.loads(printer.call_args.args[0])
            self.assertEqual(result, 2)
            self.assertEqual(payload["shelly"]["status"], "error")
            self.assertEqual(payload["sqlite"]["status"], "ok")
            self.assertEqual(payload["sqlite"]["quick_check"], "ok")
            self.assertEqual(payload["telegram"]["status"], "disabled")


class ConnectivityStateTests(unittest.TestCase):
    """Protect outage hysteresis and last-good restoration."""

    def test_offline_and_recovery_hysteresis(self):
        state = runtime_state.RuntimeState()
        state.success(230.0, 50.0, 10.0, recovery_after=2)
        self.assertEqual(state.snapshot()["connectivity"], "online")
        state.error("one", offline_after=3)
        state.error("two", offline_after=3)
        self.assertEqual(state.snapshot()["connectivity"], "online")
        state.error("three", offline_after=3)
        self.assertEqual(state.snapshot()["connectivity"], "offline")
        state.success(231.0, 50.0, 9.0, recovery_after=2)
        self.assertEqual(state.snapshot()["connectivity"], "recovering")
        state.success(232.0, 50.0, 8.0, recovery_after=2)
        snap = state.snapshot()
        self.assertEqual(snap["connectivity"], "online")
        self.assertEqual(snap["outage_count"], 1)

    def test_restore_keeps_last_good_without_marking_online(self):
        state = runtime_state.RuntimeState()
        state.restore(123.0, 219.5, 50.0)
        snap = state.snapshot()
        self.assertEqual(snap["last_success"], 123.0)
        self.assertEqual(snap["voltage"], 219.5)
        self.assertEqual(snap["connectivity"], "starting")

    def test_storage_latest(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = APP.Storage(
                Path(directory) / "data.sqlite3", "Europe/Kyiv"
            )
            storage.initialize()
            self.assertIsNone(storage.latest())
            storage.add(10.0, 220.0, 50.0)
            storage.add(20.0, 221.0, 49.9)
            self.assertEqual(storage.latest(), (20.0, 221.0, 49.9))

    def test_offline_status_hides_last_valid_sample(self):
        state = runtime_state.RuntimeState()
        state.restore(1793435408.0, 214.0, 50.0)
        state.error("unreachable", offline_after=1)
        storage = Mock()
        text = message_text.status_text(state, storage, config())
        self.assertIn("Shelly: недоступен", text)
        self.assertNotIn("214.0 V", text)
        self.assertNotIn("50.00 Hz", text)
        self.assertIn("Последние данные", text)

    def test_multiphase_status_hides_offline_voltage_then_recovers(self):
        monitor = APP.Monitor(config(recovery_after_successes=2))
        monitor.state.restore(1793435408.0, 214.0, 50.0)
        monitor.state.error("unreachable", offline_after=1)
        monitor.storage.day_stats = Mock(
            return_value={"count": 1, "min": 214.0, "max": 214.0, "avg": 214.0}
        )
        text = message_text.multiphase_status_text(monitor)
        self.assertIn("🔴 L: недоступна", text)
        self.assertNotIn("L: 214.0 V", text)
        monitor.state.success(228.5, 50.0, 4.0, recovery_after=2)
        text = message_text.multiphase_status_text(monitor)
        self.assertIn("🟡 L: 228.5 V (восстанавливается)", text)

    def test_readiness_distinguishes_offline_from_liveness(self):
        monitor = APP.Monitor(config())
        monitor.state.restore(1793435408.0, 214.0, 50.0)
        monitor.state.error("unreachable", offline_after=1)
        code, payload = health_server.readiness(monitor)
        self.assertEqual(code, 503)
        self.assertEqual(payload["reason"], "shelly offline")
        self.assertEqual(payload["connectivity"], "offline")

    def test_metrics_keep_recovering_sample_live(self):
        monitor = APP.Monitor(config(recovery_after_successes=2))
        monitor.state.restore(1793435408.0, 214.0, 50.0)
        monitor.state.error("unreachable", offline_after=1)
        monitor.state.success(228.5, 50.0, 4.0, recovery_after=2)
        monitor.storage.outage_stats = Mock(
            return_value={"count": 1, "duration": 30.0}
        )
        metrics = health_server.metrics_text(monitor)
        self.assertIn("shelly_voltage_volts 228.5", metrics)
        self.assertIn("shelly_frequency_hz 50.0", metrics)
        self.assertIn('shelly_connectivity{state="recovering"} 1', metrics)

    def test_cold_start_blackout_reports_shelly_offline(self):
        monitor = APP.Monitor(config())
        monitor.state.error("unreachable", offline_after=1)
        code, payload = health_server.readiness(monitor)
        self.assertEqual(code, 503)
        self.assertEqual(payload["reason"], "shelly offline")
        self.assertEqual(payload["connectivity"], "offline")
        self.assertNotIn("age", payload)

    def test_metrics_expose_connectivity(self):
        monitor = APP.Monitor(config())
        monitor.state.restore(1793435408.0, 214.0, 50.0)
        monitor.state.error("unreachable", offline_after=1)
        monitor.storage.outage_stats = Mock(
            return_value={"count": 1, "duration": 30.0}
        )
        metrics = health_server.metrics_text(monitor)
        self.assertIn('shelly_connectivity{state="offline"} 1', metrics)
        self.assertIn("shelly_voltage_volts NaN", metrics)
        self.assertIn("shelly_frequency_hz NaN", metrics)
        self.assertIn('shelly_voltage_volts{phase="L1"} NaN', metrics)
        self.assertIn("shelly_outages_total 1", metrics)
        self.assertIn("shelly_outages_today 1", metrics)
        self.assertIn("shelly_outage_duration_today_seconds 30.000", metrics)
        self.assertIn("Legacy name for Shelly connectivity losses", metrics)
        self.assertIn("not electricity downtime", metrics)
        self.assertIn("shelly_connectivity_losses_total 1", metrics)
        self.assertIn("shelly_connectivity_losses_today 1", metrics)
        self.assertIn(
            "shelly_connectivity_loss_duration_today_seconds 30.000",
            metrics,
        )


def shelly_config_values() -> dict[str, object]:
    """Return default Shelly device values used by tests."""

    return {
        "shelly_host": "192.0.2.10",
        "shelly_meter_type": "pro_em50",
        "em1_id": 0,
        "shelly_user": "admin",
        "shelly_password": "",
        "shelly_timeout": 4.0,
        "phase_l2_host": "",
        "phase_l2_em1_id": 0,
        "phase_l2_user": "admin",
        "phase_l2_password": "",
        "phase_l3_host": "",
        "phase_l3_em1_id": 0,
        "phase_l3_user": "admin",
        "phase_l3_password": "",
    }


def telegram_config_values() -> dict[str, object]:
    """Return default Telegram values used by tests."""

    return {
        "telegram_token": "",
        "telegram_chat_id": "",
        "telegram_status_chat_id": "",
        "telegram_interval": 60.0,
        "telegram_min_edit_interval": 15.0,
        "telegram_allowed_user_ids": (),
        "telegram_admin_user_ids": (),
        "persist_update_offset": True,
        "telegram_silent_default": True,
        "telegram_language": "ru",
        "telegram_quiet_start_hour": 23,
        "telegram_quiet_end_hour": 7,
        "voltage_notification_cooldown_min": 5,
        "voltage_status_edit_window_min": 10,
    }


def monitor_config_values() -> dict[str, object]:
    """Return storage, health, and connectivity values used by tests."""

    return {
        "poll_interval": 10.0,
        "significant_change": 0.5,
        "retention_days": 90,
        "database_path": Path("/tmp/svt-test.sqlite3"),
        "timezone": "Europe/Kyiv",
        "health_host": "127.0.0.1",
        "health_port": 8080,
        "stale_after": 45.0,
        "offline_after_failures": 3,
        "recovery_after_successes": 2,
        "offline_log_interval": 300.0,
    }


def alert_config_values() -> dict[str, object]:
    """Return alert, summary, and backup values used by tests."""

    return {
        "low_voltage_alert_enabled": True,
        "low_voltage_alert_v": 180.0,
        "low_voltage_recovery_v": 185.0,
        "availability_alerts_enabled": False,
        "alerts_enabled": False,
        "voltage_instability_enabled": True,
        "warning_low": 207.0,
        "warning_high": 253.0,
        "critical_low": 190.0,
        "critical_high": 255.0,
        "alert_dwell_sec": 15.0,
        "alert_recovery_dwell_sec": 30.0,
        "daily_summary_enabled": True,
        "daily_summary_hour": 22,
        "daily_summary_minute": 55,
        "backup_dir": Path("/tmp"),
        "telegram_pin_status": False,
    }


def config(**overrides):
    """Build a complete test configuration from small setting groups."""

    values = shelly_config_values()
    values.update(telegram_config_values())
    values.update(monitor_config_values())
    values.update(alert_config_values())
    values.update(overrides)
    return APP.Config(**values)


class AdvancedFeatureTests(unittest.TestCase):
    """Validate multi-phase, analytics, export and operational features."""

    def test_schema_v2_migrates_all_rows_to_l1(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "v2.sqlite3"
            with closing(APP.sqlite3.connect(path)) as db, db:
                db.executescript("""
                    CREATE TABLE measurements(id INTEGER PRIMARY KEY, ts REAL,
                        voltage REAL, frequency REAL);
                    CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
                    INSERT INTO meta VALUES('schema_version','2');
                    INSERT INTO measurements VALUES(1,1,220,50);
                    CREATE TABLE outages(
                        id INTEGER PRIMARY KEY, started_at REAL,
                        ended_at REAL);
                    INSERT INTO outages VALUES(1,1,2);
                """)
            storage = APP.Storage(path, "Europe/Kyiv")
            storage.initialize()
            with closing(APP.sqlite3.connect(path)) as db, db:
                self.assertEqual(
                    db.execute("SELECT phase FROM measurements").fetchone()[0],
                    "L1",
                )
                self.assertEqual(
                    db.execute("SELECT phase FROM outages").fetchone()[0], "L1"
                )
                self.assertEqual(storage.get_meta("schema_version"), "3")

    def test_single_voltage_phase_hides_unused_lines(self):
        monitor = APP.Monitor(config())
        monitor.state.restore(APP.time.time(), 220.0, 50.0)
        monitor.storage.day_stats = Mock(
            return_value={"count": 1, "min": 220.0, "max": 220.0, "avg": 220.0}
        )
        text = message_text.multiphase_status_text(monitor)
        self.assertIn("L: 220.0 V", text)
        self.assertNotIn("L2", text)
        self.assertNotIn("L3", text)

    def test_recent_recovery_banner_is_temporarily_visible(self):
        """Keep the recovered label for only thirty minutes."""

        monitor = APP.Monitor(config())
        with patch.object(APP.time, "time", return_value=1000.0):
            monitor.state.success(225.9, 50.0, 1.0, recovery_after=1)
        stats = {"count": 5, "min": 117.5, "max": 251.5, "avg": 219.0}
        monitor.storage.day_stats = Mock(return_value=stats)
        monitor.last_recovery_duration = 354 * 60
        monitor.last_recovery_at = 1000.0
        expected = APP.tr(
            monitor.language,
            "power_recovered",
            duration=duration_text(354 * 60, monitor.language),
        )
        with patch.object(APP.time, "time", return_value=1100.0):
            monitor.state.success(225.9, 50.0, 1.0)
            status = message_text.multiphase_status_text(monitor)
        self.assertIn(expected, status)

    def test_old_recovery_banner_does_not_stay_forever(self):
        """Keep outages in history without advertising a stale recovery."""

        monitor = APP.Monitor(config())
        with patch.object(APP.time, "time", return_value=1000.0):
            monitor.state.success(225.9, 50.0, 1.0, recovery_after=1)
        stats = {"count": 5, "min": 117.5, "max": 251.5, "avg": 219.0}
        monitor.storage.day_stats = Mock(return_value=stats)
        monitor.last_recovery_duration = 354 * 60
        monitor.last_recovery_at = 1000.0
        expected = APP.tr(
            monitor.language,
            "power_recovered",
            duration=duration_text(354 * 60, monitor.language),
        )
        with patch.object(APP.time, "time", return_value=2800.0):
            status = message_text.multiphase_status_text(monitor)
        self.assertNotIn(expected, status)
        self.assertEqual(monitor.last_recovery_duration, 354 * 60)

    def test_pro3em_poll_persists_three_phases_with_same_cycle(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pro3em.sqlite3"
            monitor = APP.Monitor(
                config(database_path=path, shelly_meter_type="pro3em")
            )
            monitor.storage.initialize()
            monitor.shelly.read_phases = Mock(
                return_value={
                    "L1": (230.0, 50.0, 4.0),
                    "L2": (231.0, 50.0, 4.0),
                    "L3": (232.0, 50.0, 4.0),
                }
            )
            monitor.next_prune = APP.time.monotonic() + 1000

            self.assertTrue(monitor.poll_cycle())

            with closing(APP.sqlite3.connect(path)) as db, db:
                rows = db.execute(
                    "SELECT phase, voltage, ts FROM measurements "
                    "ORDER BY phase"
                ).fetchall()
            self.assertEqual([row[0] for row in rows], ["L1", "L2", "L3"])
            self.assertEqual([row[1] for row in rows], [230.0, 231.0, 232.0])
            self.assertEqual(len({row[2] for row in rows}), 1)

    def test_pro3em_component_error_never_persists_measurements(self):
        """A shared meter fault rejects the entire three-phase cycle."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "failed-pro3em.sqlite3"
            monitor = APP.Monitor(
                config(database_path=path, shelly_meter_type="pro3em")
            )
            monitor.storage.initialize()
            monitor.shelly.rpc = Mock(
                return_value={
                    "a_voltage": 230.0,
                    "a_freq": 50.0,
                    "b_voltage": 231.0,
                    "b_freq": 50.0,
                    "c_voltage": 232.0,
                    "c_freq": 50.0,
                    "errors": ["power_meter_failure"],
                }
            )
            self.assertFalse(monitor.poll_cycle())
            with closing(APP.sqlite3.connect(path)) as db:
                count = db.execute(
                    "SELECT COUNT(*) FROM measurements"
                ).fetchone()[0]
            self.assertEqual(count, 0)

    def test_l2_poll_is_stored_separately(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "phase.sqlite3"
            monitor = APP.Monitor(
                config(database_path=path, shelly_meter_type="pro3em")
            )
            monitor.storage.initialize()
            monitor.phase_clients["L2"].read = Mock(
                return_value=(221.5, 50.0, 4.0)
            )
            self.assertTrue(monitor.poll_secondary_phase("L2"))
            self.assertEqual(monitor.storage.latest("L2")[1], 221.5)
            self.assertIsNone(monitor.storage.latest("L1"))

    def test_low_voltage_requires_dwell(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "low-dwell.sqlite3"
            monitor = APP.Monitor(
                config(
                    database_path=path,
                    telegram_token="token",
                    telegram_chat_id="123",
                    alert_dwell_sec=15.0,
                )
            )
            monitor.storage.initialize()
            monitor.telegram.quiet_now = Mock(return_value=False)
            monitor.replace_voltage_status = Mock(return_value=True)
            ticks = iter((100.0, 114.0, 115.0))
            with patch.object(
                APP.time,
                "monotonic",
                side_effect=lambda: next(ticks, 115.0),
            ):
                monitor.maybe_low_voltage_alert(179.0, 50.0)
                monitor.maybe_low_voltage_alert(178.0, 50.0)
                monitor.maybe_low_voltage_alert(177.0, 50.0)
            monitor.replace_voltage_status.assert_called_once()
            self.assertEqual(monitor.last_voltage_event[0], "low")

    def test_chart_and_csv_exports(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db_path = root / "data.sqlite3"
            storage = APP.Storage(db_path, "Europe/Kyiv")
            storage.initialize()
            now = APP.time.time()
            for index in range(12):
                storage.add(now - (11 - index) * 60, 215.0 + index, 50.0, "L1")
            png = root / "chart.png"
            csv_path = root / "export.csv"
            points = chart_png(db_path, "L1", 1, png)
            rows = export_csv(db_path, "L1", now - 3600, csv_path)
            self.assertGreaterEqual(points, 2)
            self.assertTrue(png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertEqual(rows, 12)
            self.assertIn("voltage_v", csv_path.read_text().splitlines()[0])

    def test_service_snapshot_clearly_labels_offline_cached_voltage(self):
        """Never present historical voltage as a current JSON reading."""

        monitor = APP.Monitor(config(stale_after=45.0))
        with patch.object(APP.time, "time", return_value=1000.0):
            monitor.state.success(235.7, 50.0, 3.0)
        with patch.object(APP.time, "time", return_value=1010.0):
            monitor.state.error("unreachable", offline_after=1)
            snapshot = health_server.service_snapshot(monitor)
        self.assertEqual(snapshot["voltage"], 235.7)
        self.assertEqual(snapshot["frequency"], 50.0)
        self.assertIsNone(snapshot["live_voltage"])
        self.assertIsNone(snapshot["live_frequency"])
        self.assertEqual(snapshot["sample_age_seconds"], 10.0)
        self.assertTrue(snapshot["sample_is_stale"])

    def test_service_snapshot_freshness_and_recovery(self):
        """Expose only readings which are connected and recent enough."""

        monitor = APP.Monitor(config(stale_after=45.0))
        first = health_server.service_snapshot(monitor)
        self.assertIsNone(first["sample_age_seconds"])
        self.assertTrue(first["sample_is_stale"])
        with patch.object(APP.time, "time", return_value=1000.0):
            monitor.state.success(230.0, 50.0, 3.0)
        with patch.object(APP.time, "time", return_value=1001.0):
            fresh = health_server.service_snapshot(monitor)
        self.assertEqual(fresh["live_voltage"], 230.0)
        self.assertEqual(fresh["live_frequency"], 50.0)
        self.assertFalse(fresh["sample_is_stale"])
        with patch.object(APP.time, "time", return_value=1050.0):
            old = health_server.service_snapshot(monitor)
        self.assertIsNone(old["live_voltage"])
        self.assertTrue(old["sample_is_stale"])
        with patch.object(APP.time, "time", return_value=1051.0):
            monitor.state.error("unreachable", offline_after=1)
            monitor.state.success(231.5, 50.0, 3.0, recovery_after=2)
            recovered = health_server.service_snapshot(monitor)
        self.assertEqual(recovered["connectivity"], "recovering")
        self.assertEqual(recovered["live_voltage"], 231.5)
        self.assertFalse(recovered["sample_is_stale"])

    def test_monitoring_http_responses_disable_caching(self):
        """Never let proxies reuse stale monitoring values."""

        for content_type in (
            "application/json",
            "text/plain",
            "text/html; charset=utf-8",
        ):
            with self.subTest(content_type=content_type):
                handler = Mock()
                health_server.HealthHandler.reply(
                    handler, 200, "OK", content_type
                )
                headers = {
                    call.args[0]: call.args[1]
                    for call in handler.send_header.call_args_list
                }
                self.assertEqual(
                    headers["Cache-Control"], "no-store, max-age=0"
                )
                self.assertEqual(headers["Pragma"], "no-cache")
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(headers["X-Frame-Options"], "DENY")
                self.assertEqual(headers["Content-Length"], "2")
                handler.wfile.write.assert_called_once_with(b"OK")

    def test_local_dashboard_has_restrictive_content_policy(self):
        """Keep the local dashboard script-free and unframeable."""

        handler = Mock()
        health_server.HealthHandler.reply(
            handler, 200, "<p>Local</p>", "text/html; charset=utf-8"
        )
        headers = {
            call.args[0]: call.args[1]
            for call in handler.send_header.call_args_list
        }
        policy = headers["Content-Security-Policy"]
        self.assertIn("default-src 'none'", policy)
        self.assertIn("style-src 'unsafe-inline'", policy)
        self.assertIn("frame-ancestors 'none'", policy)
        self.assertNotIn("script-src 'unsafe-inline'", policy)
        handler.send_response.assert_called_once_with(200)

    def test_json_monitoring_has_no_html_content_policy(self):
        """Do not add HTML-only security policy to data endpoints."""

        handler = Mock()
        health_server.HealthHandler.reply(
            handler, 503, "{}", "application/json"
        )
        names = [call.args[0] for call in handler.send_header.call_args_list]
        self.assertNotIn("Content-Security-Policy", names)
        handler.send_response.assert_called_once_with(503)

    def test_dashboard_hides_stale_voltage_while_offline(self):
        monitor = APP.Monitor(config(recovery_after_successes=2))
        monitor.state.restore(APP.time.time(), 230.0, 50.0)
        monitor.state.error("unreachable", offline_after=1)
        rows = health_server.dashboard_rows(monitor)
        self.assertEqual(rows[0]["state"], "offline")
        self.assertIsNone(rows[0]["voltage"])
        monitor.state.success(228.5, 50.0, 4.0, recovery_after=2)
        rows = health_server.dashboard_rows(monitor)
        self.assertEqual(rows[0]["state"], "recovering")
        self.assertEqual(rows[0]["voltage"], 228.5)

    def test_dashboard_rejects_aged_online_measurement(self):
        """An old online sample must never be shown as live voltage."""

        monitor = APP.Monitor(config(stale_after=45.0))
        with patch.object(APP.time, "time", return_value=1000.0):
            monitor.state.success(235.7, 50.0, 2.0)
        with patch.object(APP.time, "time", return_value=1050.0):
            rows = health_server.dashboard_rows(monitor)
        self.assertEqual(rows[0]["state"], "stale")
        self.assertIsNone(rows[0]["voltage"])
        self.assertEqual(rows[0]["sample_age_seconds"], 50.0)
        page = health_server.dashboard_html("test", rows)
        self.assertNotIn("235.7 V", page)
        self.assertIn("Last valid sample: 50 seconds ago", page)

    def test_dashboard_uses_independent_fresh_phase_values(self):
        """A stale L2 must not hide a fresh L1 or L3 on Pro 3EM."""

        monitor = APP.Monitor(config(shelly_meter_type="pro3em"))
        with patch.object(APP.time, "time", return_value=1000.0):
            for phase, voltage in (("L1", 228.0), ("L2", 230.0)):
                monitor.phase_states[phase].success(voltage, 50.0, 2.0)
        with patch.object(APP.time, "time", return_value=1100.0):
            monitor.phase_states["L1"].success(229.0, 50.0, 2.0)
            monitor.phase_states["L3"].success(231.0, 50.0, 2.0)
            rows = health_server.dashboard_rows(monitor)
        self.assertEqual(
            [item["voltage"] for item in rows], [229.0, None, 231.0]
        )
        self.assertEqual(
            [item["state"] for item in rows], ["online", "stale", "online"]
        )

    def test_dashboard_displays_unknown_without_valid_sample(self):
        """No sample must display unknown, not synthetic zero voltage."""

        monitor = APP.Monitor(config())
        rows = health_server.dashboard_rows(monitor)
        self.assertIsNone(rows[0]["voltage"])
        page = health_server.dashboard_html("test", rows)
        self.assertIn("No valid measurement yet", page)
        self.assertNotIn("0.0 V", page)

    def test_dashboard_html_has_responsive_accessible_phase_cards(self):
        """Keep the local dashboard usable without external scripts."""

        cards = [
            {
                "phase": "L1",
                "state": "online",
                "voltage": 230.5,
                "frequency": 50.0,
                "sample_age_seconds": 4.0,
            },
            {
                "phase": "L2",
                "state": "offline",
                "voltage": None,
                "frequency": None,
                "sample_age_seconds": 80.0,
            },
        ]
        page = health_server.dashboard_html("Local meter", cards)
        self.assertIn('name="viewport"', page)
        self.assertIn("<main>", page)
        self.assertIn('class="status status-online"', page)
        self.assertIn('class="status status-offline"', page)
        self.assertIn("230.5", page)
        self.assertIn("Frequency: 50.00 Hz", page)
        self.assertIn("Frequency: —", page)
        self.assertIn("Last valid sample: 1 minute ago", page)

    def test_dashboard_html_escapes_dynamic_labels(self):
        """Never inject phase names or heading text into HTML markup."""

        row = {
            "phase": "<em>Phase name</em>",
            "state": "invalid<state>",
            "voltage": None,
        }
        page = health_server.dashboard_html("<b>Dashboard</b>", [row])
        self.assertIn("&lt;b&gt;Dashboard&lt;/b&gt;", page)
        self.assertIn("&lt;em&gt;Phase name&lt;/em&gt;", page)
        self.assertNotIn("<b>Dashboard</b>", page)
        self.assertNotIn("<em>Phase name", page)
        self.assertIn("Unknown", page)

    def test_dashboard_hides_stale_frequency_with_voltage(self):
        """Frequency must not look current after a stale voltage sample."""

        monitor = APP.Monitor(config(stale_after=45.0))
        with patch.object(APP.time, "time", return_value=1000.0):
            monitor.state.success(230.0, 50.0, 3.0)
        with patch.object(APP.time, "time", return_value=1050.0):
            rows = health_server.dashboard_rows(monitor)
        self.assertIsNone(rows[0]["voltage"])
        self.assertIsNone(rows[0]["frequency"])
        page = health_server.dashboard_html("meter", rows)
        self.assertIn("Frequency: —", page)
        self.assertNotIn("50.00 Hz", page)

    def test_quality_and_dashboard_are_phase_aware(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "q.sqlite3"
            storage = APP.Storage(path, "Europe/Kyiv")
            storage.initialize()
            now = APP.time.time()
            for value in (170.0, 200.0, 230.0, 260.0):
                storage.add(now, value, 50.0, "L1")
            q = quality_stats(path, "L1", now - 10, 207, 190, 253)
            self.assertEqual(q["samples"], 4)
            self.assertEqual(q["below_critical"], 1)
            monitor = APP.Monitor(
                config(database_path=path, shelly_meter_type="pro3em")
            )
            monitor.state.restore(now, 230.0, 50.0)
            page = health_server.dashboard_html(
                "test", health_server.dashboard_rows(monitor)
            )
            self.assertIn("L1", page)
            self.assertIn("L2", page)
            self.assertIn("L3", page)

    def test_daily_summary_is_sent_once_per_day(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "summary.sqlite3"
            monitor = APP.Monitor(
                config(
                    database_path=path,
                    telegram_token="token",
                    telegram_chat_id="123",
                    daily_summary_hour=0,
                    daily_summary_minute=0,
                )
            )
            monitor.storage.initialize()
            monitor.storage.add(APP.time.time(), 220.0, 50.0, "L1")
            monitor.telegram.send = Mock(return_value=1)
            monitor.maybe_daily_summary()
            monitor.maybe_daily_summary()
            monitor.telegram.send.assert_called_once()

    def test_maintenance_persists_and_suppresses_low_alert(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "maint.sqlite3"
            monitor = APP.Monitor(
                config(
                    database_path=path,
                    telegram_token="token",
                    telegram_chat_id="123",
                    alert_dwell_sec=0,
                )
            )
            monitor.storage.initialize()
            monitor.telegram.send = Mock(return_value=1)
            monitor.set_maintenance(60)
            monitor.maybe_low_voltage_alert(170.0, 50.0)
            monitor.telegram.send.assert_not_called()
            self.assertGreater(
                float(monitor.storage.get_meta("maintenance_until")),
                APP.time.time(),
            )

    def test_audit_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "audit.sqlite3"
            storage = APP.Storage(path, "Europe/Kyiv")
            storage.initialize()
            storage.audit_setting("7", "quiet_start", "23", "22")
            row = storage.audit_recent(1)[0]
            self.assertEqual(row[1:], ("7", "quiet_start", "23", "22"))

    def test_single_phase_ignores_legacy_secondary_hosts(self):
        monitor = APP.Monitor(
            config(
                phase_l2_host="192.0.2.20",
                phase_l2_user="phase2",
                phase_l2_password="secret2",
            )
        )
        self.assertEqual(tuple(monitor.phase_clients), ("L1",))
        self.assertEqual(monitor.cfg.phase_l2_host, "192.0.2.20")
        self.assertEqual(monitor.phase_labels(), "L")

    def test_file_upload_is_silent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "x.csv"
            path.write_text("a,b\n1,2\n")
            telegram = APP.Telegram(
                config(telegram_token="token", telegram_chat_id="123")
            )
            response = Mock()
            response.json.return_value = {
                "ok": True,
                "result": {"message_id": 3},
            }
            telegram.api_session.post = Mock(return_value=response)
            telegram.send_document(path, "test")
            data = telegram.api_session.post.call_args.kwargs["data"]
            self.assertEqual(data["disable_notification"], "true")

    def test_pin_and_device_health_use_read_only_calls(self):
        telegram = APP.Telegram(
            config(
                telegram_token="token",
                telegram_chat_id="123",
                telegram_status_chat_id="-1009",
            )
        )
        telegram.call = Mock(return_value={})
        telegram.pin(77)
        payload = telegram.call.call_args.args[1]
        self.assertTrue(payload["disable_notification"])
        telegram.unpin(77)
        method, payload = telegram.call.call_args.args
        self.assertEqual(method, "unpinChatMessage")
        self.assertEqual(payload["message_id"], 77)
        telegram.clear_reply_markup(77)
        method, payload = telegram.call.call_args.args
        self.assertEqual(method, "editMessageReplyMarkup")
        self.assertEqual(payload["reply_markup"], {"inline_keyboard": []})
        client = APP.ShellyClient(config())
        client.rpc = Mock(
            side_effect=[
                {"model": "SPEM", "ver": "2.1.1", "mac": "x"},
                {"uptime": 123, "unixtime": APP.time.time()},
            ]
        )
        result = client.device_health()
        self.assertEqual(result["firmware"], "2.1.1")
        self.assertEqual(
            client.rpc.call_args_list[0].args[0], "Shelly.GetDeviceInfo"
        )

    def test_settings_offer_all_supported_shelly_models(self):
        monitor = APP.Monitor(config())
        keyboard = monitor.settings_keyboard("meter")["inline_keyboard"]
        callbacks = {
            button["callback_data"] for row in keyboard for button in row
        }
        expected = {
            "cfg:set:device:meter_em50",
            "cfg:set:device:meter_em_gen3",
            "cfg:set:device:meter_pm_mini_gen3",
            "cfg:set:device:meter_plus_pm_mini",
            "cfg:set:device:meter_plus_1pm",
            "cfg:set:device:meter_1pm_gen3",
            "cfg:set:device:meter_1pm_gen4",
            "cfg:set:device:meter_1pm_mini_gen3",
            "cfg:set:device:meter_1pm_mini_gen4",
            "cfg:set:device:meter_pro3em",
        }
        self.assertTrue(expected.issubset(callbacks))

    def test_each_single_phase_model_can_be_selected_and_persisted(self):
        actions = {
            "meter_em_gen3": "em_gen3",
            "meter_pm_mini_gen3": "pm_mini_gen3",
            "meter_plus_pm_mini": "plus_pm_mini",
            "meter_plus_1pm": "plus_1pm",
            "meter_1pm_gen3": "1pm_gen3",
            "meter_1pm_gen4": "1pm_gen4",
            "meter_1pm_mini_gen3": "1pm_mini_gen3",
            "meter_1pm_mini_gen4": "1pm_mini_gen4",
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "models.sqlite3"
            monitor = APP.Monitor(config(database_path=path))
            monitor.storage.initialize()
            for action, meter_type in actions.items():
                with self.subTest(meter_type=meter_type):
                    monitor.update_setting(action, "7")
                    self.assertEqual(monitor.meter_type, meter_type)
                    self.assertIsInstance(monitor.shelly, APP.RpcMeterClient)
                    self.assertEqual(
                        monitor.shelly.rpc_method, APP.METER_RPC[meter_type]
                    )
                    self.assertEqual(
                        monitor.storage.get_meta(
                            "telegram_setting_meter_type"
                        ),
                        meter_type,
                    )

    def test_admin_can_select_pro3em_backend_from_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "meter-settings.sqlite3"
            monitor = APP.Monitor(config(database_path=path))
            monitor.storage.initialize()

            monitor.update_setting("meter_pro3em", "7")

            self.assertEqual(monitor.meter_type, "pro3em")
            self.assertIsInstance(monitor.shelly, APP.Pro3EMClient)
            self.assertEqual(set(monitor.phase_states), {"L1", "L2", "L3"})
            self.assertEqual(
                monitor.storage.get_meta("telegram_setting_meter_type"),
                "pro3em",
            )
            keyboard = monitor.settings_keyboard("meter")["inline_keyboard"]
            data = [
                button["callback_data"] for row in keyboard for button in row
            ]
            self.assertIn("cfg:set:device:meter_em50", data)
            self.assertIn("cfg:set:device:meter_pro3em", data)
            self.assertIn("Shelly Pro 3EM", monitor.settings_text())

    def test_runtime_settings_reload_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "restart-settings.sqlite3"
            storage = APP.Storage(path, "Europe/Kyiv")
            storage.initialize()
            storage.set_meta("telegram_setting_meter_type", "pro3em")
            storage.set_meta("telegram_setting_silent", "0")
            storage.set_meta("telegram_setting_status_edit_window", "5")

            monitor = APP.Monitor(config(database_path=path))
            with patch.object(APP, "start_health_server"):
                monitor.initialize()

            self.assertEqual(monitor.meter_type, "pro3em")
            self.assertIsInstance(monitor.shelly, APP.Pro3EMClient)
            self.assertFalse(monitor.telegram.silent_default)
            self.assertEqual(monitor.status_edit_window_min, 5)
            self.assertEqual(set(monitor.phase_states), {"L1", "L2", "L3"})

    def test_new_notification_settings_apply_at_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.sqlite3"
            monitor = APP.Monitor(config(database_path=path))
            monitor.storage.initialize()
            monitor.update_setting("daily_toggle", "7")
            monitor.update_setting("dailyhour_inc", "7")
            monitor.update_setting("availability_toggle", "7")
            monitor.update_setting("pin_toggle", "7")
            monitor.update_setting("dwell_inc", "7")
            monitor.update_setting("cooldown_10", "7")
            monitor.update_setting("editwindow_3", "7")
            self.assertFalse(monitor.daily_summary_enabled)
            self.assertEqual(monitor.daily_summary_hour, 23)
            self.assertTrue(monitor.availability_alerts_enabled)
            self.assertTrue(monitor.pin_status)
            self.assertEqual(monitor.alert_dwell, 20.0)
            self.assertEqual(monitor.notification_cooldown_min, 10)
            self.assertEqual(monitor.status_edit_window_min, 3)

    def test_pin_toggle_applies_to_existing_status(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pin-setting.sqlite3"
            monitor = APP.Monitor(
                config(
                    database_path=path,
                    telegram_token="token",
                    telegram_chat_id="123",
                    telegram_status_chat_id="-1009",
                )
            )
            monitor.storage.initialize()
            monitor.storage.set_meta("telegram_status_message_id", "77")
            monitor.telegram.pin = Mock()
            monitor.telegram.unpin = Mock()
            monitor.update_setting("pin_toggle", "7")
            self.assertTrue(monitor.pin_status)
            monitor.telegram.pin.assert_called_once_with(
                77, monitor.telegram.status_chat_id
            )
            monitor.update_setting("pin_toggle", "7")
            self.assertFalse(monitor.pin_status)
            monitor.telegram.unpin.assert_called_once_with(
                77, monitor.telegram.status_chat_id
            )

    def test_channel_status_has_no_inline_buttons(self):
        monitor = APP.Monitor(
            config(
                telegram_token="token",
                telegram_chat_id="123",
                telegram_status_chat_id="-1009",
            )
        )
        self.assertIsNone(monitor.status_keyboard())

    def test_prune_rolls_up_old_raw_samples_first(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "retention.sqlite3"
            monitor = APP.Monitor(config(database_path=path, retention_days=1))
            monitor.storage.initialize()
            old = APP.time.time() - 2 * 86400
            monitor.storage.add(old, 210.0, 50.0, "L1")
            monitor.next_prune = 0
            monitor.maybe_prune()
            with closing(APP.sqlite3.connect(path)) as db, db:
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM measurements").fetchone()[
                        0
                    ],
                    0,
                )
                self.assertEqual(
                    db.execute(
                        "SELECT COUNT(*) FROM hourly_aggregates"
                    ).fetchone()[0],
                    1,
                )

    def test_telegram_poll_recovery_resets_only_failure_streak(self):
        """Keep historic failures while reporting restored Telegram polling."""

        with tempfile.TemporaryDirectory() as directory:
            monitor = APP.Monitor(
                config(database_path=Path(directory) / "poll.sqlite3")
            )
            monitor.storage.initialize()
            monitor.telegram.updates = Mock(
                side_effect=[RuntimeError("network unavailable"), []]
            )
            stopped = Mock()
            stopped.is_set.side_effect = [False, False, True]
            with (
                patch.object(APP, "STOP", stopped),
                patch.object(APP.time, "monotonic", return_value=123.0),
            ):
                monitor.command_loop()
                watchdog = health_server.service_snapshot(monitor)["watchdog"]
                metrics = health_server.metrics_text(monitor)
            self.assertEqual(watchdog["telegram_failures"], 1)
            self.assertEqual(watchdog["telegram_consecutive_failures"], 0)
            self.assertEqual(watchdog["telegram_poll_success_age_seconds"], 0)
            self.assertIn("shelly_telegram_consecutive_failures 0", metrics)
            self.assertIn(
                "shelly_telegram_poll_success_age_seconds 0.000", metrics
            )

    def test_telegram_poll_failure_streak_before_first_success(self):
        """Expose an ongoing outage without implying a successful poll."""

        with tempfile.TemporaryDirectory() as directory:
            monitor = APP.Monitor(
                config(database_path=Path(directory) / "failed.sqlite3")
            )
            monitor.storage.initialize()
            monitor.telegram.updates = Mock(
                side_effect=RuntimeError("network unavailable")
            )
            stopped = Mock()
            stopped.is_set.side_effect = [False, False, True]
            with patch.object(APP, "STOP", stopped):
                monitor.command_loop()
            watchdog = health_server.service_snapshot(monitor)["watchdog"]
            self.assertEqual(watchdog["telegram_failures"], 2)
            self.assertEqual(watchdog["telegram_consecutive_failures"], 2)
            self.assertIsNone(watchdog["telegram_poll_success_age_seconds"])
            self.assertIn(
                "shelly_telegram_poll_success_age_seconds NaN",
                health_server.metrics_text(monitor),
            )

    def test_three_phase_live_readings_hide_offline_voltage(self):
        """Offline L2 must not appear as a current 3EM measurement."""

        monitor = APP.Monitor(config(shelly_meter_type="pro3em"))
        with patch.object(APP.time, "time", return_value=1000.0):
            for phase, voltage in (
                ("L1", 229.0),
                ("L2", 231.0),
                ("L3", 233.0),
            ):
                monitor.phase_states[phase].success(voltage, 50.0, 3.0)
        with patch.object(APP.time, "time", return_value=1010.0):
            monitor.phase_states["L2"].error("offline", offline_after=1)
            snapshot = health_server.service_snapshot(monitor)
        phases = snapshot["phases"]
        self.assertEqual(phases["L2"]["voltage"], 231.0)
        self.assertIsNone(phases["L2"]["live_voltage"])
        self.assertIsNone(phases["L2"]["live_frequency"])
        self.assertTrue(phases["L2"]["sample_is_stale"])
        self.assertEqual(phases["L2"]["sample_age_seconds"], 10.0)
        self.assertEqual(phases["L1"]["live_voltage"], 229.0)
        self.assertEqual(phases["L3"]["live_voltage"], 233.0)

    def test_three_phase_recovery_and_age_boundaries(self):
        """Only fresh recovered phase values are safe as live telemetry."""

        monitor = APP.Monitor(config(shelly_meter_type="pro3em"))
        with patch.object(APP.time, "time", return_value=1000.0):
            monitor.phase_states["L2"].success(225.0, 50.0, 3.0)
        with patch.object(APP.time, "time", return_value=1050.0):
            aged = health_server.service_snapshot(monitor)["phases"]["L2"]
        self.assertIsNone(aged["live_voltage"])
        self.assertTrue(aged["sample_is_stale"])
        with patch.object(APP.time, "time", return_value=1060.0):
            monitor.phase_states["L2"].error("offline", offline_after=1)
            monitor.phase_states["L2"].success(
                226.5, 49.9, 3.0, recovery_after=2
            )
            recovered = health_server.service_snapshot(monitor)["phases"]["L2"]
        self.assertEqual(recovered["connectivity"], "recovering")
        self.assertEqual(recovered["live_voltage"], 226.5)
        self.assertEqual(recovered["live_frequency"], 49.9)
        self.assertFalse(recovered["sample_is_stale"])

    def test_unconfigured_phase_snapshot_remains_compatible(self):
        """An absent phase must not invent an electrical measurement."""

        monitor = APP.Monitor(config(shelly_meter_type="pro_em50"))
        snapshot = health_server.service_snapshot(monitor)["phases"]
        self.assertEqual(snapshot["L2"], {"connectivity": "not_configured"})
        self.assertEqual(snapshot["L3"], {"connectivity": "not_configured"})

    def test_phase_metrics_and_watchdog(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "metrics.sqlite3"
            monitor = APP.Monitor(config(database_path=path))
            monitor.storage.initialize()
            monitor.state.restore(APP.time.time(), 222.0, 50.0)
            text = health_server.metrics_text(monitor)
            self.assertIn('shelly_phase_configured{phase="L1"} 1', text)
            self.assertIn('shelly_phase_configured{phase="L2"} 0', text)
            snap = health_server.service_snapshot(monitor)
            self.assertEqual(
                snap["phases"]["L2"]["connectivity"], "not_configured"
            )
            self.assertIn("loop_age", snap["watchdog"])


class OutageInterpretationTests(unittest.TestCase):
    """Avoid calling Shelly connectivity gaps confirmed electrical cuts."""

    def test_reports_explain_connectivity_only(self):
        """Show the explanation in all supported languages and reports."""

        with tempfile.TemporaryDirectory() as directory:
            monitor = APP.Monitor(
                config(database_path=Path(directory) / "outage.sqlite3")
            )
            monitor.storage.initialize()
            # Freeze at local noon: a real midnight moves the outage to
            # yesterday while the daily summary starts a new local day.
            local = datetime.fromtimestamp(
                APP.time.time(), ZoneInfo(monitor.cfg.timezone)
            )
            now = local.replace(
                hour=12, minute=0, second=0, microsecond=0
            ).timestamp()
            with patch.object(APP.time, "time", return_value=now):
                monitor.storage.add(now, 223.0, 50.0)
                monitor.storage.begin_outage(now - 70)
                monitor.storage.end_outage(now - 30)
                phrases = {
                    "ru": "недоступность Shelly",
                    "uk": "недоступність Shelly",
                    "en": "Shelly connectivity gaps",
                }
                for language, phrase in phrases.items():
                    with self.subTest(language=language):
                        monitor.language = language
                        for report in (
                            monitor.outage_history_text(),
                            monitor.outage_fallback_text("L1"),
                            monitor.daily_summary_text(),
                        ):
                            self.assertIn(phrase, report)


if __name__ == "__main__":
    unittest.main()


class DigestShellyHandler(BaseHTTPRequestHandler):
    """Tiny local Shelly stand-in that asks for Digest authorization."""

    def do_GET(self):
        """Challenge unsigned requests and answer signed ones."""

        if not self.headers.get("Authorization", "").startswith("Digest "):
            self.server.challenges += 1
            self.send_response(401)
            self.send_header(
                "WWW-Authenticate",
                'Digest realm="shelly", nonce="abc123", algorithm=SHA-256, '
                'qop="auth"',
            )
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.server.signed += 1
        body = json.dumps({"voltage": 229.9, "freq": 50.0}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        """Keep test output quiet."""
