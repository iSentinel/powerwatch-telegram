"""Verify a source-only editMessageMedia transport without Telegram traffic."""

from __future__ import annotations

import inspect
import json
import tempfile
import threading
import unittest
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from test_app import APP, config

from status_publisher import plan_graphic_status_action
from telegram_client import TelegramPhotoRateLimited, TelegramPhotoRejected


class GraphicChannelMediaTransportTests(unittest.TestCase):
    """Do not publish, duplicate or edit a real channel during QA."""

    def setUp(self):
        """Construct one fake Telegram bot and one tiny PNG."""

        self.bot = APP.Telegram(
            config(telegram_token="test-only", telegram_chat_id="-100123")
        )
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.card = Path(self.temp.name) / "card.png"
        self.card.write_bytes(bytes.fromhex("89504e470d0a1a0a") + b"test")

    def response(self, payload: object, status: int = 200) -> None:
        """Return one fake Telegram JSON object from the upload."""

        result = Mock(status_code=status)
        result.json.return_value = payload
        self.bot.api_session.post = Mock(return_value=result)

    def test_edit_existing_channel_message_without_new_post(self):
        """Use multipart editMessageMedia with a verified unchanged ID."""

        self.response(
            {
                "ok": True,
                "result": {
                    "message_id": 811,
                    "chat": {"id": -100123},
                    "photo": [{"file_id": "test-photo"}],
                    "caption": "План YASNO",
                },
            }
        )
        self.assertTrue(
            self.bot.edit_photo(811, self.card, "План YASNO", "-100123")
        )
        self.bot.api_session.post.assert_called_once()
        call = self.bot.api_session.post.call_args
        self.assertTrue(call.args[0].endswith("/editMessageMedia"))
        self.assertEqual(call.kwargs["data"]["chat_id"], "-100123")
        self.assertEqual(call.kwargs["data"]["message_id"], "811")
        self.assertEqual(
            call.kwargs["data"]["media"],
            json.dumps(
                {
                    "type": "photo",
                    "media": "attach://photo",
                    "caption": "План YASNO",
                },
                ensure_ascii=False,
            ),
        )
        upload = call.kwargs["files"]["photo"]
        self.assertEqual(upload[0], "card.png")
        self.assertEqual(upload[2], "image/png")

    def test_media_rate_limit_defers_retry_and_caption(self):
        """Preserve the caption and wait for the full server retry delay."""

        limited = {"error_code": 429, "parameters": {"retry_after": 125}}
        self.response(limited, status=429)
        request = self.bot.api_session.post
        monitor = SimpleNamespace(telegram=self.bot)
        sleep = patch.object(APP.time, "sleep", return_value=None)
        self.addCleanup(sleep.stop)
        sleeper = sleep.start()
        with (
            patch.object(APP.time, "monotonic", return_value=100.0),
            self.assertRaises(RuntimeError),
        ):
            APP.Monitor.edit_graphic_photo(
                monitor, 811, self.card, "Fallback", "photo"
            )
        request.assert_called_once()
        with patch.object(APP.time, "monotonic", return_value=224.0):
            with self.assertRaises(RuntimeError):
                self.bot.edit_photo(811, self.card, "", "-100123")
            with self.assertRaises(RuntimeError):
                self.bot.edit_photo_caption(811, "Fallback", "-100123")
        request.assert_called_once()
        self.response(
            {
                "ok": True,
                "result": {
                    "message_id": 811,
                    "chat": {"id": -100123},
                    "photo": [{"file_id": "test-photo"}],
                },
            }
        )
        with patch.object(APP.time, "monotonic", return_value=225.0):
            self.assertTrue(self.bot.edit_photo(811, self.card, "", "-100123"))
        sleeper.assert_not_called()

    def test_http_rate_limit_survives_malformed_json(self):
        """Honor an HTTP 429 even when its response body cannot be parsed."""

        self.response(None, status=429)
        request = self.bot.api_session.post
        request.return_value.json.side_effect = ValueError("invalid JSON")
        with (
            patch.object(APP.time, "monotonic", return_value=100.0),
            self.assertRaises(TelegramPhotoRateLimited),
        ):
            self.bot.edit_photo(811, self.card, "", "-100123")
        self.assertEqual(self.bot.photo_edit_retry_at, 101.0)
        request.assert_called_once()

    def test_missing_target_never_defaults_to_public_chat(self):
        """A future caller must provide a message ID and explicit chat."""

        self.bot.api_session.post = Mock()
        for id_, chat in ((0, "-100123"), (True, "-100123"), (7, "")):
            with (
                self.subTest(id=id_, chat=chat),
                self.assertRaises(ValueError),
            ):
                self.bot.edit_photo(id_, self.card, "Forecast", chat)
        self.bot.api_session.post.assert_not_called()

    def test_invalid_png_and_symlink_are_rejected_before_network(self):
        """A bogus image cannot reach an authenticated Telegram API call."""

        self.bot.api_session.post = Mock()
        corrupt = Path(self.temp.name) / "invalid.png"
        corrupt.write_bytes(b"not-a-valid-image")
        linked = Path(self.temp.name) / "link.png"
        linked.symlink_to(self.card)
        for path in (corrupt, linked):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.bot.edit_photo(811, path, "Caption", "-100123")
        self.bot.api_session.post.assert_not_called()

    def test_media_and_caption_limits_are_fail_closed(self):
        """Do not send over-limit photos or more than 1024 caption chars."""

        self.bot.api_session.post = Mock()
        with self.assertRaises(ValueError):
            self.bot.edit_photo(811, self.card, "x" * 1025, "-100123")
        large = Path(self.temp.name) / "too-large.png"
        with large.open("wb") as file:
            file.truncate(10_000_001)
        with self.assertRaises(ValueError):
            self.bot.edit_photo(811, large, "Forecast", "-100123")
        self.bot.api_session.post.assert_not_called()

    def test_rejected_or_malformed_api_reply_does_not_claim_success(self):
        """Errors stay redacted; the transport cannot create new posts."""

        for payload in (
            {"ok": False, "error_code": 400, "description": "secret"},
            {"ok": True, "result": {"message_id": 812}},
            {"ok": True, "result": True},
            [],
        ):
            with self.subTest(payload=repr(payload)):
                self.response(payload)
                with self.assertRaises(RuntimeError) as failure:
                    self.bot.edit_photo(811, self.card, "Forecast", "-100123")
                self.assertNotIn("secret", str(failure.exception))
                self.bot.api_session.post.assert_called_once()

    def test_repeated_identical_media_edit_keeps_stable_message(self):
        """Telegram no-op edit is success, not a reason to replace the post."""

        self.response(
            {
                "ok": False,
                "error_code": 400,
                "description": "Bad Request: message is not modified",
            }
        )
        self.assertFalse(
            self.bot.edit_photo(811, self.card, "Same card", "-100123")
        )
        self.bot.api_session.post.assert_called_once()

    def test_media_response_must_match_destination_chat(self):
        """Refuse to mark an edit successful for a different channel."""

        self.response(
            {
                "ok": True,
                "result": {"message_id": 811, "chat": {"id": -100999}},
            }
        )
        with self.assertRaisesRegex(RuntimeError, "unexpected edited chat"):
            self.bot.edit_photo(811, self.card, "Card", "-100123")

    def test_ambiguous_success_is_not_a_verified_photo(self):
        """Never persist photo identity from a text or malformed reply."""

        valid = {
            "message_id": 811,
            "chat": {"id": -100123},
            "photo": [{"file_id": "photo-fixture"}],
            "caption": "Card",
        }
        for missing in ("chat", "photo", "caption"):
            with self.subTest(missing=missing):
                self.response(
                    {
                        "ok": True,
                        "result": {
                            key: value
                            for key, value in valid.items()
                            if key != missing
                        },
                    }
                )
                with self.assertRaises(RuntimeError):
                    self.bot.edit_photo(811, self.card, "Card", "-100123")

    def test_blank_channel_target_rejected_before_network(self):
        """Whitespace is never an acceptable media destination."""

        self.bot.api_session.post = Mock()
        with self.assertRaises(ValueError):
            self.bot.edit_photo(811, self.card, "Card", "   ")
        self.bot.api_session.post.assert_not_called()

    def test_future_public_photo_send_respects_sound_policy(self):
        """Explicit public photo sends use the intended chat and cooldown."""

        self.response({"ok": True, "result": {"message_id": 930}})
        self.bot.quiet_now = Mock(return_value=False)
        posted = self.bot.send_status_photo(
            self.card, "Current grid", "-100456", notify=True
        )
        self.assertEqual(posted, 930)
        call = self.bot.api_session.post.call_args
        self.assertTrue(call.args[0].endswith("/sendPhoto"))
        self.assertEqual(call.kwargs["data"]["chat_id"], "-100456")
        self.assertEqual(call.kwargs["data"]["disable_notification"], "false")

    def test_future_public_photo_send_is_quiet_during_quiet_hours(self):
        """Quiet hours override any requested audible photo alert."""

        self.response({"ok": True, "result": {"message_id": 930}})
        self.bot.quiet_now = Mock(return_value=True)
        self.bot.send_status_photo(
            self.card, "Grid status", "-100456", notify=True
        )
        self.assertEqual(
            self.bot.api_session.post.call_args.kwargs["data"][
                "disable_notification"
            ],
            "true",
        )

    def test_future_public_photo_never_defaults_to_private_chat(self):
        """Reject an empty destination before calling Telegram."""

        self.bot.api_session.post = Mock()
        for channel, caption in (("", "Grid"), ("  ", "")):
            with self.subTest(channel=channel), self.assertRaises(ValueError):
                self.bot.send_status_photo(self.card, caption, channel)
        self.bot.api_session.post.assert_not_called()

    def test_status_photo_sends_without_caption(self):
        """Blank captions are omitted from the outgoing photo request."""

        self.response({"ok": True, "result": {"message_id": 930}})
        self.assertEqual(
            self.bot.send_status_photo(self.card, "", "-100456"), 930
        )
        data = self.bot.api_session.post.call_args.kwargs["data"]
        self.assertNotIn("caption", data)

    def test_photo_rejection_requires_matching_http_and_api_errors(self):
        """Only an explicit bad request permits text after an upload."""

        for status, code in ((400, 400), (502, 400), (400, 429)):
            with self.subTest(status=status, code=code):
                self.response({"ok": False, "error_code": code}, status)
                with self.assertRaises(RuntimeError) as error:
                    self.bot.send_status_photo(self.card, "", "-100456")
                self.assertEqual(
                    isinstance(error.exception, TelegramPhotoRejected),
                    (status, code) == (400, 400),
                )

    def test_photo_edit_clears_caption(self):
        """Telegram can omit a blank caption in the edited photo receipt."""

        self.response(
            {
                "ok": True,
                "result": {
                    "message_id": 811,
                    "chat": {"id": -100123},
                    "photo": [{"file_id": "photo"}],
                },
            }
        )
        self.assertTrue(self.bot.edit_photo(811, self.card, "", "-100123"))
        data = self.bot.api_session.post.call_args.kwargs["data"]
        self.assertEqual(json.loads(data["media"])["caption"], "")

    def test_current_status_loop_does_not_publish_photos_yet(self):
        """Source-only transport must not silently activate public photos."""

        source = self.live_status_source()
        self.assertNotIn("self.telegram.send_status_photo(", source)
        self.assertIn("self.graphic_channel_opted_in(", source)

    def media_monitor(self, initial: dict) -> tuple[object, dict]:
        """Build a storage-only monitor without production components."""

        state = dict(initial)
        storage = Mock()
        storage.get_meta.side_effect = state.get
        storage.set_meta.side_effect = state.__setitem__
        monitor = SimpleNamespace(
            storage=storage,
            telegram=SimpleNamespace(status_chat_id="-100123"),
            status_message_key=lambda: "telegram_status_message_id",
        )
        return monitor, state

    def test_status_media_kind_is_unknown_for_legacy_text(self):
        """Never infer photo or text from an unbound old message ID."""

        monitor, state = self.media_monitor(
            {"telegram_status_message_id": "101"}
        )
        self.assertEqual(APP.Monitor.status_media_kind(monitor), "unknown")
        self.assertNotIn("telegram_status_media_identity", state)

    def test_status_media_kind_stays_bound_to_same_message(self):
        """Known text or photo format survives a restart with the same ID."""

        monitor, _ = self.media_monitor({"telegram_status_message_id": "101"})
        APP.Monitor.record_status_media_kind(monitor, 101, "text", "-100123")
        self.assertEqual(APP.Monitor.status_media_kind(monitor), "text")
        APP.Monitor.record_status_media_kind(monitor, 101, "photo", "-100123")
        self.assertEqual(APP.Monitor.status_media_kind(monitor), "photo")

    def test_rotated_message_does_not_inherit_old_media_kind(self):
        """A prior photo marker cannot affect a newly created text status."""

        monitor, state = self.media_monitor(
            {
                "telegram_status_message_id": "102",
                "telegram_status_media_identity": "photo:-100123:101",
            }
        )
        self.assertEqual(APP.Monitor.status_media_kind(monitor), "unknown")
        state["telegram_status_message_id"] = "101"
        self.assertEqual(APP.Monitor.status_media_kind(monitor), "photo")

    def test_status_format_write_rejects_unpersisted_identity(self):
        """Never record an ID before Telegram and SQLite agree on it."""

        monitor, state = self.media_monitor(
            {"telegram_status_message_id": "101"}
        )
        for message_id, kind in (
            (102, "photo"),
            (0, "photo"),
            (True, "text"),
            (101, "video"),
        ):
            with (
                self.subTest(message_id=message_id, kind=kind),
                self.assertRaises(ValueError),
            ):
                APP.Monitor.record_status_media_kind(
                    monitor, message_id, kind, "-100123"
                )
        self.assertNotIn("telegram_status_media_identity", state)

    def test_chat_rotation_invalidates_message_media_kind(self):
        """Even an identical numeric message ID is unknown in a new chat."""

        monitor, _ = self.media_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "photo:-100123:101",
            }
        )
        self.assertEqual(APP.Monitor.status_media_kind(monitor), "photo")
        monitor.telegram.status_chat_id = "-100456"
        self.assertEqual(APP.Monitor.status_media_kind(monitor), "unknown")

    def test_refuse_storing_media_for_another_chat(self):
        """Reject cross-channel format metadata before database mutation."""

        monitor, state = self.media_monitor(
            {"telegram_status_message_id": "101"}
        )
        for target in ("-100456", "", "  ", None):
            with (
                self.subTest(target=target),
                self.assertRaises(ValueError),
            ):
                APP.Monitor.record_status_media_kind(
                    monitor, 101, "photo", target
                )
        self.assertNotIn("telegram_status_media_identity", state)

    def test_missing_message_format_is_distinct_from_unknown(self):
        """No message is not the same state as unverified message type."""

        monitor, _ = self.media_monitor({})
        self.assertEqual(APP.Monitor.status_media_kind(monitor), "missing")

    def test_photo_caption_edit_uses_existing_id_and_exact_channel(self):
        """Caption-only status update never sends a new public message."""

        self.bot.call = Mock(
            return_value={"message_id": 811, "chat": {"id": -100123}}
        )
        self.bot.edit_photo_caption(811, "Відновлено", "-100123")
        self.bot.call.assert_called_once_with(
            "editMessageCaption",
            {
                "chat_id": "-100123",
                "message_id": 811,
                "caption": "Відновлено",
            },
        )

    def test_identical_photo_caption_is_idempotent(self):
        """Telegram's identical-caption response is a successful no-op."""

        self.bot.call = Mock(
            side_effect=RuntimeError(
                "Telegram API error 400: message is not modified"
            )
        )
        self.bot.edit_photo_caption(811, "Same status", "-100123")
        self.bot.call.assert_called_once()

    def test_caption_edit_refuses_ambiguous_api_response(self):
        """Wrong chat, wrong ID and non-Message are all fail closed."""

        for payload in (
            {"message_id": 812, "chat": {"id": -100123}},
            {"message_id": 811, "chat": {"id": -100456}},
            {"message_id": 811},
            True,
        ):
            with (
                self.subTest(payload=payload),
                self.assertRaises(RuntimeError),
            ):
                self.bot.call = Mock(return_value=payload)
                self.bot.edit_photo_caption(811, "Caption", "-100123")

    def test_caption_edit_rejects_invalid_destination_and_text(self):
        """No implicit channel fallback, invalid ID or empty caption."""

        self.bot.call = Mock()
        values = (
            (True, "Caption", "-100123"),
            (0, "Caption", "-100123"),
            (811, "Caption", ""),
            (811, "Caption", "  "),
            (811, "", "-100123"),
            (811, "a" * 1025, "-100123"),
        )
        for message_id, caption, chat_id in values:
            with (
                self.subTest(message_id=message_id, chat_id=chat_id),
                self.assertRaises(ValueError),
            ):
                self.bot.edit_photo_caption(message_id, caption, chat_id)
        self.bot.call.assert_not_called()

    @staticmethod
    def live_status_source() -> str:
        """Inspect only production status handlers, not source-only helpers."""

        handlers = (
            "upsert_status_message",
            "update_status",
            "rotate_status_after_recovery",
            "maybe_finalize_voltage_episode",
            "maybe_rotate_stable_recovery_status",
            "edit_voltage_status",
            "replace_voltage_status",
        )
        return "\n".join(
            inspect.getsource(getattr(APP.Monitor, name)) for name in handlers
        )

    def test_caption_edits_have_no_public_status_caller(self):
        """New transport cannot activate photos without owner approval."""

        self.assertFalse(
            "self.telegram.edit_photo_caption(" in self.live_status_source()
        )

    def test_status_planner_chooses_initial_text_or_photo(self):
        """No existing message can be published once, with safe fallback."""

        self.assertEqual(
            plan_graphic_status_action(None, "missing", True),
            "send_photo",
        )
        self.assertEqual(
            plan_graphic_status_action(None, "missing", False),
            "send_text",
        )

    def test_status_planner_never_edits_photo_as_text(self):
        """Photo updates use media or caption, not editMessageText."""

        cases = (
            ("text", True, "edit_photo"),
            ("text", False, "edit_text"),
            ("photo", True, "edit_photo"),
            ("photo", False, "edit_caption"),
        )
        for kind, ready, expected in cases:
            with self.subTest(kind=kind, ready=ready):
                self.assertEqual(
                    plan_graphic_status_action("811", kind, ready),
                    expected,
                )

    def test_status_planner_blocks_unverified_message_kind(self):
        """Unknown format never causes an unguarded send or edit."""

        for kind in ("unknown", "missing", "video", ""):
            with self.subTest(kind=kind):
                self.assertEqual(
                    plan_graphic_status_action("811", kind, True),
                    "blocked",
                )

    def test_status_planner_blocks_invalid_message_identity(self):
        """Malformatted persisted IDs are never sent to the API."""

        for message_id in ("0", "  ", "-1", "abc", "9" * 100, True):
            with self.subTest(message_id=message_id):
                self.assertEqual(
                    plan_graphic_status_action(message_id, "text", True),
                    "blocked",
                )

    def test_status_planner_requires_boolean_render_readiness(self):
        """An unvalidated renderer result cannot accidentally enable media."""

        with self.assertRaises(ValueError):
            plan_graphic_status_action("811", "text", "yes")

    def test_status_planner_is_source_only(self):
        """No production status path calls the new planner yet."""

        root = Path(__file__).resolve().parents[1]
        source = (root / "status_publisher.py").read_text()
        self.assertNotIn("self.plan_graphic_status_action(", source)

    def editor_monitor(self, values: dict) -> tuple[object, dict]:
        """Build an isolated fake with source-only status edit methods."""

        monitor, state = self.media_monitor(values)
        monitor.telegram = Mock()
        monitor.telegram.status_chat_id = "-100123"
        monitor.edit_graphic_photo = partial(
            APP.Monitor.edit_graphic_photo, monitor
        )
        monitor.legacy_confirmation_pending = (
            lambda: APP.Monitor.legacy_confirmation_pending(monitor)
        )
        monitor.valid_legacy_status_target = (
            APP.Monitor.valid_legacy_status_target
        )
        monitor.status_media_kind = lambda: APP.Monitor.status_media_kind(
            monitor
        )
        monitor.record_status_media_kind = (
            lambda mid, kind, chat: APP.Monitor.record_status_media_kind(
                monitor, mid, kind, chat
            )
        )
        return monitor, state

    def test_existing_text_can_convert_to_photo_without_new_post(self):
        """Edit the same ID and persist photo only after Telegram success."""

        monitor, state = self.editor_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "text:-100123:101",
            }
        )
        monitor.telegram.edit_photo.return_value = True
        self.assertTrue(
            APP.Monitor.edit_existing_status_media(
                monitor, "Text", "Caption", self.card
            )
        )
        monitor.telegram.edit_photo.assert_called_once_with(
            101, self.card, "", "-100123"
        )
        monitor.telegram.send.assert_not_called()
        self.assertEqual(
            state["telegram_status_media_identity"], "photo:-100123:101"
        )

    def test_conversion_noop_cannot_promote_a_text_status(self):
        """An unverified Telegram no-op leaves the post in UNKNOWN state."""

        monitor, state = self.editor_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "text:-100123:101",
            }
        )
        monitor.telegram.edit_photo.return_value = False
        self.assertFalse(
            APP.Monitor.edit_existing_status_media(
                monitor, "Text", "Caption", self.card
            )
        )
        self.assertEqual(
            state["telegram_status_media_identity"], "unknown:-100123:101"
        )
        monitor.telegram.send.assert_not_called()

    def test_conversion_timeout_leaves_unknown_marker_not_stale_text(self):
        """Ambiguous media result must block future text-on-photo edits."""

        monitor, state = self.editor_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "text:-100123:101",
            }
        )
        monitor.telegram.edit_photo.side_effect = RuntimeError("timeout")
        self.assertFalse(
            APP.Monitor.edit_existing_status_media(
                monitor, "Text", "Caption", self.card
            )
        )
        self.assertEqual(
            state["telegram_status_media_identity"], "unknown:-100123:101"
        )
        monitor.telegram.send.assert_not_called()

    def test_limited_conversion_keeps_confirmed_text_for_retry(self):
        """A rejected photo edit leaves the confirmed text ready to retry."""

        key = "telegram_status_media_identity"
        monitor, state = self.editor_monitor(
            {"telegram_status_message_id": "101", key: "text:-100123:101"}
        )
        monitor.telegram.edit_photo.side_effect = [
            TelegramPhotoRateLimited("wait"),
            True,
        ]
        self.assertFalse(
            APP.Monitor.edit_existing_status_media(
                monitor, "Text", "Caption", self.card
            )
        )
        self.assertEqual(state[key], "text:-100123:101")
        self.assertTrue(
            APP.Monitor.edit_existing_status_media(
                monitor, "Text", "Caption", self.card
            )
        )
        self.assertEqual(state[key], "photo:-100123:101")
        monitor.telegram.edit_photo_caption.assert_not_called()
        monitor.telegram.send.assert_not_called()

    def test_existing_photo_can_update_caption_without_new_post(self):
        """Offline-safe fallback keeps the stable photo message identity."""

        monitor, state = self.editor_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "photo:-100123:101",
            }
        )
        self.assertTrue(
            APP.Monitor.edit_existing_status_media(
                monitor, "Text", "Offline", None
            )
        )
        monitor.telegram.edit_photo_caption.assert_called_once_with(
            101, "Offline", "-100123"
        )
        monitor.telegram.edit.assert_not_called()
        monitor.telegram.send.assert_not_called()
        self.assertEqual(
            state["telegram_status_media_identity"], "photo:-100123:101"
        )

    def test_existing_text_can_remain_text_if_rendering_fails(self):
        """Graphic rendering failure must not break known text status."""

        monitor, _ = self.editor_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "text:-100123:101",
            }
        )
        self.assertTrue(
            APP.Monitor.edit_existing_status_media(
                monitor, "Fallback", "Caption", None
            )
        )
        monitor.telegram.edit.assert_called_once_with(
            101, "Fallback", chat_id="-100123"
        )
        monitor.telegram.edit_photo.assert_not_called()

    def test_existing_media_editor_blocks_missing_or_unknown(self):
        """Never publish a duplicate when old status kind is unverified."""

        for data in (
            {},
            {"telegram_status_message_id": "101"},
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "photo:-100456:101",
            },
        ):
            monitor, _ = self.editor_monitor(data)
            self.assertFalse(
                APP.Monitor.edit_existing_status_media(
                    monitor, "Text", "Caption", self.card
                )
            )
            monitor.telegram.send.assert_not_called()
            monitor.telegram.edit_photo.assert_not_called()

    def test_existing_media_editor_does_not_activate_public_status(self):
        """The guarded editor has no caller in live status update paths."""

        self.assertFalse(
            "self.edit_existing_status_media(" in self.live_status_source()
        )

    def test_multipart_telegram_uploads_share_api_lock(self):
        """Status media and photo send serialize with ordinary API calls."""

        self.bot.api_lock = threading.Lock()
        self.bot.quiet_now = Mock(return_value=False)
        called = []

        def locked_post(url, **kwargs):
            self.assertTrue(self.bot.api_lock.locked())
            called.append(url)
            result = Mock()
            result.json.return_value = {
                "ok": True,
                "result": {
                    "message_id": 811,
                    "chat": {"id": -100123},
                    "photo": [{"file_id": "photo-fixture"}],
                    "caption": "Status",
                },
            }
            return result

        self.bot.api_session.post = Mock(side_effect=locked_post)
        self.bot.edit_photo(811, self.card, "Status", "-100123")
        self.bot.send_status_photo(self.card, "Status", "-100123")
        self.assertEqual(len(called), 2)
        self.assertFalse(self.bot.api_lock.locked())

    def test_multipart_upload_failure_releases_lock(self):
        """A transient transport error cannot leave future edits blocked."""

        self.bot.api_lock = threading.Lock()
        self.bot.api_session.post = Mock(
            side_effect=requests.ConnectionError("private endpoint")
        )
        for operation in (
            lambda: self.bot.edit_photo(811, self.card, "Status", "-100123"),
            lambda: self.bot.send_status_photo(self.card, "Status", "-100123"),
        ):
            with self.subTest(operation=operation):
                with self.assertRaises(RuntimeError) as error:
                    operation()
                self.assertNotIn("private endpoint", str(error.exception))
                self.assertFalse(self.bot.api_lock.locked())

    def test_legacy_text_confirmation_requires_explicit_owner_approval(self):
        """Old status is untouched unless a boolean approval is present."""

        monitor, state = self.editor_monitor(
            {"telegram_status_message_id": "101"}
        )
        for approval in (False, None, "yes", 1):
            with self.subTest(approval=approval):
                self.assertFalse(
                    APP.Monitor.confirm_legacy_text_status(
                        monitor, "Status", approval
                    )
                )
        monitor.telegram.verify_existing_text.assert_not_called()
        self.assertNotIn("telegram_status_media_identity", state)

    def test_legacy_confirmation_refuses_unresolved_publish(self):
        """Owner approval cannot bypass an uncertain prior Telegram send."""

        for pending in ("-100123:new", ""):
            with self.subTest(pending=pending):
                monitor, state = self.editor_monitor(
                    {
                        "telegram_status_message_id": "101",
                        "telegram_graphic_publish_pending": pending,
                    }
                )
                self.assertFalse(
                    APP.Monitor.confirm_legacy_text_status(
                        monitor, "Status", True
                    )
                )
                monitor.telegram.verify_existing_text.assert_not_called()
                self.assertNotIn("telegram_status_media_identity", state)

    def test_legacy_text_confirmation_binds_verified_channel_and_id(self):
        """A successful text edit seeds only the verified legacy identity."""

        monitor, state = self.editor_monitor(
            {"telegram_status_message_id": "101"}
        )
        monitor.telegram.verify_existing_text.return_value = True
        self.assertTrue(
            APP.Monitor.confirm_legacy_text_status(monitor, "Status", True)
        )
        monitor.telegram.verify_existing_text.assert_called_once_with(
            101, "Status", "-100123"
        )
        self.assertEqual(
            state["telegram_status_media_identity"], "text:-100123:101"
        )
        monitor.telegram.send.assert_not_called()

    def test_legacy_text_confirmation_never_overwrites_unknown_marker(self):
        """Timeout from prior conversion must require manual reconciliation."""

        for marker in ("unknown:-100123:101", "photo:-100123:101"):
            monitor, state = self.editor_monitor(
                {
                    "telegram_status_message_id": "101",
                    "telegram_status_media_identity": marker,
                }
            )
            self.assertFalse(
                APP.Monitor.confirm_legacy_text_status(monitor, "Status", True)
            )
            self.assertEqual(state["telegram_status_media_identity"], marker)
            monitor.telegram.verify_existing_text.assert_not_called()

    def test_legacy_text_failed_edit_never_claims_verified_identity(self):
        """A Telegram transport error cannot promote unverifiable text."""

        monitor, state = self.editor_monitor(
            {"telegram_status_message_id": "101"}
        )
        monitor.telegram.verify_existing_text.side_effect = RuntimeError(
            "timeout"
        )
        self.assertFalse(
            APP.Monitor.confirm_legacy_text_status(monitor, "Status", True)
        )
        self.assertNotIn("telegram_status_media_identity", state)

    def test_legacy_text_confirmation_rejects_bad_ids_and_text(self):
        """Invalid persisted data cannot trigger public status updates."""

        for stored, text in (
            ("0", "Hi"),
            ("abc", "Hi"),
            ("101", ""),
            ("101", "x" * 4097),
        ):
            monitor, _ = self.editor_monitor(
                {"telegram_status_message_id": stored}
            )
            with self.subTest(stored=stored):
                self.assertFalse(
                    APP.Monitor.confirm_legacy_text_status(monitor, text, True)
                )
                monitor.telegram.verify_existing_text.assert_not_called()

    def test_exact_text_receipt_requires_chat_id_and_original_text(self):
        """A successful HTTP response alone cannot seed a text marker."""

        expected = {
            "message_id": 101,
            "chat": {"id": -100123},
            "text": "Status (confirmed)",
        }
        for field in ("message_id", "chat", "text"):
            with self.subTest(missing=field):
                reply = {
                    key: val for key, val in expected.items() if key != field
                }
                self.bot.call = Mock(return_value=reply)
                with self.assertRaises(RuntimeError):
                    self.bot.verify_existing_text(
                        101, "Status (confirmed)", "-100123"
                    )
        for bad in (
            {**expected, "message_id": 102},
            {**expected, "chat": {"id": -100456}},
            {**expected, "text": "Different text"},
            {**expected, "photo": [{"file_id": "photo"}]},
            True,
        ):
            with self.subTest(bad_type=type(bad).__name__):
                self.bot.call = Mock(return_value=bad)
                with self.assertRaises(RuntimeError):
                    self.bot.verify_existing_text(
                        101, "Status (confirmed)", "-100123"
                    )

    def test_exact_text_receipt_accepts_matching_message(self):
        """The verified method returns only after an exact editMessageText."""

        expected = {
            "message_id": 101,
            "chat": {"id": -100123},
            "text": "Status (confirmed)",
        }
        self.bot.call = Mock(return_value=expected)
        self.assertTrue(
            self.bot.verify_existing_text(101, "Status (confirmed)", "-100123")
        )
        self.bot.call.assert_called_once_with(
            "editMessageText",
            {
                "chat_id": "-100123",
                "message_id": 101,
                "text": "Status (confirmed)",
            },
        )

    def test_telegram_noop_cannot_verify_legacy_text_identity(self):
        """Never accept message-is-not-modified as proof of a known post."""

        self.bot.call = Mock(
            side_effect=RuntimeError(
                "Telegram API error 400: message is not modified"
            )
        )
        with self.assertRaises(RuntimeError):
            self.bot.verify_existing_text(101, "Status", "-100123")
        monitor, state = self.editor_monitor(
            {"telegram_status_message_id": "101"}
        )
        monitor.telegram.verify_existing_text.return_value = False
        self.assertFalse(
            APP.Monitor.confirm_legacy_text_status(monitor, "Status", True)
        )
        self.assertNotIn("telegram_status_media_identity", state)

    def test_legacy_confirmation_has_no_live_status_caller(self):
        """No legacy post is touched by default when a feature is installed."""

        self.assertFalse(
            "self.confirm_legacy_text_status(" in self.live_status_source()
        )

    def test_live_status_loop_does_not_call_media_edit_yet(self):
        """Do not silently convert the deployed channel status to a photo."""

        source = self.live_status_source()
        self.assertFalse("self.telegram.edit_photo(" in source)
        self.assertTrue("self.telegram.edit(" in source)
        self.assertFalse("TELEGRAM_GRAPHIC_CHANNEL_ENABLED" in source)


if __name__ == "__main__":
    unittest.main()
