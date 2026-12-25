"""Send and edit Telegram messages through the Bot API.

`Telegram` makes the requests. The error classes tell whether Telegram
clearly refused a message or whether the result is unknown. Error texts
never contain the bot token or other data from the network.
"""

from __future__ import annotations

import json
import math
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from loguru import logger

from app_config import Config
from telegram_i18n import command_descriptions


def telegram_quiet_hours(cfg: Config, now: datetime | None = None) -> bool:
    """Return whether Telegram notifications must be silent now."""

    current = now or datetime.now(ZoneInfo(cfg.timezone))
    hour = current.hour
    start = cfg.telegram_quiet_start_hour
    end = cfg.telegram_quiet_end_hour
    if start == end:
        return True
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def safe_telegram_api_error(payload: object) -> str:
    """Redact untrusted Telegram details but preserve known status markers."""

    if not isinstance(payload, dict):
        return "Telegram API invalid response"
    code = payload.get("error_code")
    prefix = (
        f"Telegram API error {code}"
        if type(code) is int and 400 <= code <= 599
        else "Telegram API error"
    )
    raw = payload.get("description")
    if not isinstance(raw, str):
        return prefix
    text = raw.strip().lower()
    if text.startswith("bad request: "):
        text = text[len("bad request: ") :]
    markers = (
        "message is not modified",
        "message to edit not found",
        "message can't be edited",
        "message_id_invalid",
        "message to unpin not found",
        "message to delete not found",
    )
    for marker in markers:
        if text == marker or text.startswith(marker + ":"):
            return f"{prefix}: {marker}"
    return prefix


class TelegramPhotoRejected(RuntimeError):
    """Telegram explicitly rejected a photo upload without creating a post."""


class TelegramPhotoRateLimited(RuntimeError):
    """Telegram asked the bot to wait before another status photo edit."""


class TelegramSendRefused(RuntimeError):
    """Telegram answered with a 4xx error, so no post was created."""


def telegram_refused(payload: dict) -> bool:
    """Return true only for a clear Telegram 4xx answer.

    Telegram sends such an answer after it has decided not to post. A
    timeout, a broken connection or a 5xx answer leaves the result unknown,
    because the post may still have been created.
    """

    code = payload.get("error_code")
    return (
        payload.get("ok") is False and type(code) is int and 400 <= code < 500
    )


def telegram_upload_message_id(
    payload: object, http_status: int, method: str
) -> int:
    """Distinguish a rejected photo from an unknown upload outcome."""

    if not isinstance(payload, dict):
        raise RuntimeError("Telegram returned invalid JSON object")
    if payload.get("ok"):
        return int(payload["result"]["message_id"])
    detail = safe_telegram_api_error(payload)
    if (
        method == "sendPhoto"
        and http_status == 400
        and payload.get("ok") is False
        and payload.get("error_code") == 400
    ):
        raise TelegramPhotoRejected(detail)
    if telegram_refused(payload):
        raise TelegramSendRefused(detail)
    raise RuntimeError(detail)


class Telegram:
    """Small Telegram Bot API client with isolated long polling."""

    def __init__(self, cfg: Config) -> None:
        """Initialize Telegram API sessions and notification defaults."""
        self.cfg = cfg
        self.enabled = bool(cfg.telegram_token and cfg.telegram_chat_id)
        self.status_chat_id = (
            cfg.telegram_status_chat_id or cfg.telegram_chat_id
        )
        self.base = f"https://api.telegram.org/bot{cfg.telegram_token}"
        self.api_session = requests.Session()
        self.updates_session = requests.Session()
        self.api_lock = threading.Lock()
        self.photo_edit_retry_at = 0.0
        self.silent_default = cfg.telegram_silent_default
        self.quiet_enabled = True
        self.quiet_start_hour = cfg.telegram_quiet_start_hour
        self.quiet_end_hour = cfg.telegram_quiet_end_hour

    def _post(self, method: str, payload: dict) -> dict:
        """Perform one HTTP request using the appropriate session."""

        if method == "editMessageCaption":
            self.check_photo_edit_cooldown()
        session = (
            self.updates_session
            if method == "getUpdates"
            else self.api_session
        )
        try:
            response = session.post(
                f"{self.base}/{method}",
                json=payload,
                timeout=25 if method == "getUpdates" else 20,
            )
        except requests.RequestException as exc:
            error = exc.__class__.__name__
            raise RuntimeError(f"Telegram transport error: {error}") from None
        try:
            data = response.json()
        except ValueError:
            raise RuntimeError("Telegram returned invalid JSON") from None
        if not isinstance(data, dict):
            raise RuntimeError("Telegram returned invalid JSON object")
        return data

    @staticmethod
    def rate_limit_delay(data: dict, *, maximum: float | None = 30.0) -> float:
        """Bound a malformed Telegram 429 retry value without exceptions."""

        params = data.get("parameters")
        retry = params.get("retry_after", 1) if isinstance(params, dict) else 1
        if isinstance(retry, bool):
            return 1.0
        try:
            seconds = float(retry)
        except (TypeError, ValueError, OverflowError):
            return 1.0
        if not math.isfinite(seconds) or seconds < 0:
            return 1.0
        return seconds if maximum is None else min(seconds, maximum)

    def _call_with_retry(self, method: str, payload: dict) -> dict:
        """Retry only a Telegram 429 response, once, with a safe delay."""

        data = self._post(method, payload)
        if data.get("error_code") == 429:
            delay = self.rate_limit_delay(data)
            logger.warning("Telegram rate limited; retry in {:.1f}s", delay)
            time.sleep(delay)
            data = self._post(method, payload)
        if telegram_refused(data):
            raise TelegramSendRefused(safe_telegram_api_error(data))
        if not data.get("ok"):
            raise RuntimeError(safe_telegram_api_error(data))
        return data["result"]

    def call(self, method: str, payload: dict) -> dict:
        """Call Telegram without blocking status edits on long polling."""

        if method == "getUpdates":
            return self._call_with_retry(method, payload)
        with self.api_lock:
            return self._call_with_retry(method, payload)

    def quiet_now(self) -> bool:
        """Return whether the current runtime policy forces silence."""

        if not self.quiet_enabled:
            return False
        hour = datetime.now(ZoneInfo(self.cfg.timezone)).hour
        start, end = self.quiet_start_hour, self.quiet_end_hour
        if start == end:
            return True
        if start < end:
            return start <= hour < end
        return hour >= start or hour < end

    def send(
        self,
        text: str,
        notify: bool | None = None,
        reply_markup: dict | None = None,
        chat_id: str | None = None,
    ) -> int:
        """Send a message using the current notification policy."""

        should_notify = not self.silent_default if notify is None else notify
        payload = {
            "chat_id": chat_id or self.cfg.telegram_chat_id,
            "text": text,
            "disable_notification": not should_notify or self.quiet_now(),
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        result = self.call("sendMessage", payload)
        return int(result["message_id"])

    def send_test(self, text: str, notify: bool) -> int:
        """Send an explicit admin test without applying quiet hours."""

        result = self.call(
            "sendMessage",
            {
                "chat_id": self.cfg.telegram_chat_id,
                "text": text,
                "disable_notification": not notify,
            },
        )
        return int(result["message_id"])

    def edit(
        self,
        message_id: int,
        text: str,
        reply_markup: dict | None = None,
        chat_id: str | None = None,
    ) -> None:
        """Edit a Telegram message."""

        payload = {
            "chat_id": chat_id or self.cfg.telegram_chat_id,
            "message_id": message_id,
            "text": text,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            self.call("editMessageText", payload)
        except RuntimeError as exc:
            if not message_not_modified(exc):
                raise

    def verify_existing_text(
        self, message_id: int, text: str, chat_id: str
    ) -> bool:
        """Confirm exactly one existing text post via Telegram's Message."""

        if (
            type(message_id) is not int
            or message_id <= 0
            or not isinstance(text, str)
            or not text.strip()
            or len(text) > 4096
            or not isinstance(chat_id, str)
            or not chat_id.strip()
        ):
            raise ValueError("invalid legacy status confirmation")
        result = self.call(
            "editMessageText",
            {"chat_id": chat_id, "message_id": message_id, "text": text},
        )
        if (
            not isinstance(result, dict)
            or type(result.get("message_id")) is not int
            or result["message_id"] != message_id
        ):
            raise RuntimeError("Telegram did not confirm exact text message")
        chat = result.get("chat")
        if not isinstance(chat, dict) or str(chat.get("id")) != chat_id:
            raise RuntimeError("Telegram did not confirm exact chat")
        if result.get("text") != text or result.get("photo") is not None:
            raise RuntimeError("Telegram did not confirm text media")
        return True

    def clear_reply_markup(
        self, message_id: int, chat_id: str | None = None
    ) -> None:
        """Remove inline controls from one Telegram message."""

        try:
            self.call(
                "editMessageReplyMarkup",
                {
                    "chat_id": chat_id or self.cfg.telegram_chat_id,
                    "message_id": message_id,
                    "reply_markup": {"inline_keyboard": []},
                },
            )
        except RuntimeError as exc:
            if not message_not_modified(exc):
                raise

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        """Acknowledge an inline-keyboard callback."""

        payload = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text
        self.call("answerCallbackQuery", payload)

    def send_file(
        self,
        method: str,
        field: str,
        path: Path,
        caption: str = "",
        chat_id: str | None = None,
        notify: bool = False,
    ) -> int:
        """Upload one file, silent unless explicitly allowed to notify."""

        data = {
            "chat_id": chat_id or self.cfg.telegram_chat_id,
            "disable_notification": str(
                not notify or self.quiet_now()
            ).lower(),
        }
        if caption:
            data["caption"] = caption
        try:
            with self.api_lock, path.open("rb") as handle:
                response = self.api_session.post(
                    f"{self.base}/{method}",
                    data=data,
                    files={field: (path.name, handle)},
                    timeout=30,
                )
            payload = response.json()
        except (OSError, requests.RequestException, ValueError) as exc:
            raise RuntimeError(
                f"Telegram file upload failed: {type(exc).__name__}"
            ) from None
        return telegram_upload_message_id(
            payload, response.status_code, method
        )

    def send_photo(self, path: Path, caption: str = "") -> int:
        """Send one generated PNG chart."""

        return self.send_file("sendPhoto", "photo", path, caption)

    def send_document(self, path: Path, caption: str = "") -> int:
        """Send one generated export document."""

        return self.send_file("sendDocument", "document", path, caption)

    @staticmethod
    def validate_status_photo(path: Path, caption: str) -> None:
        """Fail closed before sending an invalid public status image."""

        if (
            not isinstance(caption, str)
            or len(caption) > 1024
            or path.is_symlink()
            or not path.is_file()
        ):
            raise ValueError("invalid caption or media path")
        if path.stat().st_size > 10_000_000:
            raise ValueError("Telegram photo exceeds limit")
        with path.open("rb") as handle:
            if handle.read(8) != bytes.fromhex("89504e470d0a1a0a"):
                raise ValueError("media is not a PNG")

    def send_status_photo(
        self, path: Path, caption: str, chat_id: str, notify: bool = False
    ) -> int:
        """Publish one photo to an explicit channel; no implicit fallback."""

        if not isinstance(chat_id, str) or not chat_id.strip():
            raise ValueError("explicit channel required")
        self.validate_status_photo(path, caption)
        return self.send_file(
            "sendPhoto", "photo", path, caption, chat_id, notify=notify
        )

    @staticmethod
    def validate_edited_photo_receipt(
        result: object, message_id: int, chat_id: str, caption: str
    ) -> None:
        """Only a matching Telegram photo reply proves media conversion."""

        if (
            not isinstance(result, dict)
            or type(result.get("message_id")) is not int
            or result["message_id"] != message_id
        ):
            raise RuntimeError("Telegram returned unexpected edited message")
        chat = result.get("chat")
        if not isinstance(chat, dict) or str(chat.get("id")) != chat_id:
            raise RuntimeError("Telegram returned unexpected edited chat")
        photos = result.get("photo")
        if not isinstance(photos, list) or not photos:
            raise RuntimeError("Telegram did not confirm photo media")
        if not any(
            isinstance(photo, dict) and photo.get("file_id")
            for photo in photos
        ):
            raise RuntimeError("Telegram returned invalid photo media")
        if result.get("caption", "") != caption:
            raise RuntimeError("Telegram did not confirm requested caption")

    def edit_photo(
        self, message_id: int, path: Path, caption: str, chat_id: str
    ) -> bool:
        """Edit a known bot message into PNG media without creating a post."""

        if (
            isinstance(message_id, bool)
            or not isinstance(message_id, int)
            or message_id < 1
            or not isinstance(chat_id, str)
            or not chat_id.strip()
        ):
            raise ValueError("explicit channel and valid message ID required")
        self.validate_status_photo(path, caption)
        payload = self._edit_photo_payload(message_id, path, caption, chat_id)
        if not isinstance(payload, dict):
            raise RuntimeError("Telegram returned invalid JSON object")
        if not payload.get("ok"):
            error = RuntimeError(safe_telegram_api_error(payload))
            if message_not_modified(error):
                return False  # A no-op cannot prove text-to-photo conversion.
            raise error
        self.validate_edited_photo_receipt(
            payload.get("result"), message_id, chat_id, caption
        )
        return True

    def edit_photo_caption(
        self, message_id: int, caption: str, chat_id: str
    ) -> None:
        """Update a known photo caption without sending a new message."""

        if (
            type(message_id) is not int
            or message_id < 1
            or not isinstance(chat_id, str)
            or not chat_id.strip()
            or not isinstance(caption, str)
            or not caption.strip()
            or len(caption) > 1024
        ):
            raise ValueError("explicit photo target and caption required")
        try:
            result = self.call(
                "editMessageCaption",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "caption": caption,
                },
            )
        except RuntimeError as exc:
            if message_not_modified(exc):
                return
            raise
        if not isinstance(result, dict):
            raise RuntimeError("Telegram returned unexpected caption edit")
        chat = result.get("chat")
        if (
            result.get("message_id") != message_id
            or not isinstance(chat, dict)
            or str(chat.get("id")) != chat_id
        ):
            raise RuntimeError("Telegram returned unexpected caption edit")

    def _edit_photo_payload(
        self, message_id: int, path: Path, caption: str, chat_id: str
    ) -> object:
        """Upload multipart media to an explicit, already-owned message."""

        media = json.dumps(
            {"type": "photo", "media": "attach://photo", "caption": caption},
            ensure_ascii=False,
        )
        try:
            with self.api_lock, path.open("rb") as handle:
                self.check_photo_edit_cooldown()
                response = self.api_session.post(
                    f"{self.base}/editMessageMedia",
                    data={
                        "chat_id": chat_id,
                        "message_id": str(message_id),
                        "media": media,
                    },
                    files={"photo": (path.name, handle, "image/png")},
                    timeout=30,
                )
                return self.photo_edit_reply(response)
        except (OSError, requests.RequestException, ValueError) as exc:
            raise RuntimeError(
                f"Telegram media edit failed: {type(exc).__name__}"
            ) from None

    def check_photo_edit_cooldown(self) -> None:
        """Defer photo and caption requests until the photo retry is due."""

        if time.monotonic() < self.photo_edit_retry_at:
            raise TelegramPhotoRateLimited("Telegram photo edit rate limited")

    def photo_edit_reply(self, response: requests.Response) -> object:
        """Record the retry deadline from a media reply under the API lock."""

        try:
            data = response.json()
        except ValueError:
            if response.status_code != 429:
                raise
            data = None
        details = data if isinstance(data, dict) else {}
        if response.status_code == 429 or details.get("error_code") == 429:
            delay = self.rate_limit_delay(details, maximum=None)
            self.photo_edit_retry_at = time.monotonic() + delay
            raise TelegramPhotoRateLimited("Telegram photo edit rate limited")
        return data

    def delete(self, message_id: int, chat_id: str | None = None) -> None:
        """Delete one Telegram message."""

        self.call(
            "deleteMessage",
            {
                "chat_id": chat_id or self.cfg.telegram_chat_id,
                "message_id": message_id,
            },
        )

    def pin(self, message_id: int, chat_id: str | None = None) -> None:
        """Pin the stable channel status without generating a notification."""

        self.call(
            "pinChatMessage",
            {
                "chat_id": chat_id or self.status_chat_id,
                "message_id": message_id,
                "disable_notification": True,
            },
        )

    def unpin(self, message_id: int, chat_id: str | None = None) -> None:
        """Unpin one status message before it is removed."""

        self.call(
            "unpinChatMessage",
            {
                "chat_id": chat_id or self.status_chat_id,
                "message_id": message_id,
            },
        )

    def get_me(self) -> dict:
        """Validate bot token without sending a message."""

        return self.call("getMe", {})

    def get_chat(self, chat_id: str | None = None) -> dict:
        """Validate one configured Telegram destination."""

        return self.call(
            "getChat", {"chat_id": chat_id or self.cfg.telegram_chat_id}
        )

    def set_commands(self, language: str = "ru") -> None:
        """Register localized supported bot commands."""

        commands = [
            {"command": name, "description": description}
            for name, description in command_descriptions(language).items()
        ]
        self.call("setMyCommands", {"commands": commands})

    def updates(self, offset: int | None) -> list[dict]:
        """Long-poll bot updates."""

        payload: dict[str, object] = {
            "timeout": 20,
            "allowed_updates": ["message", "channel_post", "callback_query"],
        }
        if offset is not None:
            payload["offset"] = offset
        return self.call("getUpdates", payload)


def message_not_modified(exc: Exception) -> bool:
    """Return true when Telegram says the requested edit is identical."""

    return "message is not modified" in str(exc).lower()
