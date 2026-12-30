"""Publish the status post in the Telegram channel and keep it current.

`StatusPublisher` is a part of the `Monitor` class of `app.py`, kept in
its own file. It edits the current post, replaces it with a new one after
an outage, a voltage event or a change of the emergency shutdowns, pins it
and deletes the old posts. A new post is sent only when it is known what
happened to the previous one, so the channel does not get the same status
twice.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import time
from pathlib import Path

from loguru import logger

from message_text import channel_status_text, fmt, multiphase_status_text
from schedule_preview import (
    emergency_shutdowns,
    private_graphic_preview_state,
)
from status_timing import NEVER, PhaseStatus, status_interval
from storage import RECOVERY_ROTATION_PENDING_KEY
from telegram_card_png import render_card_png
from telegram_client import (
    Telegram,
    TelegramPhotoRateLimited,
    TelegramPhotoRejected,
    TelegramSendRefused,
    message_not_modified,
)
from telegram_i18n import duration_text, tr
from telegram_power_notice import (
    CHANNEL_NAME,
    read_emergency_notice,
    read_power_recovery,
)

STATUS_CLEANUP_RETRY_SECONDS = 60
# Emergency shutdowns are checked again after this many seconds. A post
# that could not be replaced is also tried again after this time.
EMERGENCY_CHECK_SECONDS = 60.0
# Start of the name under which the last shown emergency state is saved.
EMERGENCY_STATE_KEY = "telegram_emergency_shutdowns"


def plan_graphic_status_action(
    message_id: str | None, media_kind: str, png_ready: bool
) -> str:
    """Choose a fail-closed photo update without touching Telegram."""

    if type(png_ready) is not bool:
        raise ValueError("photo readiness must be explicit")
    if not message_id:
        return "send_photo" if png_ready else "send_text"
    if (
        type(message_id) is not str
        or len(message_id) > 20
        or not message_id.isascii()
        or not message_id.isdecimal()
        or int(message_id) < 1
    ):
        return "blocked"
    if media_kind not in {"text", "photo"}:
        return "blocked"
    if png_ready:
        return "edit_photo"
    return "edit_caption" if media_kind == "photo" else "edit_text"


def message_missing(exc: Exception) -> bool:
    """Return true for Telegram errors that require a new status message."""

    text = str(exc).lower()
    markers = (
        "message to edit not found",
        "message can't be edited",
        "message_id_invalid",
    )
    return any(marker in text for marker in markers)


class StatusPublisher:
    """The status post part of `Monitor`: send, edit, replace and delete."""

    def telegram_due(self, voltage: float | None, connectivity: str) -> bool:
        """Return whether the stable Telegram status should be updated."""

        elapsed = time.monotonic() - self.last_telegram
        if elapsed < self.cfg.telegram_min_edit_interval:
            return False
        if self.last_sent_connectivity != connectivity:
            return True
        if self.cfg.telegram_adaptive_status_enabled:
            return elapsed >= self.adaptive_status_interval()
        if elapsed >= self.cfg.telegram_interval:
            return True
        if voltage is None or self.last_sent_voltage is None:
            return voltage is not None
        return (
            abs(voltage - self.last_sent_voltage)
            >= self.cfg.significant_change
        )

    def phase_statuses(self) -> dict[str, PhaseStatus]:
        """Return what a status sent now would say about each phase."""

        statuses = {}
        with self.config_lock:
            for phase in self.active_phases():
                snap = self.phase_states[phase].snapshot()
                connectivity = str(snap["connectivity"])
                if connectivity != "online" or snap["voltage"] is None:
                    statuses[phase] = PhaseStatus(connectivity)
                    continue
                voltage = float(snap["voltage"])
                level = self.runtime_voltage_state(voltage)
                statuses[phase] = PhaseStatus(connectivity, voltage, level)
        return statuses

    def adaptive_status_interval(self) -> float:
        """Return the seconds between updates for the current changes."""

        interval = status_interval(
            self.last_sent_phases,
            self.phase_statuses(),
            self.cfg.telegram_interval,
        )
        return max(interval, self.cfg.telegram_min_edit_interval)

    def loop_wait(self) -> float:
        """Return how long the main loop may wait for the next reading.

        Without this, a status that becomes due shortly after a reading
        would wait for the next reading, up to a whole poll interval.
        """

        poll = self.cfg.poll_interval
        if not self.cfg.telegram_adaptive_status_enabled:
            return poll
        due_at = self.last_telegram + self.adaptive_status_interval()
        left = due_at - time.monotonic()
        return min(poll, left) if left > 0 else poll

    def status_keyboard(self) -> None:
        """Keep the public status message free of inline buttons."""

        return None

    def status_callback_text(self, action: str) -> str:
        """Render compact read-only responses for status-channel buttons."""

        if action == "today":
            rows = []
            for phase in ("L1", "L2", "L3"):
                if not self.phase_configured(phase):
                    continue
                stats = self.storage.day_stats(time.time(), phase)
                rows.append(
                    f"{phase} {fmt(stats['min'])}–{fmt(stats['max'])}V"
                )
            return tr(self.language, "callback_today", value=" · ".join(rows))
        if action == "outages":
            rows = []
            for phase in ("L1", "L2", "L3"):
                if not self.phase_configured(phase):
                    continue
                stats = self.storage.outage_stats(time.time(), phase)
                rows.append(
                    f"{phase} {stats['count']}/"
                    f"{duration_text(float(stats['duration']), self.language)}"
                )
            return tr(
                self.language, "callback_outages", value=" · ".join(rows)
            )
        return tr(self.language, "callback_updated")

    def handle_status_callback(self, query: dict) -> None:
        """Handle non-mutating buttons attached to the channel status."""

        callback_id = str(query.get("id", ""))
        chat_id = str(
            (query.get("message") or {}).get("chat", {}).get("id", "")
        )
        if chat_id != self.telegram.status_chat_id:
            self.telegram.answer_callback(callback_id)
            return
        action = str(query.get("data", "")).split(":", 1)[-1]
        if action == "refresh":
            self.last_telegram = NEVER
            self.update_status()
        self.telegram.answer_callback(
            callback_id, self.status_callback_text(action)
        )

    def status_message_key(self) -> str:
        """Return the persisted key for the stable status destination."""

        if self.cfg.telegram_status_chat_id:
            return "telegram_status_message_id"
        return "telegram_message_id"

    def legacy_confirmation_pending(self) -> bool:
        """Never mutate a status after an ambiguous one-shot text edit."""

        return (
            self.storage.get_meta("telegram_legacy_text_confirm_pending")
            is not None
        )

    def status_media_kind(self) -> str:
        """Read the message-bound format without trusting stale metadata."""

        current = self.storage.get_meta(self.status_message_key())
        if not current:
            return "missing"
        target = self.telegram.status_chat_id
        if not isinstance(target, str) or not target.strip():
            return "unknown"
        bound = self.storage.get_meta("telegram_status_media_identity")
        if bound == f"text:{target}:{current}":
            return "text"
        if bound == f"photo:{target}:{current}":
            return "photo"
        return "unknown"

    def record_status_media_kind(
        self, message_id: int, kind: str, chat_id: str
    ) -> None:
        """Bind a verified message format to its channel and stored ID."""

        if type(message_id) is not int or message_id <= 0:
            raise ValueError("invalid status message ID")
        if kind not in {"text", "photo"}:
            raise ValueError("invalid status media kind")
        if (
            not isinstance(chat_id, str)
            or not chat_id.strip()
            or chat_id != self.telegram.status_chat_id
        ):
            raise ValueError("status media destination mismatch")
        if self.storage.get_meta(self.status_message_key()) != str(message_id):
            raise ValueError("status media identity mismatch")
        self.storage.set_meta(
            "telegram_status_media_identity", f"{kind}:{chat_id}:{message_id}"
        )

    def edit_existing_status_media(
        self, text: str, caption: str, photo: Path | None
    ) -> bool:
        """Safely edit only an existing, format-verified status message."""
        if (
            self.legacy_confirmation_pending()
            or not isinstance(text, str)
            or not text.strip()
            or not isinstance(caption, str)
            or not caption.strip()
            or len(caption) > 1024
        ):
            return False
        stored = self.storage.get_meta(self.status_message_key())
        kind = self.status_media_kind()
        action = plan_graphic_status_action(stored, kind, photo is not None)
        if action not in {"edit_photo", "edit_caption", "edit_text"}:
            return False
        try:
            message_id = int(stored)
            chat = self.telegram.status_chat_id
            if action == "edit_photo":
                if kind == "text":
                    key = "telegram_status_media_identity"
                    self.storage.set_meta(key, f"unknown:{chat}:{message_id}")
                self.edit_graphic_photo(message_id, photo, caption, kind)
            elif action == "edit_caption":
                self.telegram.edit_photo_caption(message_id, caption, chat)
            else:
                self.telegram.edit(message_id, text, chat_id=chat)
            new_kind = "text" if action == "edit_text" else "photo"
            self.record_status_media_kind(message_id, new_kind, chat)
        except Exception as exc:
            logger.warning("Graphic status edit: {}", type(exc).__name__)
            return False
        return True

    def edit_graphic_photo(
        self, message_id: int, photo: Path, fallback: str, kind: str
    ) -> None:
        """Clear the status caption or provide text on a known photo."""

        chat = self.telegram.status_chat_id
        try:
            confirmed = self.telegram.edit_photo(message_id, photo, "", chat)
        except TelegramPhotoRateLimited:
            if kind == "text":
                # The edit was refused or deferred. Telegram kept the text.
                self.record_status_media_kind(message_id, kind, chat)
            raise
        except (RuntimeError, ValueError):
            if kind != "photo":
                raise
            self.telegram.edit_photo_caption(message_id, fallback, chat)
            return
        if kind == "text" and confirmed is not True:
            raise ValueError("text-to-photo conversion is unverified")

    @staticmethod
    def valid_legacy_status_target(stored: object, target: object) -> bool:
        """Reject malformed status IDs and missing destination chats."""

        return bool(
            isinstance(stored, str)
            and len(stored) <= 20
            and stored.isascii()
            and stored.isdecimal()
            and int(stored) > 0
            and isinstance(target, str)
            and target.strip()
        )

    def confirm_legacy_text_status(
        self, text: str, owner_approved: bool
    ) -> bool:
        """Verify a legacy text post before any owner-approved conversion."""

        if self.legacy_confirmation_pending():
            return False
        if (
            owner_approved is not True
            or not isinstance(text, str)
            or not text.strip()
            or len(text) > 4096
        ):
            return False
        if (
            self.storage.get_meta("telegram_graphic_publish_pending")
            is not None
        ):
            return False
        if self.storage.get_meta("telegram_status_media_identity") is not None:
            return False
        stored = self.storage.get_meta(self.status_message_key())
        target = self.telegram.status_chat_id
        if not self.valid_legacy_status_target(stored, target):
            return False
        try:
            confirmed = self.telegram.verify_existing_text(
                int(stored), text, target
            )
            if confirmed is not True:
                return False
            self.record_status_media_kind(int(stored), "text", target)
        except Exception as exc:
            logger.warning(
                "Legacy status verification: {}", type(exc).__name__
            )
            return False
        return True

    def graphic_channel_opted_in(self) -> bool:
        """Require an explicit channel and two independent deployment gates."""

        return bool(
            self.cfg.telegram_status_chat_id
            and self.cfg.telegram_graphic_channel_enabled
            and self.cfg.telegram_graphic_owner_approved
        )

    def schedule_in_channel(self) -> bool:
        """Return whether the channel post shows the outage schedule."""

        return self.telegram.enabled and (
            self.cfg.telegram_yasno_status_enabled
            or self.graphic_channel_opted_in()
        )

    def graphic_status_media(
        self, text: str, folder: str
    ) -> tuple[Path | None, str]:
        """Build a validated card and prepare its text fallback."""

        caption = text[:1024]
        image = Path(folder) / "channel-status.png"
        try:
            payload = private_graphic_preview_state(self)
            render_card_png(json.loads(payload), image)
            Telegram.validate_status_photo(image, "")
        except Exception as exc:
            logger.warning("Graphic render fallback: {}", type(exc).__name__)
            return None, caption
        return image, caption

    def send_graphic_candidate(
        self, text: str, folder: str, notify: bool
    ) -> tuple[int, str]:
        """Send text only if no photo could have been published."""

        image, _ = self.graphic_status_media(text, folder)
        target = self.telegram.status_chat_id
        if image is not None:
            try:
                result = self.telegram.send_status_photo(
                    image, "", target, notify=notify
                )
                return result, "photo"
            except TelegramPhotoRejected:
                logger.warning("Telegram rejected status photo; sending text")
        result = self.telegram.send(text, notify=notify, chat_id=target)
        return result, "text"

    def publish_graphic_status(
        self,
        text: str,
        notify: bool = False,
        *,
        recovery: bool = False,
        mark: tuple[str, str] | None = None,
    ) -> bool:
        """Serialize channel mutations and preserve status identity.

        ``mark`` is a name and value to save together with the new post.
        """

        # Polling already holds config_lock. Keep the same lock order here.
        with self.config_lock, self.status_publish_lock:
            return self._publish_graphic_status_locked(
                text, notify, recovery=recovery, mark=mark
            )

    def new_post_must_wait(self, recovery: bool) -> bool:
        """Return whether a new post is not allowed yet.

        It waits for the check of an uncertain text post and, after a
        recovery, for the public power-on notice.
        """

        return self.legacy_confirmation_pending() or bool(
            not recovery
            and self.cfg.telegram_power_notice_channel
            and self.storage.get_meta(RECOVERY_ROTATION_PENDING_KEY)
        )

    def ready_for_new_post(self, pending_key: str) -> bool:
        """Check that no post is unconfirmed and Telegram answers right now.

        A new post sent while Telegram fails may or may not appear in the
        channel. The bot then stops posting until an administrator checks
        it, so it is better to wait and try again later.
        """

        if self.storage.get_meta(pending_key) is not None:
            return False
        try:
            self.telegram.get_me()
        except RuntimeError as exc:
            logger.warning("New status post waits for Telegram: {}", exc)
            return False
        return True

    def _publish_graphic_status_locked(
        self,
        text: str,
        notify: bool = False,
        *,
        recovery: bool = False,
        mark: tuple[str, str] | None = None,
    ) -> bool:
        """Persist unresolved uploads so retries cannot duplicate posts."""

        # Guard the edit path too when no previous post is bound.
        if self.new_post_must_wait(recovery):
            return False
        key = self.status_message_key()
        old_id = self.storage.get_meta(key)
        pending_key = "telegram_graphic_publish_pending"
        if not self.ready_for_new_post(pending_key):
            return False
        if old_id and self.status_media_kind() not in {"photo", "text"}:
            return False
        target = self.telegram.status_chat_id
        intent = f"{target}:{old_id or 'new'}"
        try:
            if not self.storage.reserve_status_post(pending_key, intent):
                return False
            with tempfile.TemporaryDirectory(
                prefix="shelly-status-"
            ) as folder:
                new_id, kind = self.send_graphic_candidate(
                    text, folder, notify
                )
            self.storage.bind_status_post(
                key, new_id, target, kind, (pending_key, intent), mark
            )
        except Exception as exc:
            self.note_failed_graphic_publish(exc, pending_key, intent)
            return False
        self.delete_previous_voltage_status(old_id, new_id)
        self.ensure_status_pinned(new_id)
        return True

    def note_failed_graphic_publish(
        self, exc: Exception, pending_key: str, intent: str
    ) -> None:
        """Unblock after a clear refusal; keep the marker if unsure.

        A clear refusal means Telegram created nothing, so the marker can go
        and the next try is safe. Any other error may have left a post in
        the channel, so the marker stays until an administrator checks it
        (see /status_reconcile).
        """

        if isinstance(exc, TelegramSendRefused):
            self.storage.release_status_post(pending_key, intent)
            logger.warning("Graphic publish refused by Telegram: {}", exc)
            return
        # Telegram errors are already cleaned of secrets; others are not.
        detail = str(exc) if isinstance(exc, RuntimeError) else ""
        logger.warning(
            "Graphic publish result unknown for {}: {} {}",
            intent,
            type(exc).__name__,
            detail,
        )

    def update_graphic_status(self, text: str) -> bool:
        """Serialize verified edits with any concurrent new publication."""

        with self.config_lock, self.status_publish_lock:
            return self._update_graphic_status_locked(text)

    def _update_graphic_status_locked(self, text: str) -> bool:
        """Refresh a verified photo without resolving an uncertain send."""

        if self.legacy_confirmation_pending():
            return False
        stored = self.storage.get_meta(self.status_message_key())
        pending = self.storage.get_meta("telegram_graphic_publish_pending")
        if pending is not None:
            target = self.telegram.status_chat_id
            if (
                not self.valid_legacy_status_target(stored, target)
                or pending != f"{target}:{stored}"
                or self.status_media_kind() != "photo"
            ):
                return False
        if not stored:
            return self._publish_graphic_status_locked(text, notify=False)
        with tempfile.TemporaryDirectory(prefix="shelly-status-") as folder:
            image, caption = self.graphic_status_media(text, folder)
            return self.edit_existing_status_media(text, caption, image)

    def legacy_media_guard(self, text: str) -> bool | None:
        """Keep rollback text safe when a photo or uncertain upload exists."""

        if self.legacy_confirmation_pending():
            return False
        if not self.cfg.telegram_status_chat_id:
            return None
        pending = self.storage.get_meta("telegram_graphic_publish_pending")
        if pending is not None:
            return False
        marker = self.storage.get_meta("telegram_status_media_identity")
        if not isinstance(marker, str) or not marker:
            return None
        kind = self.status_media_kind()
        if kind == "text":
            return None
        if kind != "photo":
            now = time.monotonic()
            last = getattr(self, "_media_mismatch_log_at", float("-inf"))
            if now - last >= 300:
                logger.warning(
                    "Telegram status media identity mismatch; "
                    "owner reconciliation required"
                )
                self._media_mismatch_log_at = now
            return False
        try:
            current = int(self.storage.get_meta(self.status_message_key()))
            self.telegram.edit_photo_caption(
                current, text[:1024], self.telegram.status_chat_id
            )
        except Exception as exc:
            logger.warning(
                "Photo rollback edit blocked: {}", type(exc).__name__
            )
            return False
        return True

    def upsert_status_message(self, text: str, key: str, target: str) -> bool:
        """Route status edits to the explicitly selected presentation mode."""

        if self.legacy_confirmation_pending():
            return False
        if self.graphic_channel_opted_in():
            if (
                key != self.status_message_key()
                or target != self.telegram.status_chat_id
            ):
                return False
            return self.update_graphic_status(text)
        fallback = self.legacy_media_guard(text)
        if fallback is not None:
            return fallback
        return self.upsert_text_status_message(text, key, target)

    def send_confirmed_text_post(
        self,
        text: str,
        key: str,
        target: str,
        *,
        mark: tuple[str, str] | None = None,
        **options,
    ) -> int:
        """Reserve an intent before sending; leave it on uncertain result."""

        # An error here stops the post before anything is sent or reserved.
        self.telegram.get_me()
        token = self.storage.reserve_text_post()
        if token is None:
            raise RuntimeError("Telegram text send requires reconciliation")
        message_id = self.telegram.send(text, chat_id=target, **options)
        self.storage.bind_text_post(
            key, message_id, target, pending_token=token, mark=mark
        )
        return message_id

    def upsert_text_status_message(
        self, text: str, key: str, target: str
    ) -> bool:
        """Preserve the existing plain-text status lifecycle."""

        stored = self.storage.get_meta(key)
        markup = self.status_keyboard()
        try:
            if stored:
                self.telegram.edit(
                    int(stored), text, reply_markup=markup, chat_id=target
                )
            else:
                self.send_confirmed_text_post(
                    text, key, target, reply_markup=markup
                )
                self.storage.delete_meta(
                    "voltage_status_edit_window_started_at"
                )
            return True
        except Exception as exc:
            if stored and message_not_modified(exc):
                logger.debug("Telegram status message is already current")
                return True
            if not (stored and message_missing(exc)):
                logger.warning("Telegram status update failed: {}", exc)
                return False
        try:
            new_id = self.send_confirmed_text_post(
                text, key, target, reply_markup=markup
            )
            self.delete_previous_voltage_status(stored, new_id)
            self.storage.delete_meta("voltage_status_edit_window_started_at")
            return True
        except Exception as exc:
            logger.warning("Telegram status recreation failed: {}", exc)
            return False

    def update_status(self) -> None:
        """Create or edit the stable Telegram message."""

        if not self.telegram.enabled:
            return
        snap = self.state.snapshot()
        voltage = None if snap["voltage"] is None else float(snap["voltage"])
        connectivity = str(snap["connectivity"])
        if not self.telegram_due(voltage, connectivity):
            return
        phases = self.phase_statuses()
        if connectivity == "online" and self.storage.get_meta(
            RECOVERY_ROTATION_PENDING_KEY
        ):
            duration = self.last_recovery_duration
            if duration is None:
                duration = self.storage.latest_closed_outage_duration()
            self.rotate_status_after_recovery(duration or 0.0)
            return
        key = self.status_message_key()
        if not self.upsert_status_message(
            channel_status_text(self), key, self.telegram.status_chat_id
        ):
            return
        latest_id = self.storage.get_meta(key)
        if (
            latest_id
            and self.storage.get_meta("telegram_graphic_publish_pending")
            is None
        ):
            self.ensure_status_pinned(int(latest_id))
        self.last_sent_voltage = voltage
        self.last_sent_connectivity = connectivity
        self.last_sent_phases = phases
        self.last_telegram = time.monotonic()
        self.last_status_success = self.last_telegram

    def ensure_status_pinned(self, message_id: int) -> None:
        """Pin a channel status once; failures are non-fatal."""

        if self.legacy_confirmation_pending():
            return
        if not self.pin_status or not self.cfg.telegram_status_chat_id:
            return
        stored = self.storage.get_meta("telegram_status_pinned_id")
        if stored == str(message_id):
            return
        try:
            self.telegram.pin(message_id, self.telegram.status_chat_id)
            self.storage.set_meta("telegram_status_pinned_id", str(message_id))
        except Exception as exc:
            logger.warning("Telegram status pin failed: {}", exc)

    def disable_status_pin(self) -> None:
        """Unpin the current status when pinning is disabled."""

        if self.legacy_confirmation_pending():
            return
        pinned = self.storage.get_meta("telegram_status_pinned_id")
        if not pinned or not self.cfg.telegram_status_chat_id:
            return
        try:
            self.telegram.unpin(int(pinned), self.telegram.status_chat_id)
        except Exception as exc:
            logger.warning("Telegram status unpin failed: {}", exc)
            return
        self.storage.delete_meta("telegram_status_pinned_id")

    def sync_status_pin_setting(self) -> None:
        """Apply the current pin setting to the existing status message."""

        current = self.storage.get_meta(self.status_message_key())
        if self.pin_status:
            if current:
                self.ensure_status_pinned(int(current))
            return
        self.disable_status_pin()

    def clear_status_controls(self) -> None:
        """Remove legacy inline buttons from the current public status."""

        if self.legacy_confirmation_pending():
            return
        if not self.cfg.telegram_status_chat_id:
            return
        current = self.storage.get_meta(self.status_message_key())
        if not current:
            return
        try:
            self.telegram.clear_reply_markup(
                int(current), self.telegram.status_chat_id
            )
        except Exception as exc:
            if not message_not_modified(exc):
                logger.warning(
                    "Telegram status control cleanup failed: {}", exc
                )

    def rotate_status_after_recovery(self, duration: float) -> None:
        """Keep the old channel status until its replacement is published."""

        if self.legacy_confirmation_pending() or not self.telegram.enabled:
            return
        pending_at = self.storage.get_meta(RECOVERY_ROTATION_PENDING_KEY)
        self.last_recovery_duration = duration
        self.last_recovery_at = float(pending_at or time.time())
        key = self.status_message_key()
        old_id = self.storage.get_meta(key)
        if self.graphic_channel_opted_in():
            channel = self.cfg.telegram_power_notice_channel
            if channel:
                self.rotate_after_public_power_notice(channel, duration)
            else:
                self.rotate_graphic_status_after_recovery()
            return
        if self.rotate_legacy_photo_after_recovery():
            return
        try:
            new_id = self.send_confirmed_text_post(
                multiphase_status_text(self),
                key,
                self.telegram.status_chat_id,
                reply_markup=self.status_keyboard(),
            )
        except Exception as exc:
            logger.warning("Telegram recovery status publish failed: {}", exc)
            self.storage.set_meta(
                RECOVERY_ROTATION_PENDING_KEY, str(self.last_recovery_at)
            )
            self.last_telegram = NEVER
            self.last_sent_connectivity = None
            return
        self.storage.delete_meta(RECOVERY_ROTATION_PENDING_KEY)
        self.storage.delete_meta("voltage_status_edit_window_started_at")
        self.delete_previous_voltage_status(old_id, new_id)
        self.ensure_status_pinned(new_id)
        self.finish_voltage_status_update()

    def rotate_legacy_photo_after_recovery(self) -> bool:
        """Keep a rollback photo current without publishing another post."""

        fallback = self.legacy_media_guard(multiphase_status_text(self))
        if fallback is None:
            return False
        if fallback:
            self.storage.delete_meta(RECOVERY_ROTATION_PENDING_KEY)
            self.finish_voltage_status_update()
        return True

    def notice_channel_verified(self, channel: str) -> bool:
        """Verify the public name belongs to this bot's status destination."""

        if not CHANNEL_NAME.fullmatch(channel):
            return False
        target = self.telegram.status_chat_id
        binding = channel, target
        if getattr(self, "verified_power_notice_channel", None) == binding:
            return True
        chat = self.telegram.call("getChat", {"chat_id": target})
        if (
            not isinstance(chat, dict)
            or chat.get("type") != "channel"
            or str(chat.get("username", "")).lower() != channel
            or str(chat.get("id")) != target
        ):
            return False
        self.verified_power_notice_channel = binding
        return True

    def public_power_notice(
        self, channel: str, started_at: float, recovered_at: float
    ) -> int | None:
        """Return the post about this recovery, if it is visible."""

        try:
            if not self.notice_channel_verified(channel):
                return None
            return read_power_recovery(channel, started_at, recovered_at)
        except (OSError, RuntimeError, ValueError) as exc:
            logger.debug("Power notice unavailable: {}", type(exc).__name__)
            return None

    def rotate_after_public_power_notice(
        self, channel: str, duration: float
    ) -> None:
        """Keep editing the card until the power-on notice is visible."""

        self.storage.set_meta(
            RECOVERY_ROTATION_PENDING_KEY, str(self.last_recovery_at)
        )
        online = self.all_phases_online()
        notice = (
            self.current_power_notice(channel, duration) if online else None
        )
        # Fall back only while every phase is online: a new outage during
        # the wait must never publish a "power is back" card.
        if online and notice is None and self.power_notice_wait_expired():
            self.rotate_graphic_status_after_recovery()
            return
        current = self.storage.get_meta(self.status_message_key())
        already_after = (
            notice is not None
            and self.valid_legacy_status_target(
                current, self.telegram.status_chat_id
            )
            and int(current) > notice
        )
        if notice is not None and not already_after:
            self.rotate_graphic_status_after_recovery()
            return
        if current and self.update_graphic_status(
            multiphase_status_text(self)
        ):
            pending = self.storage.get_meta("telegram_graphic_publish_pending")
            if already_after and pending is None:
                self.storage.delete_meta(RECOVERY_ROTATION_PENDING_KEY)
                self.storage.delete_meta(
                    "voltage_status_edit_window_started_at"
                )
            self.finish_voltage_status_update()

    def all_phases_online(self) -> bool:
        """Tell whether every monitored phase is online right now."""

        states = (
            self.phase_states[phase].snapshot()
            for phase in self.active_phases()
        )
        return all(state["connectivity"] == "online" for state in states)

    def current_power_notice(
        self, channel: str, duration: float
    ) -> int | None:
        """Look for this recovery's public notice in the channel."""

        return self.public_power_notice(
            channel.lower(),
            self.last_recovery_at - duration,
            self.last_recovery_at,
        )

    def power_notice_wait_expired(self) -> bool:
        """Tell whether the bot has waited long enough for the notice.

        Without a limit, a notice that was never posted or was deleted
        from the public page would keep the old card forever. After
        TELEGRAM_POWER_NOTICE_MAX_WAIT_MIN the bot publishes the new card
        on its own and logs a warning, so the missing notice stays visible.
        """

        waited = time.time() - self.last_recovery_at
        if waited < self.cfg.telegram_power_notice_max_wait_sec:
            return False
        logger.warning(
            "No public power-on notice {} minutes after recovery; "
            "publishing the status card without it",
            int(waited // 60),
        )
        return True

    def rotate_graphic_status_after_recovery(self) -> None:
        """Preserve pending recovery on an unverified media publish."""

        text = multiphase_status_text(self)
        if self.publish_graphic_status(text, recovery=True):
            self.storage.delete_meta(RECOVERY_ROTATION_PENDING_KEY)
            self.storage.delete_meta("voltage_status_edit_window_started_at")
            self.finish_voltage_status_update()
            return
        self.storage.set_meta(
            RECOVERY_ROTATION_PENDING_KEY, str(self.last_recovery_at)
        )
        if self.storage.get_meta(
            "telegram_graphic_publish_pending"
        ) is not None and self.update_graphic_status(
            multiphase_status_text(self)
        ):
            # Keep both intents unresolved; only the existing photo changed.
            self.finish_voltage_status_update()
            return
        self.last_telegram = NEVER
        self.last_sent_connectivity = None

    def voltage_status_edit_window_active(self, happened_at: float) -> bool:
        """Return whether the current voltage episode may reuse its message."""

        if not self.storage.get_meta(self.status_message_key()):
            return False
        raw = self.storage.get_meta("voltage_status_edit_window_started_at")
        if not raw:
            return False
        try:
            started_at = float(raw)
        except ValueError:
            self.storage.delete_meta("voltage_status_edit_window_started_at")
            return False
        age = happened_at - started_at
        return 0 <= age <= self.status_edit_window_min * 60

    def finish_voltage_status_update(self) -> None:
        """Remember the latest state after a successful Telegram update."""

        snap = self.state.snapshot()
        self.last_sent_voltage = snap["voltage"]
        self.last_sent_connectivity = str(snap["connectivity"])
        self.last_sent_phases = self.phase_statuses()
        self.last_telegram = time.monotonic()
        self.last_status_success = self.last_telegram

    def edit_voltage_status(self, old_id: str) -> bool | None:
        """Return success, failure, or None if the message needs replacing."""

        text = multiphase_status_text(self)
        if self.graphic_channel_opted_in():
            if not self.update_graphic_status(text):
                return False
            self.finish_voltage_status_update()
            return True
        fallback = self.legacy_media_guard(text)
        if fallback is not None:
            if fallback:
                self.finish_voltage_status_update()
            return fallback
        try:
            self.telegram.edit(
                int(old_id),
                multiphase_status_text(self),
                chat_id=self.telegram.status_chat_id,
            )
        except Exception as exc:
            if message_missing(exc):
                return None
            if not message_not_modified(exc):
                logger.warning("Telegram voltage status edit failed: {}", exc)
                return False
        self.finish_voltage_status_update()
        return True

    def replace_graphic_voltage_status(
        self, notify: bool, happened_at: float
    ) -> bool:
        """Keep voltage notification semantics with a verified photo status."""

        old_id = self.storage.get_meta(self.status_message_key())
        if old_id and self.voltage_status_edit_window_active(happened_at):
            return self.edit_voltage_status(old_id) is True
        if not self.publish_graphic_status(
            multiphase_status_text(self), notify=notify
        ):
            return False
        if notify:
            self.storage.set_meta(
                "last_voltage_notification_at", str(happened_at)
            )
        self.storage.set_meta(
            "voltage_status_edit_window_started_at", str(happened_at)
        )
        self.finish_voltage_status_update()
        return True

    def replace_voltage_status(self, notify: bool, happened_at: float) -> bool:
        """Edit an active episode or safely replace the shared status."""

        if self.graphic_channel_opted_in():
            return self.replace_graphic_voltage_status(notify, happened_at)
        fallback = self.legacy_media_guard(multiphase_status_text(self))
        if fallback is not None:
            if fallback:
                self.finish_voltage_status_update()
            return fallback
        key = self.status_message_key()
        old_id = self.storage.get_meta(key)
        if old_id and self.voltage_status_edit_window_active(happened_at):
            edited = self.edit_voltage_status(old_id)
            # A temporary edit failure must not create a duplicate post.
            if edited is not None:
                return edited
        try:
            new_id = self.send_confirmed_text_post(
                multiphase_status_text(self),
                key,
                self.telegram.status_chat_id,
                notify=notify,
            )
        except Exception as exc:
            logger.warning("Telegram voltage status publish failed: {}", exc)
            return False
        if notify:
            self.storage.set_meta(
                "last_voltage_notification_at", str(happened_at)
            )
        # Keep the original start through recovery and repeated transitions.
        self.storage.set_meta(
            "voltage_status_edit_window_started_at", str(happened_at)
        )
        self.delete_previous_voltage_status(old_id, new_id)
        self.ensure_status_pinned(new_id)
        self.finish_voltage_status_update()
        return True

    def maybe_republish_for_emergency(self) -> None:
        """Send a new post when emergency shutdowns begin or end.

        Neither source needs the meter, so this also works while the power
        is off: one is the saved YASNO answer for the whole group, the
        other is a notice of another bot in the same channel.
        """

        clock = time.monotonic()
        if clock < self.next_emergency_check or not self.schedule_in_channel():
            return
        self.next_emergency_check = clock + EMERGENCY_CHECK_SECONDS
        self.republish_for_yasno()
        if self.emergency_notice_is_newer():
            self.republish_status()

    def republish_for_yasno(self) -> None:
        """Send a new post when the emergency state of YASNO changes.

        The state is saved in one step with the number of the new post, so
        a stop of the bot cannot separate them. The first known state is
        saved without a new post, because nothing has changed yet.
        """

        active = emergency_shutdowns(self.cfg, time.time())
        if active is None:
            return
        chat = self.telegram.status_chat_id
        key = f"{EMERGENCY_STATE_KEY}:{chat}:{self.cfg.yasno_group}"
        state = "on" if active else "off"
        shown = self.storage.get_meta(key)
        if shown is None:
            self.storage.set_meta(key, state)
        elif shown != state and self.republish_status((key, state)):
            logger.info("Emergency shutdowns are {}", state)

    def emergency_notice_is_newer(self) -> bool:
        """Return whether an emergency notice stands below the card.

        The numbers of the posts in one channel only grow, so a new card
        always gets a higher number than the notice. Nothing has to be
        saved: the next check sees that the card is already below it.
        """

        channel = self.cfg.telegram_power_notice_channel.lower()
        card = self.storage.get_meta(self.status_message_key())
        if not (channel and card and self.graphic_channel_opted_in()):
            return False
        try:
            if not self.notice_channel_verified(channel):
                return False
            notice = read_emergency_notice(channel)
        except (OSError, RuntimeError, ValueError) as exc:
            logger.debug("Emergency notice: {}", type(exc).__name__)
            return False
        return notice is not None and notice > int(card)

    def republish_status(self, mark: tuple[str, str] | None = None) -> bool:
        """Replace the status post with a new one, without a sound.

        ``mark`` is a name and value to save together with the new post.
        """

        text = channel_status_text(self)
        if self.graphic_channel_opted_in():
            # After a recovery the next post waits for the public power-on
            # notice. If a phase is lost again, there is nothing to wait for.
            lost = not self.all_phases_online()
            done = self.publish_graphic_status(text, recovery=lost, mark=mark)
        else:
            done = self.republish_text_status(text, mark)
        if done:
            self.finish_voltage_status_update()
        return done

    def republish_text_status(
        self, text: str, mark: tuple[str, str] | None = None
    ) -> bool:
        """Replace a text post; a photo left from before is only edited."""

        fallback = self.legacy_media_guard(text)
        if fallback is not None:
            if fallback and mark is not None:
                self.storage.set_meta(*mark)
            return fallback
        key = self.status_message_key()
        old_id = self.storage.get_meta(key)
        try:
            new_id = self.send_confirmed_text_post(
                text, key, self.telegram.status_chat_id, mark=mark
            )
        except Exception as exc:
            logger.warning("Telegram status replacement failed: {}", exc)
            return False
        self.delete_previous_voltage_status(old_id, new_id)
        self.ensure_status_pinned(new_id)
        return True

    def cleanup_status_step(
        self, chat: str, message_id: int, step: str
    ) -> bool:
        """Perform one idempotent operation and persist the resulting step."""

        try:
            if step == "unpin":
                self.telegram.unpin(message_id, chat)
            else:
                self.telegram.delete(message_id, chat)
        except Exception as exc:
            missing = f"message to {step} not found"
            if missing not in str(exc).lower():
                logger.warning("Telegram status {} retry queued", step)
                self.storage.advance_status_cleanup(
                    chat,
                    message_id,
                    "retry",
                    time.time() + STATUS_CLEANUP_RETRY_SECONDS,
                )
                return False
        self.storage.advance_status_cleanup(chat, message_id, step)
        return True

    def delete_previous_status(self, message_id: int | None = None) -> None:
        """Resume one queued cleanup without acting on the active message."""

        with self.status_cleanup_lock:
            chat = self.telegram.status_chat_id
            current = self.storage.get_meta(self.status_message_key())
            if not current or self.status_media_kind() not in {
                "text",
                "photo",
            }:
                return
            row = self.storage.next_status_cleanup(
                chat, time.time(), message_id
            )
            if row is None:
                return
            old_id, needs_unpin = row
            if old_id >= int(current):
                return
            if needs_unpin and not self.cleanup_status_step(
                chat, old_id, "unpin"
            ):
                return
            self.cleanup_status_step(chat, old_id, "delete")

    def delete_previous_voltage_status(
        self, old_id: str | None, new_id: int
    ) -> None:
        """Clean the verified previous status immediately after replacement."""

        if (
            old_id
            and old_id.isascii()
            and old_id.isdecimal()
            and 0 < int(old_id) < new_id
        ):
            try:
                self.delete_previous_status(int(old_id))
            except sqlite3.Error:
                logger.warning("Telegram status cleanup remains queued")

    def maybe_cleanup_status(self) -> None:
        """Resume queued cleanup after restarts at a bounded rate."""

        now = time.monotonic()
        if not self.telegram.enabled or now < self.next_status_cleanup:
            return
        self.next_status_cleanup = now + STATUS_CLEANUP_RETRY_SECONDS
        self.delete_previous_status()
