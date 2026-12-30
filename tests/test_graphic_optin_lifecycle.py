"""Source-only opt-in and status lifecycle tests; Telegram is fully mocked."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import Mock, patch

from schedule_env import schedule_env
from test_app import APP

import app_config
import status_publisher
import voltage_events
from storage import RECOVERY_ROTATION_PENDING_KEY
from telegram_client import TelegramPhotoRejected

METHODS = (
    "status_message_key",
    "legacy_confirmation_pending",
    "new_post_must_wait",
    "status_media_kind",
    "record_status_media_kind",
    "graphic_channel_opted_in",
    "send_graphic_candidate",
    "publish_graphic_status",
    "ready_for_new_post",
    "_publish_graphic_status_locked",
    "note_failed_graphic_publish",
    "update_graphic_status",
    "_update_graphic_status_locked",
    "edit_existing_status_media",
    "edit_graphic_photo",
    "replace_graphic_voltage_status",
    "edit_voltage_status",
    "upsert_status_message",
    "upsert_text_status_message",
    "legacy_media_guard",
    "rotate_status_after_recovery",
    "rotate_graphic_status_after_recovery",
    "rotate_after_public_power_notice",
    "notice_channel_verified",
    "public_power_notice",
    "current_power_notice",
    "all_phases_online",
    "power_notice_wait_expired",
    "rotate_legacy_photo_after_recovery",
    "replace_voltage_status",
    "maybe_rotate_stable_recovery_status",
    "maybe_finalize_voltage_episode",
)


def status_text(module, text: str):
    """Replace the status text that the code in this module publishes."""

    return patch.object(module, "multiphase_status_text", return_value=text)


class GraphicOptinLifecycleTests(unittest.TestCase):
    """Exercise isolated handlers without real credentials or channel posts."""

    def setUp(self):
        """Use private temporary media and fake in-memory SQLite metadata."""

        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.card = Path(self.folder.name) / "status.png"
        self.card.write_bytes(bytes.fromhex("89504e470d0a1a0a") + b"test")

    def make_storage(self, state):
        """Provide a mutable metadata fixture for graphic routing tests."""

        storage = Mock()
        storage.get_meta.side_effect = state.get
        storage.set_meta.side_effect = state.__setitem__
        storage.delete_meta.side_effect = lambda key: state.pop(key, None)

        def bind_post(key, message_id, chat, kind, intent, mark=None):
            """Record the successful bind in this in-memory fixture."""
            pending_key, expected = intent
            if state.get(pending_key) != expected:
                raise ValueError("status send intent changed")
            state[key] = str(message_id)
            state["telegram_status_media_identity"] = (
                f"{kind}:{chat}:{message_id}"
            )
            state.pop(pending_key)

        def reserve(key, value):
            """Remember the simulated send reservation."""
            state[key] = value
            return True

        storage.bind_status_post.side_effect = bind_post
        storage.reserve_status_post.side_effect = reserve
        return storage

    def make_monitor(self, initial: dict | None = None) -> tuple[object, dict]:
        """Wire existing Monitor methods to a fake storage and Telegram API."""

        state = dict(initial or {})
        storage = self.make_storage(state)
        telegram = Mock()
        telegram.enabled = True
        telegram.status_chat_id = "-100123"
        telegram.send_status_photo.return_value = 555
        telegram.edit_photo.return_value = True
        telegram.send.return_value = 555
        monitor = SimpleNamespace(
            cfg=SimpleNamespace(
                telegram_status_chat_id="-100123",
                telegram_power_notice_channel="",
            ),
            config_lock=threading.RLock(),
            status_publish_lock=threading.RLock(),
            storage=storage,
            telegram=telegram,
            graphic_status_media=Mock(return_value=(self.card, "Caption")),
            delete_previous_voltage_status=Mock(),
            ensure_status_pinned=Mock(),
            finish_voltage_status_update=Mock(),
            voltage_status_edit_window_active=Mock(return_value=False),
            stable_recovery_status_due=Mock(return_value=True),
            clear_stable_recovery_context=Mock(),
            status_edit_window_min=30,
        )
        for name in METHODS:
            setattr(
                monitor, name, MethodType(getattr(APP.Monitor, name), monitor)
            )
        monitor.valid_legacy_status_target = (
            APP.Monitor.valid_legacy_status_target
        )
        return monitor, state

    def test_graphics_requires_two_explicit_flags_and_real_channel(self):
        """Neither accidental env values nor private-only bots can activate."""

        monitor, _ = self.make_monitor()
        for enabled, approved in (
            ("0", "0"),
            ("1", "0"),
            ("0", "1"),
            ("true", "1"),
            ("1", "yes"),
        ):
            with (
                self.subTest(enabled=enabled, approved=approved),
                schedule_env(
                    monitor,
                    {
                        "TELEGRAM_GRAPHIC_CHANNEL_ENABLED": enabled,
                        "TELEGRAM_GRAPHIC_OWNER_APPROVED": approved,
                    },
                ),
            ):
                self.assertFalse(monitor.graphic_channel_opted_in())
        with schedule_env(
            monitor,
            {
                "TELEGRAM_GRAPHIC_CHANNEL_ENABLED": "1",
                "TELEGRAM_GRAPHIC_OWNER_APPROVED": "1",
            },
        ):
            self.assertTrue(monitor.graphic_channel_opted_in())
            monitor.cfg.telegram_status_chat_id = ""
            self.assertFalse(monitor.graphic_channel_opted_in())

    def test_plain_text_route_is_unchanged_when_graphics_disabled(self):
        """Production defaults always retain the legacy status writer."""

        monitor, _ = self.make_monitor()
        monitor.upsert_text_status_message = Mock(return_value=True)
        with schedule_env(
            monitor,
            {
                "TELEGRAM_GRAPHIC_CHANNEL_ENABLED": "0",
                "TELEGRAM_GRAPHIC_OWNER_APPROVED": "0",
            },
        ):
            self.assertTrue(
                monitor.upsert_status_message(
                    "Grid", "telegram_status_message_id", "-100123"
                )
            )
        monitor.upsert_text_status_message.assert_called_once()
        monitor.telegram.send_status_photo.assert_not_called()

    def test_opted_in_new_status_sends_only_one_photo_and_persists_id(self):
        """Successful photo send stores destination, format, and pin once."""

        monitor, state = self.make_monitor()
        self.assertTrue(monitor.publish_graphic_status("Grid status"))
        monitor.telegram.send_status_photo.assert_called_once_with(
            self.card, "", "-100123", notify=False
        )
        monitor.telegram.send.assert_not_called()
        self.assertEqual(state["telegram_status_message_id"], "555")
        self.assertEqual(
            state["telegram_status_media_identity"], "photo:-100123:555"
        )
        self.assertNotIn("telegram_graphic_publish_pending", state)
        monitor.ensure_status_pinned.assert_called_once_with(555)

    def test_unknown_existing_status_blocks_rotation_without_posts(self):
        """Never duplicate a historic text post without verified format."""

        monitor, state = self.make_monitor(
            {"telegram_status_message_id": "101"}
        )
        self.assertFalse(monitor.publish_graphic_status("Grid status"))
        monitor.telegram.send_status_photo.assert_not_called()
        monitor.telegram.send.assert_not_called()
        self.assertNotIn("telegram_graphic_publish_pending", state)

    def test_unresolved_legacy_text_confirm_blocks_all_status_paths(self):
        """A prior timeout cannot be bypassed by disabled graphic flags."""

        monitor, state = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "photo:-100123:101",
                "telegram_legacy_text_confirm_pending": "pending",
            }
        )
        self.assertFalse(monitor.update_graphic_status("Online"))
        self.assertFalse(monitor.publish_graphic_status("Online"))
        self.assertFalse(
            monitor.upsert_status_message(
                "Online", "telegram_status_message_id", "-100123"
            )
        )
        self.assertFalse(monitor.legacy_media_guard("Online"))
        self.assertFalse(
            monitor.edit_existing_status_media("Online", "Caption", self.card)
        )
        self.assertEqual(
            state["telegram_legacy_text_confirm_pending"], "pending"
        )
        monitor.telegram.send.assert_not_called()
        monitor.telegram.send_status_photo.assert_not_called()
        monitor.telegram.edit_photo.assert_not_called()
        monitor.telegram.edit_photo_caption.assert_not_called()
        monitor.telegram.edit.assert_not_called()
        monitor.telegram.delete.assert_not_called()
        monitor.telegram.unpin.assert_not_called()

    def test_unresolved_legacy_confirm_blocks_recovery_rotation(self):
        """Natural recovery cannot silently replace a blocked status."""

        monitor, state = self.make_monitor(
            {"telegram_legacy_text_confirm_pending": "pending"}
        )
        monitor.rotate_status_after_recovery(87.5)
        monitor.telegram.send.assert_not_called()
        monitor.telegram.send_status_photo.assert_not_called()
        self.assertNotIn("telegram_status_message_id", state)
        self.assertEqual(
            state["telegram_legacy_text_confirm_pending"], "pending"
        )

    def test_unresolved_legacy_confirm_does_not_pin_or_unpin(self):
        """Uncertain channel status cannot trigger unrelated pin changes."""

        monitor, state = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_pinned_id": "909",
                "telegram_legacy_text_confirm_pending": "pending",
            }
        )
        monitor.pin_status = True
        APP.Monitor.ensure_status_pinned(monitor, 101)
        APP.Monitor.disable_status_pin(monitor)
        APP.Monitor.clear_status_controls(monitor)
        monitor.telegram.pin.assert_not_called()
        monitor.telegram.unpin.assert_not_called()
        monitor.telegram.clear_reply_markup.assert_not_called()
        self.assertEqual(state["telegram_status_pinned_id"], "909")

    def test_empty_pending_marker_blocks_new_status_publication(self):
        """Malformed existing marker must not create a duplicate message."""

        monitor, state = self.make_monitor(
            {"telegram_graphic_publish_pending": ""}
        )
        self.assertFalse(monitor.publish_graphic_status("Grid"))
        monitor.telegram.send_status_photo.assert_not_called()
        monitor.telegram.send.assert_not_called()
        self.assertIn("telegram_graphic_publish_pending", state)

    def test_empty_pending_marker_blocks_status_refresh(self):
        """No graphics edit or new post while reconciliation is unresolved."""

        monitor, state = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "photo:-100123:101",
                "telegram_graphic_publish_pending": "",
            }
        )
        self.assertFalse(monitor.update_graphic_status("Grid"))
        monitor.telegram.edit_photo.assert_not_called()
        monitor.telegram.send_status_photo.assert_not_called()
        self.assertIn("telegram_graphic_publish_pending", state)

    def test_matching_pending_refreshes_only_known_photo(self):
        """Keep outage and recovery visible without resolving the send."""

        monitor, state = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "photo:-100123:101",
                "telegram_graphic_publish_pending": "-100123:101",
            }
        )
        original = state.copy()
        self.assertTrue(monitor.update_graphic_status("Offline"))
        self.assertTrue(monitor.update_graphic_status("Online"))
        self.assertFalse(monitor.publish_graphic_status("Online"))
        self.assertEqual(state, original)
        self.assertEqual(monitor.telegram.edit_photo.call_count, 2)
        monitor.telegram.send_status_photo.assert_not_called()
        monitor.telegram.send.assert_not_called()
        monitor.telegram.delete.assert_not_called()
        monitor.ensure_status_pinned.assert_not_called()

    def test_pending_refresh_rejects_wrong_scope_or_media(self):
        """No edit for an unresolved first send or unverified identity."""

        for stored, kind, pending in (
            ("101", "photo:-100123:101", "-100123:102"),
            ("101", "photo:-100123:101", "-100999:101"),
            ("101", "text:-100123:101", "-100123:101"),
            ("101", "unknown:-100123:101", "-100123:101"),
            ("101", "photo:-100123:102", "-100123:101"),
            ("0", "photo:-100123:0", "-100123:0"),
            ("", "", "-100123:new"),
        ):
            with self.subTest(stored=stored, kind=kind, pending=pending):
                monitor, state = self.make_monitor(
                    {
                        "telegram_status_message_id": stored,
                        "telegram_status_media_identity": kind,
                        "telegram_graphic_publish_pending": pending,
                    }
                )
                self.assertFalse(monitor.update_graphic_status("Offline"))
                self.assertEqual(
                    state["telegram_graphic_publish_pending"], pending
                )
                monitor.telegram.edit_photo.assert_not_called()
                monitor.telegram.edit_photo_caption.assert_not_called()
                monitor.telegram.edit.assert_not_called()
                monitor.telegram.send_status_photo.assert_not_called()

    def test_empty_pending_marker_blocks_legacy_rollback(self):
        """Disabling graphics cannot bypass even a malformed marker."""

        monitor, state = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "photo:-100123:101",
                "telegram_graphic_publish_pending": "",
            }
        )
        self.assertFalse(monitor.legacy_media_guard("Offline"))
        monitor.telegram.edit_photo_caption.assert_not_called()
        monitor.telegram.send.assert_not_called()
        self.assertIn("telegram_graphic_publish_pending", state)

    def test_timeout_persists_uncertain_marker_and_blocks_retry(self):
        """Unacknowledged Telegram send must not generate a second post."""

        monitor, state = self.make_monitor()
        monitor.telegram.send_status_photo.side_effect = TimeoutError("down")
        self.assertFalse(monitor.publish_graphic_status("Grid"))
        self.assertEqual(
            state["telegram_graphic_publish_pending"], "-100123:new"
        )
        self.assertFalse(monitor.publish_graphic_status("Grid"))
        monitor.telegram.send_status_photo.assert_called_once()
        monitor.ensure_status_pinned.assert_not_called()

    def test_existing_photo_fallback_edits_caption_without_new_send(self):
        """Render failure must keep outage changes without duplicates."""

        monitor, state = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "photo:-100123:101",
            }
        )
        monitor.graphic_status_media.return_value = (None, "Shelly offline")
        self.assertTrue(monitor.update_graphic_status("Shelly offline"))
        monitor.telegram.edit_photo_caption.assert_called_once_with(
            101, "Shelly offline", "-100123"
        )
        monitor.telegram.send.assert_not_called()
        self.assertEqual(state["telegram_status_message_id"], "101")

    def test_existing_photo_upload_failure_uses_caption_on_same_post(self):
        """If a photo edit fails, use its caption until a photo edit works."""

        monitor, state = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "photo:-100123:101",
            }
        )
        monitor.telegram.edit_photo.side_effect = [RuntimeError("down"), True]
        self.assertTrue(monitor.update_graphic_status("Offline"))
        monitor.telegram.edit_photo_caption.assert_called_once_with(
            101, "Caption", "-100123"
        )
        self.assertTrue(monitor.update_graphic_status("Online"))
        monitor.telegram.edit_photo.assert_called_with(
            101, self.card, "", "-100123"
        )
        monitor.telegram.send.assert_not_called()
        self.assertEqual(state["telegram_status_message_id"], "101")

    def test_rejected_photo_uses_single_text_post_with_same_sound_policy(self):
        """Use text only after Telegram confirms it refused the upload."""

        monitor, state = self.make_monitor()
        monitor.telegram.send_status_photo.side_effect = TelegramPhotoRejected(
            "Telegram API error 400"
        )
        self.assertTrue(monitor.publish_graphic_status("Low V", notify=True))
        monitor.telegram.send.assert_called_once_with(
            "Low V", notify=True, chat_id="-100123"
        )
        self.assertEqual(
            state["telegram_status_media_identity"], "text:-100123:555"
        )
        self.assertNotIn("telegram_graphic_publish_pending", state)

    def test_existing_text_converts_in_place_then_remembers_photo_kind(self):
        """Switch to photo by editing the old message, never republishing."""

        monitor, state = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "text:-100123:101",
            }
        )
        self.assertTrue(monitor.update_graphic_status("Grid"))
        monitor.telegram.edit_photo.assert_called_once_with(
            101, self.card, "", "-100123"
        )
        monitor.telegram.send_status_photo.assert_not_called()
        self.assertEqual(
            state["telegram_status_media_identity"], "photo:-100123:101"
        )

    def test_concurrent_refreshes_cannot_publish_two_status_posts(self):
        """Two simultaneous new-status updates share one message identity."""

        monitor, state = self.make_monitor()

        def slow_send(*args, **kwargs):
            time.sleep(0.04)
            return 555

        monitor.telegram.send_status_photo.side_effect = slow_send
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(
                workers.map(
                    lambda _: monitor.update_graphic_status("Grid"), range(2)
                )
            )
        self.assertEqual(results, [True, True])
        monitor.telegram.send_status_photo.assert_called_once()
        monitor.telegram.edit_photo.assert_called_once()
        self.assertEqual(state["telegram_status_message_id"], "555")

    def test_rollback_photo_uses_caption_not_text_or_new_post(self):
        """Disabling graphics must preserve the existing channel message."""

        monitor, state = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "photo:-100123:101",
            }
        )
        with schedule_env(
            monitor,
            {
                "TELEGRAM_GRAPHIC_CHANNEL_ENABLED": "0",
                "TELEGRAM_GRAPHIC_OWNER_APPROVED": "0",
            },
        ):
            self.assertTrue(
                monitor.upsert_status_message(
                    "Offline", "telegram_status_message_id", "-100123"
                )
            )
        monitor.telegram.edit_photo_caption.assert_called_once_with(
            101, "Offline", "-100123"
        )
        monitor.telegram.send.assert_not_called()
        self.assertEqual(state["telegram_status_message_id"], "101")

    def test_different_pinned_post_is_never_unpinned_by_cutover(self):
        """Status conversion and fallback must not remove another pin."""

        monitor, state = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "text:-100123:101",
                "telegram_status_pinned_id": "909",
            }
        )
        self.assertTrue(monitor.update_graphic_status("Offline"))
        self.assertEqual(
            state["telegram_status_media_identity"], "photo:-100123:101"
        )
        self.assertEqual(state["telegram_status_pinned_id"], "909")
        with schedule_env(
            monitor,
            {
                "TELEGRAM_GRAPHIC_CHANNEL_ENABLED": "0",
                "TELEGRAM_GRAPHIC_OWNER_APPROVED": "0",
            },
        ):
            self.assertTrue(
                monitor.upsert_status_message(
                    "Offline", "telegram_status_message_id", "-100123"
                )
            )
        monitor.telegram.edit_photo_caption.assert_called_once_with(
            101, "Offline", "-100123"
        )
        monitor.telegram.pin.assert_not_called()
        monitor.telegram.unpin.assert_not_called()
        monitor.telegram.delete.assert_not_called()
        monitor.telegram.send.assert_not_called()
        monitor.ensure_status_pinned.assert_not_called()
        self.assertEqual(state["telegram_status_pinned_id"], "909")

    def test_rollback_unknown_media_refuses_any_public_send(self):
        """Uncertain photo conversion cannot publish a duplicate status."""

        monitor, _ = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "unknown:-100123:101",
            }
        )
        self.assertFalse(monitor.legacy_media_guard("Offline"))
        monitor.telegram.send.assert_not_called()
        monitor.telegram.edit.assert_not_called()

    def test_pending_publish_blocks_rollback_text_updates(self):
        """A timed-out photo send blocks writes even if graphics is off."""

        monitor, _ = self.make_monitor(
            {"telegram_graphic_publish_pending": "-100123:new"}
        )
        self.assertFalse(monitor.legacy_media_guard("Offline"))
        monitor.telegram.send.assert_not_called()

    def test_unmarked_legacy_message_keeps_plain_text_route(self):
        """The currently deployed text message has no media marker."""

        monitor, _ = self.make_monitor({"telegram_status_message_id": "101"})
        self.assertIsNone(monitor.legacy_media_guard("Text"))

    def test_voltage_alert_publishes_once_and_keeps_episode_metadata(self):
        """New opt-in voltage alert carries the existing audible policy."""

        monitor, state = self.make_monitor()
        with status_text(status_publisher, "Low V"):
            result = monitor.replace_graphic_voltage_status(True, 1000.0)
        self.assertTrue(result)
        monitor.telegram.send_status_photo.assert_called_once_with(
            self.card, "", "-100123", notify=True
        )
        self.assertEqual(state["last_voltage_notification_at"], "1000.0")
        self.assertEqual(
            state["voltage_status_edit_window_started_at"], "1000.0"
        )
        monitor.finish_voltage_status_update.assert_called_once()

    def test_voltage_alert_in_window_edits_photo_without_duplicate(self):
        """Repeated transitions reuse the stable Telegram photo ID."""

        monitor, _ = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "photo:-100123:101",
            }
        )
        monitor.voltage_status_edit_window_active.return_value = True
        monitor.graphic_channel_opted_in = Mock(return_value=True)
        with status_text(status_publisher, "Low V"):
            self.assertTrue(
                monitor.replace_graphic_voltage_status(True, 1000.0)
            )
        monitor.telegram.edit_photo.assert_called_once()
        monitor.telegram.send_status_photo.assert_not_called()
        monitor.finish_voltage_status_update.assert_called_once()

    def test_recovery_uses_silent_photo_and_clears_pending_event(self):
        """Recovered service preserves publish-first replacement behavior."""

        monitor, state = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "photo:-100123:101",
                RECOVERY_ROTATION_PENDING_KEY: "1000",
            }
        )
        monitor.graphic_channel_opted_in = Mock(return_value=True)
        with status_text(status_publisher, "Online"):
            monitor.rotate_status_after_recovery(20.0)
        monitor.telegram.send_status_photo.assert_called_once_with(
            self.card, "", "-100123", notify=False
        )
        self.assertNotIn(RECOVERY_ROTATION_PENDING_KEY, state)
        monitor.delete_previous_voltage_status.assert_called_once_with(
            "101", 555
        )
        monitor.finish_voltage_status_update.assert_called_once()

    def test_waits_for_public_notice_before_replacing_card(self):
        """Refresh in place while waiting, then create exactly one card."""

        monitor, state = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "photo:-100123:101",
            }
        )
        monitor.graphic_channel_opted_in = Mock(return_value=True)
        monitor.active_phases = Mock(return_value=("L1",))
        monitor.phase_states = {"L1": Mock()}
        monitor.phase_states["L1"].snapshot.return_value = {
            "connectivity": "online"
        }
        monitor.public_power_notice = Mock(side_effect=[None, 111, 111])
        with (
            schedule_env(
                monitor, {"TELEGRAM_POWER_NOTICE_CHANNEL": "example"}
            ),
            status_text(status_publisher, "Online"),
        ):
            monitor.rotate_status_after_recovery(20.0)
            monitor.telegram.edit_photo.assert_called_once()
            monitor.telegram.send_status_photo.assert_not_called()
            self.assertIn(RECOVERY_ROTATION_PENDING_KEY, state)
            self.assertFalse(monitor.publish_graphic_status("Possible alert"))
            monitor.rotate_status_after_recovery(20.0)
            self.assertEqual(state["telegram_status_message_id"], "555")
            # A retry can still arrive after Telegram accepted the new card.
            monitor.rotate_status_after_recovery(20.0)
        monitor.telegram.send_status_photo.assert_called_once()
        monitor.delete_previous_voltage_status.assert_called_once_with(
            "101", 555
        )
        self.assertNotIn(RECOVERY_ROTATION_PENDING_KEY, state)

    def test_missing_notice_stops_waiting_after_time_limit(self):
        """A notice that never appears must not keep the old card forever."""

        recovered = 1_000_000.0
        monitor, state = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "photo:-100123:101",
                RECOVERY_ROTATION_PENDING_KEY: str(recovered),
            }
        )
        monitor.graphic_channel_opted_in = Mock(return_value=True)
        monitor.active_phases = Mock(return_value=("L1",))
        monitor.phase_states = {"L1": Mock()}
        monitor.phase_states["L1"].snapshot.return_value = {
            "connectivity": "online"
        }
        monitor.public_power_notice = Mock(return_value=None)
        limit = app_config.power_notice_max_wait_seconds()
        with (
            schedule_env(
                monitor, {"TELEGRAM_POWER_NOTICE_CHANNEL": "example"}
            ),
            status_text(status_publisher, "Online"),
        ):
            # Still inside the limit: keep the old card and keep waiting.
            with patch.object(APP.time, "time", return_value=recovered + 60):
                monitor.rotate_status_after_recovery(20.0)
            monitor.telegram.send_status_photo.assert_not_called()
            self.assertIn(RECOVERY_ROTATION_PENDING_KEY, state)
            # Past the limit: publish the new card without the notice.
            with patch.object(
                APP.time, "time", return_value=recovered + limit + 1
            ):
                monitor.rotate_status_after_recovery(20.0)
        monitor.telegram.send_status_photo.assert_called_once()
        self.assertEqual(state["telegram_status_message_id"], "555")
        self.assertNotIn(RECOVERY_ROTATION_PENDING_KEY, state)

    def test_second_outage_during_wait_never_publishes_new_card(self):
        """Past the time limit, an offline phase still blocks the fallback."""

        recovered = 1_000_000.0
        monitor, state = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "photo:-100123:101",
                RECOVERY_ROTATION_PENDING_KEY: str(recovered),
            }
        )
        monitor.graphic_channel_opted_in = Mock(return_value=True)
        monitor.active_phases = Mock(return_value=("L1", "L2"))
        monitor.phase_states = {"L1": Mock(), "L2": Mock()}
        monitor.phase_states["L1"].snapshot.return_value = {
            "connectivity": "online"
        }
        monitor.phase_states["L2"].snapshot.return_value = {
            "connectivity": "offline"
        }
        monitor.public_power_notice = Mock(return_value=None)
        late = recovered + app_config.power_notice_max_wait_seconds() + 60
        with (
            schedule_env(
                monitor, {"TELEGRAM_POWER_NOTICE_CHANNEL": "example"}
            ),
            status_text(status_publisher, "Off"),
            patch.object(APP.time, "time", return_value=late),
        ):
            monitor.rotate_status_after_recovery(20.0)
            monitor.telegram.send_status_photo.assert_not_called()
            monitor.public_power_notice.assert_not_called()
            self.assertIn(RECOVERY_ROTATION_PENDING_KEY, state)
            # Power returns on L2 too: now the fallback may publish.
            monitor.phase_states["L2"].snapshot.return_value = {
                "connectivity": "online"
            }
            monitor.rotate_status_after_recovery(20.0)
        monitor.telegram.send_status_photo.assert_called_once()
        self.assertNotIn(RECOVERY_ROTATION_PENDING_KEY, state)

    def test_max_wait_setting_is_bounded(self):
        """Only 1 to 120 whole minutes are accepted; others use 15."""

        for raw, minutes in (
            ("", 15),
            ("5", 5),
            ("120", 120),
            ("0", 15),
            ("121", 15),
            ("-3", 15),
            ("abc", 15),
            ("٣", 15),
        ):
            with (
                self.subTest(raw=raw),
                patch.dict(
                    os.environ, {"TELEGRAM_POWER_NOTICE_MAX_WAIT_MIN": raw}
                ),
            ):
                self.assertEqual(
                    app_config.power_notice_max_wait_seconds(), minutes * 60.0
                )

    def test_waiting_for_notice_blocks_first_publish_via_edit_path(self):
        """Refresh cannot send a new card while the notice is missing."""

        monitor, _ = self.make_monitor({RECOVERY_ROTATION_PENDING_KEY: "1000"})
        with schedule_env(
            monitor, {"TELEGRAM_POWER_NOTICE_CHANNEL": "example"}
        ):
            self.assertFalse(monitor.update_graphic_status("Online"))
        monitor.telegram.send_status_photo.assert_not_called()

    def test_ambiguous_recovery_never_creates_second_message(self):
        """Timeout preserves recovery work while blocking duplicate publish."""

        monitor, state = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "photo:-100123:101",
            }
        )
        monitor.graphic_channel_opted_in = Mock(return_value=True)
        monitor.telegram.send_status_photo.side_effect = TimeoutError("down")
        with status_text(status_publisher, "Online"):
            monitor.rotate_status_after_recovery(20.0)
            monitor.rotate_status_after_recovery(20.0)
        self.assertEqual(monitor.telegram.send_status_photo.call_count, 1)
        self.assertIn(RECOVERY_ROTATION_PENDING_KEY, state)
        self.assertEqual(monitor.telegram.edit_photo.call_count, 2)
        self.assertEqual(
            state["telegram_graphic_publish_pending"], "-100123:101"
        )
        self.assertEqual(state["telegram_status_message_id"], "101")
        monitor.delete_previous_voltage_status.assert_not_called()

    def test_stable_recovery_updates_without_audible_notification(self):
        """A completed episode silently publishes and clears event context."""

        monitor, _ = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "photo:-100123:101",
            }
        )
        monitor.graphic_channel_opted_in = Mock(return_value=True)
        with status_text(voltage_events, "Now"):
            monitor.maybe_rotate_stable_recovery_status()
        monitor.telegram.send_status_photo.assert_called_once_with(
            self.card, "", "-100123", notify=False
        )
        monitor.clear_stable_recovery_context.assert_called_once()

    def test_finished_episode_uses_graphic_update_instead_of_text_edit(self):
        """Finalized voltage episode keeps the existing photo identity."""

        monitor, state = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "photo:-100123:101",
                "voltage_episode": json.dumps({"start_at": 1.0}),
            }
        )
        monitor.graphic_channel_opted_in = Mock(return_value=True)
        with status_text(voltage_events, "Final"):
            monitor.maybe_finalize_voltage_episode()
        monitor.telegram.edit.assert_not_called()
        monitor.telegram.edit_photo.assert_called_once()
        self.assertIn("finalized_at", json.loads(state["voltage_episode"]))

    def test_finished_episode_after_rollback_edits_caption_only(self):
        """A rollback does not call editMessageText on the old photo."""

        monitor, _ = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "photo:-100123:101",
                "voltage_episode": json.dumps({"start_at": 1.0}),
            }
        )
        with (
            schedule_env(
                monitor,
                {
                    "TELEGRAM_GRAPHIC_CHANNEL_ENABLED": "0",
                    "TELEGRAM_GRAPHIC_OWNER_APPROVED": "0",
                },
            ),
            status_text(voltage_events, "Final"),
        ):
            monitor.maybe_finalize_voltage_episode()
        monitor.telegram.edit_photo_caption.assert_called_once()
        monitor.telegram.edit.assert_not_called()

    def test_stable_recovery_rollback_keeps_single_photo(self):
        """Return to text-only mode without publishing a duplicate post."""

        monitor, _ = self.make_monitor(
            {
                "telegram_status_message_id": "101",
                "telegram_status_media_identity": "photo:-100123:101",
            }
        )
        with (
            schedule_env(
                monitor,
                {
                    "TELEGRAM_GRAPHIC_CHANNEL_ENABLED": "0",
                    "TELEGRAM_GRAPHIC_OWNER_APPROVED": "0",
                },
            ),
            status_text(voltage_events, "Now"),
        ):
            monitor.maybe_rotate_stable_recovery_status()
        monitor.telegram.edit_photo_caption.assert_called_once()
        monitor.telegram.send.assert_not_called()
        monitor.clear_stable_recovery_context.assert_called_once()

    def test_opted_in_upsert_checks_exact_destination(self):
        """A bad target cannot silently redirect a graphical status."""

        monitor, _ = self.make_monitor()
        monitor.update_graphic_status = Mock(return_value=True)
        with schedule_env(
            monitor,
            {
                "TELEGRAM_GRAPHIC_CHANNEL_ENABLED": "1",
                "TELEGRAM_GRAPHIC_OWNER_APPROVED": "1",
            },
        ):
            self.assertFalse(
                monitor.upsert_status_message(
                    "Grid", "telegram_message_id", "-100123"
                )
            )
            self.assertTrue(
                monitor.upsert_status_message(
                    "Grid", "telegram_status_message_id", "-100123"
                )
            )
        monitor.update_graphic_status.assert_called_once_with("Grid")


if __name__ == "__main__":
    unittest.main()
