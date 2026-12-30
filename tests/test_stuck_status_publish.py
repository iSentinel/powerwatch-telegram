"""Tests for unblocking a status send that Telegram never confirmed.

They cover three parts: a clear Telegram refusal removes the send marker
at once, administrators get one private warning when the marker stays too
long, and /status_reconcile lets an administrator remove it by hand.
Telegram is fully mocked; the database is a temporary SQLite file.
"""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import Mock, patch

from test_app import APP

import telegram_client
from telegram_client import TelegramPhotoRejected, TelegramSendRefused

PENDING = "telegram_graphic_publish_pending"
ROTATION = "telegram_recovery_rotation_pending_at"
METHODS = (
    "status_message_key",
    "legacy_confirmation_pending",
    "new_post_must_wait",
    "ready_for_new_post",
    "send_confirmed_text_post",
    "status_media_kind",
    "send_graphic_candidate",
    "publish_graphic_status",
    "_publish_graphic_status_locked",
    "note_failed_graphic_publish",
    "maybe_alert_stuck_publish",
    "send_admin_alert",
    "handle_status_reconcile",
)


def response(status: int, payload: dict) -> Mock:
    """Build a fake HTTP response with a JSON body."""

    fake = Mock(status_code=status)
    fake.json.return_value = payload
    return fake


class RefusalClassificationTests(unittest.TestCase):
    """Only a clear 4xx answer counts as 'nothing was posted'."""

    def test_upload_answers(self):
        """Sort upload answers into rejected, refused and unknown."""

        refused = {"ok": False, "error_code": 429, "description": "slow"}
        with self.assertRaises(TelegramSendRefused):
            telegram_client.telegram_upload_message_id(
                refused, 429, "sendPhoto"
            )
        bad = {"ok": False, "error_code": 400, "description": "bad"}
        with self.assertRaises(TelegramPhotoRejected):
            telegram_client.telegram_upload_message_id(bad, 400, "sendPhoto")
        with self.assertRaises(TelegramSendRefused):
            telegram_client.telegram_upload_message_id(
                bad, 400, "sendDocument"
            )
        for payload in (
            {"ok": False, "error_code": 502, "description": "gateway"},
            {"ok": False, "description": "no code"},
            {"ok": False, "error_code": True},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(RuntimeError) as caught:
                    telegram_client.telegram_upload_message_id(
                        payload, 502, "sendPhoto"
                    )
                self.assertNotIsInstance(caught.exception, TelegramSendRefused)
        ok = {"ok": True, "result": {"message_id": 7}}
        self.assertEqual(
            telegram_client.telegram_upload_message_id(ok, 200, "x"), 7
        )

    def test_api_call_answers(self):
        """sendMessage and other calls use the same 4xx rule."""

        telegram = SimpleNamespace(rate_limit_delay=lambda data: 0.0)
        call = MethodType(APP.Telegram._call_with_retry, telegram)
        telegram._post = Mock(return_value={"ok": False, "error_code": 403})
        with self.assertRaises(TelegramSendRefused):
            call("sendMessage", {})
        telegram._post = Mock(return_value={"ok": False, "error_code": 500})
        with self.assertRaises(RuntimeError) as caught:
            call("sendMessage", {})
        self.assertNotIsInstance(caught.exception, TelegramSendRefused)


class StuckPublishTests(unittest.TestCase):
    """Exercise the real methods against a temporary database."""

    def setUp(self):
        """Create a fresh database, a fake Telegram and a fake monitor."""

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        card = Path(folder.name) / "status.png"
        card.write_bytes(bytes.fromhex("89504e470d0a1a0a") + b"test")
        self.storage = APP.Storage(
            Path(folder.name) / "db.sqlite3", "Europe/Kyiv"
        )
        self.storage.initialize()
        telegram = Mock(enabled=True, status_chat_id="-100123")
        telegram.send_status_photo.return_value = 556
        self.monitor = SimpleNamespace(
            cfg=SimpleNamespace(
                telegram_power_notice_channel="",
                telegram_status_chat_id="-100123",
                telegram_admin_user_ids=("11", "22"),
            ),
            language="en",
            config_lock=threading.RLock(),
            status_publish_lock=threading.RLock(),
            storage=self.storage,
            telegram=telegram,
            graphic_status_media=Mock(return_value=(card, "Caption")),
            delete_previous_voltage_status=Mock(),
            ensure_status_pinned=Mock(),
            stuck_publish_seen_at=None,
            stuck_publish_alerted=None,
        )
        for name in METHODS:
            method = MethodType(getattr(APP.Monitor, name), self.monitor)
            setattr(self.monitor, name, method)

    def stuck(self):
        """Store a bound photo 101 with an unconfirmed replacement send."""

        self.storage.set_meta("telegram_status_message_id", "101")
        self.storage.set_meta(
            "telegram_status_media_identity", "photo:-100123:101"
        )
        self.storage.set_meta(PENDING, "-100123:101")
        self.storage.set_meta(ROTATION, "1797416356.9")

    def test_refusal_clears_marker_and_retry_publishes(self):
        """A 4xx answer posts nothing, so the next try must go ahead."""

        telegram = self.monitor.telegram
        telegram.send_status_photo.side_effect = [
            TelegramSendRefused("Telegram API error 429"),
            556,
        ]
        self.assertFalse(self.monitor.publish_graphic_status("Grid"))
        self.assertIsNone(self.storage.get_meta(PENDING))
        self.assertTrue(self.monitor.publish_graphic_status("Grid"))
        self.assertEqual(
            self.storage.get_meta("telegram_status_message_id"), "556"
        )
        self.assertEqual(telegram.send_status_photo.call_count, 2)

    def test_unknown_result_keeps_marker(self):
        """A timeout may have posted, so the marker must stay."""

        self.monitor.telegram.send_status_photo.side_effect = RuntimeError(
            "Telegram file upload failed: ReadTimeout"
        )
        self.assertFalse(self.monitor.publish_graphic_status("Grid"))
        self.assertEqual(self.storage.get_meta(PENDING), "-100123:new")
        self.assertFalse(self.monitor.publish_graphic_status("Grid"))
        self.monitor.telegram.send_status_photo.assert_called_once()

    def test_new_post_waits_while_telegram_fails(self):
        """Nothing is sent or marked until Telegram answers again."""

        telegram = self.monitor.telegram
        telegram.get_me.side_effect = [
            RuntimeError("Telegram API error 502"),
            {"id": 1},
        ]
        self.assertFalse(self.monitor.publish_graphic_status("Grid"))
        telegram.send_status_photo.assert_not_called()
        self.assertIsNone(self.storage.get_meta(PENDING))
        self.assertTrue(self.monitor.publish_graphic_status("Grid"))
        telegram.send_status_photo.assert_called_once()

    def test_text_post_waits_while_telegram_fails(self):
        """A text post follows the same rule and leaves no marker."""

        telegram = self.monitor.telegram
        telegram.send.return_value = 557
        telegram.get_me.side_effect = [
            RuntimeError("Telegram transport error: ReadTimeout"),
            {"id": 1},
        ]
        args = ("Grid", "telegram_status_message_id", "-100123")
        with self.assertRaises(RuntimeError):
            self.monitor.send_confirmed_text_post(*args)
        telegram.send.assert_not_called()
        self.assertEqual(self.monitor.send_confirmed_text_post(*args), 557)

    def test_alert_once_after_wait(self):
        """Warn every administrator once, and again only for a new marker."""

        self.stuck()
        send = self.monitor.telegram.send
        clock = APP.STUCK_PUBLISH_ALERT_SECONDS
        with patch.object(APP.time, "monotonic", return_value=1000.0):
            self.monitor.maybe_alert_stuck_publish()
        send.assert_not_called()
        with patch.object(APP.time, "monotonic", return_value=1000 + clock):
            self.monitor.maybe_alert_stuck_publish()
            self.monitor.maybe_alert_stuck_publish()
        self.assertEqual(
            [kwargs["chat_id"] for _, kwargs in send.call_args_list],
            ["11", "22"],
        )
        self.assertIn("/status_reconcile 101", send.call_args.args[0])
        self.storage.delete_meta(PENDING)
        self.monitor.maybe_alert_stuck_publish()
        self.assertIsNone(self.monitor.stuck_publish_seen_at)
        self.assertIsNone(self.monitor.stuck_publish_alerted)

    def test_reconcile_needs_matching_post(self):
        """A wrong number or no argument keeps the marker."""

        self.stuck()
        for parts in (["/status_reconcile"], ["/status_reconcile", "100"]):
            with self.subTest(parts=parts):
                self.monitor.handle_status_reconcile("11", parts)
                self.assertEqual(self.storage.get_meta(PENDING), "-100123:101")
                text = self.monitor.telegram.send.call_args.args[0]
                self.assertIn("Currently expected: 101", text)

    def test_reconcile_clears_only_send_marker(self):
        """The recovery replacement stays queued for the next cycle."""

        self.stuck()
        self.monitor.handle_status_reconcile(
            "11", ["/status_reconcile", "101"]
        )
        self.assertIsNone(self.storage.get_meta(PENDING))
        self.assertEqual(self.storage.get_meta(ROTATION), "1797416356.9")
        send = self.monitor.telegram.send
        self.assertIn("Marker cleared", send.call_args.args[0])
        self.assertEqual(send.call_args.kwargs["chat_id"], "11")

    def test_reconcile_command_is_private_admin_only(self):
        """The command is routed only from an administrator's private chat."""

        handler = MethodType(
            APP.Monitor.handle_private_admin_message, self.monitor
        )
        self.monitor.is_admin = lambda user: user == "11"
        self.monitor.handle_status_reconcile = Mock()
        message = {
            "chat": {"type": "private", "id": 11},
            "from": {"id": 11},
            "text": "/status_reconcile 101",
        }
        self.assertTrue(handler(message))
        self.monitor.handle_status_reconcile.assert_called_once()
        message = {**message, "chat": {"type": "private", "id": 33}}
        message["from"] = {"id": 33}
        self.assertFalse(handler(message))


if __name__ == "__main__":
    unittest.main()
