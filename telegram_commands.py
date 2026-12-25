"""Answer the commands and buttons of the Telegram chat.

`TelegramCommands` is a part of the `Monitor` class of `app.py`, kept in
its own file. It checks who sent a command, runs it and sends the answer.
Commands for administrators work only in a private chat with the bot.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import time
from pathlib import Path

from loguru import logger

from advanced_features import chart_png, export_csv
from apartment_phases import ApartmentRegistry, apartment_command
from app_config import VERSION
from message_text import multiphase_status_text, phase_line
from schedule_preview import (
    compact_preview_text,
    private_graphic_preview_state,
    private_widget_preview_text,
)
from storage import GRAPHIC_PUBLISH_PENDING_KEY
from telegram_card_png import render_card_png
from telegram_client import message_not_modified
from telegram_i18n import tr
from telegram_widget_fallback import widget_fallback_text
from update_info import release_notice

MENU_ALLOWED_ACTIONS = (
    "status",
    "settings",
    "today",
    "outages",
    "chart",
    "help",
    "apartments",
    "updates",
    "events",
    "summary",
)


class TelegramCommands:
    """The commands part of `Monitor`: access checks and answers."""

    def is_admin(self, user_id: str) -> bool:
        """Return whether a Telegram user may change runtime settings."""

        return user_id in self.cfg.telegram_admin_user_ids

    def handle_callback(self, update: dict) -> None:
        """Handle one localized admin settings callback."""

        query = update.get("callback_query") or {}
        if str(query.get("data", "")).startswith("apt:list:"):
            self.handle_apartment_callback(query)
            return
        if str(query.get("data", "")).startswith("menu:"):
            self.handle_menu_callback(query)
            return
        if str(query.get("data", "")).startswith("view:"):
            self.handle_status_callback(query)
            return
        context = self.settings_callback_context(query)
        if context is None:
            return
        callback_id, user_id, message, action = context
        try:
            page, setting = self.settings_callback_action(action)
            if setting is not None:
                self.apply_settings_callback(setting, user_id)
                self.telegram.answer_callback(
                    callback_id, tr(self.language, "saved")
                )
            else:
                self.telegram.answer_callback(callback_id)
            self.telegram.edit(
                int(message["message_id"]),
                self.settings_page_text(page),
                self.settings_keyboard(page),
            )
        except Exception as exc:
            logger.warning("Telegram settings callback failed: {}", exc)
            self.telegram.answer_callback(
                callback_id, tr(self.language, "settings_error")
            )

    def message_sender_allowed(self, msg: dict) -> bool:
        """Return whether a Telegram message sender may use commands."""

        if not self.cfg.telegram_allowed_user_ids:
            return True
        sender = msg.get("from") or {}
        sender_id = str(sender.get("id", ""))
        return sender_id in self.cfg.telegram_allowed_user_ids

    def handle_settings_command(self, sender_id: str) -> None:
        """Send settings and show edit controls only to an administrator."""

        keyboard = (
            self.settings_keyboard() if self.is_admin(sender_id) else None
        )
        try:
            self.telegram.send(
                self.settings_page_text("main"), reply_markup=keyboard
            )
        except Exception as exc:
            logger.warning("Telegram settings response failed: {}", exc)

    def send_command_response(self, command: str) -> None:
        """Send one simple text response for a Telegram command."""

        text = self.command_text(command)
        if not text:
            return
        keyboard = self.main_menu_keyboard() if command == "/start" else None
        try:
            if keyboard is None:
                self.telegram.send(text)
            else:
                self.telegram.send(text, reply_markup=keyboard)
        except Exception as exc:
            logger.warning("Telegram command response failed: {}", exc)

    def main_menu_keyboard(self) -> dict:
        """Build localized navigation for the private control chat."""

        rows = (
            ("status", "events"),
            ("today", "summary"),
            ("chart", "settings"),
            ("outages", "help"),
            ("apartments", "updates"),
        )
        return {
            "inline_keyboard": [
                [
                    {
                        "text": tr(self.language, "menu_" + action),
                        "callback_data": "menu:" + action,
                    }
                    for action in row
                ]
                for row in rows
            ]
        }

    def handle_menu_callback(self, query: dict) -> None:
        """Authorize menu navigation using the control chat access rules."""

        message = query.get("message") or {}
        user = query.get("from") or {}
        if (
            str(message.get("chat", {}).get("id", ""))
            != self.cfg.telegram_chat_id
        ):
            return
        if not self.message_sender_allowed({"from": user}):
            return
        action = str(query.get("data", "")).removeprefix("menu:")
        if action not in MENU_ALLOWED_ACTIONS:
            return
        self.telegram.answer_callback(str(query.get("id", "")))
        if action == "apartments":
            self.handle_apartments_command(
                str(user.get("id", "")), ["/apartments", "list"]
            )
        elif action == "updates":
            self.handle_updates_command(str(user.get("id", "")))
        elif action == "settings":
            self.handle_settings_command(str(user.get("id", "")))
        elif action == "chart":
            self.handle_file_command("/chart", ["/chart"])
        else:
            text = self.command_text("/" + action)
            self.edit_menu_response(int(message["message_id"]), text)

    def edit_menu_response(self, message_id: int, text: str) -> None:
        """Allow repeated clicks when Telegram already has the same text."""

        try:
            self.telegram.edit(
                message_id, text, reply_markup=self.main_menu_keyboard()
            )
        except Exception as exc:
            if not message_not_modified(exc):
                raise

    def full_status_text(self) -> str:
        """Combine voltage readings with the active safe settings."""

        with self.config_lock:
            return multiphase_status_text(self) + "\n\n" + self.settings_text()

    def handle_private_admin_message(self, msg: dict) -> bool:
        """Allow administrator-only commands in a direct chat."""

        chat = msg.get("chat") or {}
        sender_id = str((msg.get("from") or {}).get("id", ""))
        if (
            chat.get("type") != "private"
            or str(chat.get("id", "")) != sender_id
            or not self.is_admin(sender_id)
        ):
            return False
        parts = str(msg.get("text", "")).split()
        if not parts:
            return False
        command = parts[0].split("@")[0].lower()
        if command == "/updates":
            self.handle_updates_command(sender_id)
        elif command == "/apartments":
            self.handle_apartments_command(sender_id, parts)
        elif command == "/schedule":
            self.telegram.send(
                self.schedule_text(), notify=False, chat_id=sender_id
            )
        elif command == "/preview":
            self.send_compact_preview(sender_id)
        elif command == "/widget_preview":
            self.send_private_widget_preview(sender_id)
        elif command == "/graphic_preview":
            self.send_private_graphic_preview(sender_id)
        elif command == "/view":
            self.change_private_preview_layout(sender_id, parts)
        elif command == "/week":
            self.handle_private_weekly(sender_id, parts)
        elif command == "/status_reconcile":
            self.handle_status_reconcile(sender_id, parts)
        else:
            return False
        return True

    def handle_status_reconcile(
        self, sender_id: str, parts: list[str]
    ) -> None:
        """Clear an unconfirmed status send after a person checked the channel.

        The administrator names the post the bot tried to replace, for
        example "/status_reconcile 1935". The marker is removed only if it
        still points at that post, so a typo or a newer send is left alone.
        The pending replacement after a power return is kept, so the bot
        publishes the new status post on its next cycle.
        """

        # Same lock as publishing: never remove the marker mid-send.
        with self.status_publish_lock:
            pending = self.storage.get_meta(GRAPHIC_PUBLISH_PENDING_KEY)
            target = self.telegram.status_chat_id
            asked = f"{target}:{parts[1]}" if len(parts) == 2 else None
            done = (
                pending is not None
                and pending == asked
                and self.storage.release_status_post(
                    GRAPHIC_PUBLISH_PENDING_KEY, pending
                )
            )
        if done:
            self.storage.audit_setting(
                sender_id, "status_reconcile", pending, "cleared"
            )
            text = tr(self.language, "status_reconcile_done")
        else:
            current = pending.rpartition(":")[2] if pending else "-"
            text = tr(self.language, "status_reconcile_usage", old_id=current)
        self.telegram.send(text, notify=False, chat_id=sender_id)

    def handle_private_weekly(self, sender_id: str, parts: list[str]) -> None:
        """Serve manual reports and explicit weekly private subscriptions."""

        action = parts[1].lower() if len(parts) == 2 else ""
        if len(parts) == 1:
            message = self.weekly_summary_text()
        elif action not in {"subscribe", "unsubscribe"}:
            message = tr(self.language, "weekly_private_usage")
        else:
            try:
                self.save_private_weekly_preference(
                    sender_id, action == "subscribe"
                )
                key = (
                    "weekly_private_enabled"
                    if action == "subscribe"
                    else "weekly_private_disabled"
                )
                message = tr(self.language, key)
            except sqlite3.Error as exc:
                logger.warning(
                    "Weekly private preference failed: {}",
                    type(exc).__name__,
                )
                message = tr(self.language, "weekly_private_failed")
        self.telegram.send(message, notify=False, chat_id=sender_id)

    def save_private_weekly_preference(
        self, sender_id: str, enabled: bool
    ) -> None:
        """Persist one opt-in with an audit record, never global settings."""

        key = f"telegram_weekly_private_enabled_{sender_id}"
        value = "1" if enabled else "0"
        with self.config_lock:
            old = self.storage.get_meta(key) or "0"
            if value == old:
                return
            self.storage.set_meta(key, value)
            self.storage.audit_setting(
                sender_id, "private_weekly_digest", old, value
            )

    def private_preview_layout(self, sender_id: str) -> str:
        """Read one administrator's saved view without changing the channel."""

        if not self.storage.path.is_file():
            return "compact"
        try:
            value = self.storage.get_meta(
                f"telegram_private_preview_layout_{sender_id}"
            )
        except sqlite3.Error:
            return "compact"
        return value if value in {"compact", "detailed"} else "compact"

    def change_private_preview_layout(
        self, sender_id: str, parts: list[str]
    ) -> None:
        """Persist a validated private-chat view for this administrator."""

        layout = parts[1].lower() if len(parts) == 2 else ""
        if layout not in {"compact", "detailed"}:
            message = tr(self.language, "preview_layout_usage")
            self.telegram.send(message, notify=False, chat_id=sender_id)
            return
        try:
            with self.config_lock:
                old = self.private_preview_layout(sender_id)
                if old != layout:
                    key = f"telegram_private_preview_layout_{sender_id}"
                    self.storage.set_meta(key, layout)
                    self.storage.audit_setting(
                        sender_id, "private_preview_layout", old, layout
                    )
        except sqlite3.Error as exc:
            logger.warning(
                "Private preview preference failed: {}", type(exc).__name__
            )
            self.telegram.send(
                tr(self.language, "preview_layout_failed"),
                notify=False,
                chat_id=sender_id,
            )
            return
        self.send_compact_preview(
            sender_id,
            tr(
                self.language,
                "preview_layout_saved",
                mode=tr(self.language, "preview_layout_" + layout),
            ),
        )

    def send_compact_preview(self, sender_id: str, notice: str = "") -> None:
        """Send the selected private status silently, never to the channel."""

        try:
            layout = self.private_preview_layout(sender_id)
            message = (
                self.full_status_text()
                if layout == "detailed"
                else compact_preview_text(self)
            )
            if notice:
                message = notice + "\n\n" + message
            self.telegram.send(message, notify=False, chat_id=sender_id)
        except Exception as exc:
            logger.warning(
                "Private status preview failed: {}", exc.__class__.__name__
            )

    def send_private_widget_preview(self, sender_id: str) -> None:
        """Deliver widget fallback privately and silently on admin request."""

        try:
            text = private_widget_preview_text(self)
            self.telegram.send(text, notify=False, chat_id=sender_id)
        except Exception as exc:
            logger.warning(
                "Private widget preview failed: {}", type(exc).__name__
            )

    def send_private_graphic_preview(self, sender_id: str) -> None:
        """Send a single private PNG; never edit the public status channel."""

        try:
            payload = private_graphic_preview_state(self)
            caption = widget_fallback_text(payload)
            with tempfile.TemporaryDirectory(prefix="shelly-card-") as folder:
                image = Path(folder) / "status.png"
                render_card_png(json.loads(payload), image)
                self.telegram.send_file(
                    "sendPhoto", "photo", image, caption, chat_id=sender_id
                )
        except Exception as exc:
            logger.warning(
                "Private graphic preview failed: {}", type(exc).__name__
            )
            self.telegram.send(
                tr(self.language, "command_error", error="PreviewUnavailable"),
                notify=False,
                chat_id=sender_id,
            )

    def handle_update(self, update: dict) -> None:
        """Handle one authorized Telegram command."""

        msg = update.get("message") or update.get("channel_post")
        if not msg:
            return
        if self.handle_private_admin_message(msg):
            return
        if str(msg["chat"]["id"]) != self.cfg.telegram_chat_id:
            return
        if not self.message_sender_allowed(msg):
            return
        parts = str(msg.get("text", "")).split()
        if not parts:
            return
        command = parts[0].split("@")[0].lower()
        sender_id = str((msg.get("from") or {}).get("id", ""))
        if command in {"/schedule", "/widget_preview", "/graphic_preview"}:
            return  # Private admin only; never publish to the channel.
        if command == "/week" and len(parts) != 1:
            return
        if command in {"/chart", "/export"}:
            self.handle_file_command(command, parts)
        elif command in {"/quality", "/history", "/outages"}:
            self.handle_phase_command(command, parts)
        elif command == "/apartments":
            self.handle_apartments_command(sender_id, parts)
        elif command == "/updates":
            self.handle_updates_command(sender_id)
        elif command == "/maintenance":
            self.handle_maintenance(sender_id, parts)
        elif command == "/settings":
            self.handle_settings_command(sender_id)
        else:
            self.send_command_response(command)

    def handle_updates_command(self, sender_id: str) -> None:
        """Send release information only to a Telegram administrator."""

        if not sender_id or not self.is_admin(sender_id):
            return
        try:
            message = release_notice(VERSION, self.language)
        except (ValueError, OSError, KeyError) as exc:
            logger.warning(
                "GitHub release check failed: {}", exc.__class__.__name__
            )
            message = tr(self.language, "updates_check_failed")
        try:
            self.telegram.send(message, notify=False, chat_id=sender_id)
        except Exception as exc:
            logger.warning(
                "Private update check response failed: {}",
                exc.__class__.__name__,
            )

    def apartment_phase_keyboard(self) -> dict:
        """Build a phase selector for administrator private messages."""

        phases = ["all", *self.active_phases()]
        return {
            "inline_keyboard": [
                [
                    {
                        "text": phase.upper() if phase != "all" else "All",
                        "callback_data": "apt:list:" + phase,
                    }
                    for phase in phases
                ]
            ]
        }

    def handle_apartment_callback(self, query: dict) -> None:
        """Show a selected phase only in the administrator private chat."""

        user_id = str((query.get("from") or {}).get("id", ""))
        message = query.get("message") or {}
        chat = message.get("chat") or {}
        if not self.is_admin(user_id):
            return
        if str(chat.get("id", "")) != user_id:
            return
        phase = str(query.get("data", "")).removeprefix("apt:list:")
        if phase != "all" and phase not in self.active_phases():
            return
        parts = ["/apartments", "list"]
        if phase != "all":
            parts.append(phase)
        registry = ApartmentRegistry(self.cfg.database_path)
        registry.initialize()
        response = apartment_command(
            registry, parts, set(self.active_phases())
        )
        self.telegram.answer_callback(str(query.get("id", "")))
        self.telegram.edit(
            int(message["message_id"]),
            response,
            reply_markup=self.apartment_phase_keyboard(),
            chat_id=user_id,
        )

    def handle_apartments_command(
        self, sender_id: str, parts: list[str]
    ) -> None:
        """Manage apartment mappings in administrator direct messages."""

        if not sender_id or not self.is_admin(sender_id):
            return
        registry = ApartmentRegistry(self.cfg.database_path)
        try:
            registry.initialize()
            active = set(self.active_phases())
            response = apartment_command(registry, parts, active)
        except (ValueError, sqlite3.Error) as exc:
            response = f"Apartment mapping error: {exc}"
        try:
            self.telegram.send(
                response,
                notify=False,
                chat_id=sender_id,
                reply_markup=self.apartment_phase_keyboard(),
            )
        except Exception as exc:
            logger.warning(
                "Apartment mapping private response failed: {}",
                exc.__class__.__name__,
            )

    def command_phase_hours(self, parts: list[str]) -> tuple[str, int]:
        """Parse optional phase and hour arguments for export/chart."""

        phase = parts[1].upper() if len(parts) > 1 else "L1"
        phase = "L1" if phase == "L" else phase
        hours = int(parts[2]) if len(parts) > 2 else 24
        if not self.phase_configured(phase):
            raise ValueError("phase is not active for the selected model")
        if phase not in {"L1", "L2", "L3"}:
            raise ValueError("phase must be L1, L2 or L3")
        return phase, max(1, min(hours, 168))

    def handle_phase_command(self, command: str, parts: list[str]) -> None:
        """Handle phase-aware text analytics commands."""

        phase = parts[1].upper() if len(parts) > 1 else "L1"
        phase = "L1" if phase == "L" else phase
        if phase not in {"L1", "L2", "L3"}:
            self.telegram.send(tr(self.language, "phase_invalid"))
            return
        if not self.phase_configured(phase):
            self.telegram.send(
                tr(self.language, "phase_not_configured", phase=phase)
            )
            return
        if command == "/quality":
            hours = max(1, min(int(parts[2]) if len(parts) > 2 else 24, 168))
            text = self.quality_text(phase, hours)
        elif command == "/history":
            text = self.history_text(phase)
        else:
            text = self.outage_history_text(phase)
        self.telegram.send(text)

    def handle_file_command(self, command: str, parts: list[str]) -> None:
        """Generate and send a chart or CSV export."""

        try:
            phase, hours = self.command_phase_hours(parts)
            if command == "/chart":
                path = self.send_chart_file(phase, hours)
            else:
                path = self.send_export_file(phase, hours)
            path.unlink(missing_ok=True)
        except Exception as exc:
            logger.warning("Telegram file command failed: {}", exc)
            self.telegram.send(
                tr(self.language, "command_error", error=type(exc).__name__)
            )

    def send_chart_file(self, phase: str, hours: int) -> Path:
        """Create and send one localized chart file."""

        path = Path(f"/tmp/shelly-{phase.lower()}-{hours}h.png")
        count = chart_png(
            self.cfg.database_path,
            phase,
            hours,
            path,
            warning_low=self.warning_low,
            timezone=self.cfg.timezone,
        )
        caption = tr(
            self.language,
            "chart_caption",
            phase=self.phase_label(phase),
            hours=hours,
            count=count,
        )
        self.telegram.send_photo(path, caption)
        return path

    def send_export_file(self, phase: str, hours: int) -> Path:
        """Create and send one localized CSV export."""

        path = Path(f"/tmp/shelly-{phase.lower()}-{hours}h.csv")
        count = export_csv(
            self.cfg.database_path,
            phase,
            time.time() - hours * 3600,
            path,
        )
        caption = tr(
            self.language,
            "export_caption",
            phase=self.phase_label(phase),
            hours=hours,
            count=count,
        )
        self.telegram.send_document(path, caption)
        return path

    def handle_maintenance(self, sender_id: str, parts: list[str]) -> None:
        """Change maintenance mode for an authorized admin."""

        if not self.is_admin(sender_id):
            self.telegram.send(tr(self.language, "maintenance_admin_only"))
            return
        try:
            minutes = (
                0
                if len(parts) < 2 or parts[1].lower() == "off"
                else int(parts[1])
            )
            value = self.set_maintenance(max(0, min(minutes, 1440)))
            self.storage.audit_setting(sender_id, "maintenance", None, value)
            self.telegram.send(
                tr(self.language, "maintenance_status", value=value)
            )
        except ValueError:
            self.telegram.send(tr(self.language, "maintenance_usage"))

    def command_text(self, command: str) -> str | None:
        """Render localized command responses."""

        if command == "/start":
            return tr(self.language, "menu_title")
        if command == "/help":
            return tr(self.language, "help")
        if command == "/status":
            return self.full_status_text()
        if command == "/health":
            return self.health_text()
        reports = {
            "/quality": self.quality_text,
            "/summary": self.daily_summary_text,
            "/events": self.event_timeline_text,
            "/week": self.weekly_summary_text,
            "/audit": self.audit_text,
            "/device": self.device_health_text,
            "/schedule": self.schedule_text,
        }
        if command in reports:
            return reports[command]()
        known = {"/voltage", "/today", "/minmax", "/history", "/outages"}
        if command not in known:
            return None
        if self.state.snapshot()["voltage"] is None:
            return tr(self.language, "no_current")
        if command == "/voltage":
            return (
                tr(self.language, "phases_title")
                + "\n"
                + "\n".join(phase_line(self, p) for p in self.active_phases())
            )
        if command in {"/today", "/minmax"}:
            return multiphase_status_text(self)
        if command == "/history":
            return self.history_text()
        if command == "/outages":
            return self.outage_history_text()
        return None
