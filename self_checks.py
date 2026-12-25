"""Check the meter, the database and Telegram from the command line.

These are the commands `probe`, `doctor`, `db-check`, `telegram-check`,
`telegram-channel-rights` and `telegram-discover` of `app.py`. They print
the result and end. None of them sends a message to a chat.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

from app_config import METER_RPC, VERSION, Config
from shelly_client import Pro3EMClient, RpcMeterClient, ShellyClient
from storage import Storage, database_integrity
from telegram_client import Telegram


def db_check(path: Path) -> int:
    """Check an existing database without creating or migrating it."""

    try:
        result = database_integrity(path)
    except sqlite3.Error as exc:
        print(
            f"ERROR: database check failed: {type(exc).__name__}",
            file=sys.stderr,
        )
        return 2
    print(result)
    return 0 if result == "ok" else 2


def read_hardware_snapshot(cfg: Config) -> dict[str, object]:
    """Read one snapshot from the configured meter type."""

    if cfg.shelly_meter_type == "pro3em":
        readings = Pro3EMClient(cfg).read_phases()
        if len(readings) != 3:
            raise RuntimeError("Pro3EM triphase response is incomplete")
        return {
            "meter_type": "pro3em",
            "phases": {
                phase: {"voltage": row[0], "frequency": row[1]}
                for phase, row in readings.items()
            },
            "rpc_ms": round(max(row[2] for row in readings.values()), 1),
        }
    if cfg.shelly_meter_type == "pro_em50":
        client = ShellyClient(cfg)
    else:
        client = RpcMeterClient(cfg, METER_RPC[cfg.shelly_meter_type])
    voltage, frequency, rpc_ms = client.read()
    return {
        "meter_type": cfg.shelly_meter_type,
        "voltage": voltage,
        "frequency": frequency,
        "rpc_ms": round(rpc_ms, 1),
    }


def probe(cfg: Config) -> int:
    """Read one hardware snapshot without Telegram."""

    payload = {"version": VERSION, "host": cfg.shelly_host}
    payload.update(read_hardware_snapshot(cfg))
    print(json.dumps(payload, indent=2))
    return 0


def shelly_doctor(cfg: Config) -> dict[str, object]:
    """Check Shelly without aborting the rest of doctor diagnostics."""

    try:
        payload = read_hardware_snapshot(cfg)
    except Exception as exc:
        return {"status": "error", "error_type": exc.__class__.__name__}
    payload["status"] = "ok"
    return payload


def storage_doctor(cfg: Config) -> dict[str, object]:
    """Check SQLite without hiding a Shelly or Telegram result."""

    try:
        storage = Storage(cfg.database_path, cfg.timezone)
        storage.initialize()
        return {
            "status": "ok",
            "quick_check": storage.integrity(),
            "schema_version": storage.get_meta("schema_version"),
        }
    except Exception as exc:
        return {"status": "error", "error_type": exc.__class__.__name__}


def safe_telegram_doctor(telegram: Telegram) -> dict[str, object]:
    """Check Telegram without exposing transport details or the token."""

    try:
        return telegram_doctor(telegram)
    except Exception as exc:
        return {"status": "error", "error_type": exc.__class__.__name__}


def doctor(cfg: Config) -> int:
    """Run all diagnostics and emit one structured JSON result."""

    result: dict[str, object] = {
        "version": VERSION,
        "shelly": shelly_doctor(cfg),
        "sqlite": storage_doctor(cfg),
        "telegram": safe_telegram_doctor(Telegram(cfg)),
    }
    statuses = [
        str(result[name].get("status"))
        for name in ("shelly", "sqlite", "telegram")
        if isinstance(result[name], dict)
    ]
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if all(status in {"ok", "disabled"} for status in statuses) else 2


def telegram_doctor(telegram: Telegram) -> dict[str, object]:
    """Validate Telegram without posting a message."""

    if not telegram.enabled:
        return {"status": "disabled"}
    bot = telegram.get_me()
    control_chat = telegram.get_chat()
    status_chat = telegram.get_chat(telegram.status_chat_id)
    return {
        "status": "ok",
        "bot": bot.get("username"),
        "control_chat_id": str(control_chat.get("id")),
        "status_chat_id": str(status_chat.get("id")),
        "status_chat_type": status_chat.get("type"),
    }


def telegram_destinations_check(cfg: Config) -> int:
    """Read-only Telegram API check without showing IDs or sending posts."""

    data = safe_telegram_doctor(Telegram(cfg))
    status = data.get("status")
    if status == "disabled":
        print("TELEGRAM_DESTINATIONS=DISABLED")
        return 0
    if status != "ok":
        error = data.get("error_type", "invalid_response")
        print(f"TELEGRAM_DESTINATIONS=FAIL reason={error}")
        return 2
    control = data.get("control_chat_id")
    target = data.get("status_chat_id")
    kind = data.get("status_chat_type")
    valid_type = kind in {"private", "group", "supergroup", "channel"}
    if not data.get("bot") or control in (None, "", "None"):
        print("TELEGRAM_DESTINATIONS=FAIL reason=incomplete_api_reply")
        return 2
    if target in (None, "", "None") or not valid_type:
        print("TELEGRAM_DESTINATIONS=FAIL reason=incomplete_api_reply")
        return 2
    separate = "yes" if control != target else "no"
    print(
        "TELEGRAM_DESTINATIONS=PASS "
        f"bot=ok control=ok status=ok type={kind} separate={separate}"
    )
    print("Subscriber-visible message delivery is not verified.")
    return 0


def channel_membership_permissions(member: object) -> str:
    """Classify the bot's channel post/edit rights without user data."""

    if not isinstance(member, dict):
        return "invalid_membership"
    if member.get("status") == "creator":
        return "pass"
    if member.get("status") != "administrator":
        return "not_administrator"
    if member.get("can_post_messages") is not True:
        return "posting_not_allowed"
    if member.get("can_edit_messages") is not True:
        return "editing_not_allowed"
    return "pass"


def telegram_channel_rights_check(cfg: Config) -> int:
    """Check own channel permissions without sending any messages."""

    bot = Telegram(cfg)
    if not bot.enabled:
        print("TELEGRAM_CHANNEL_RIGHTS=DISABLED")
        return 0
    try:
        identity = bot.get_me()
        destination = bot.get_chat(bot.status_chat_id)
        user_id = identity.get("id") if isinstance(identity, dict) else None
        if type(user_id) is not int or user_id <= 0:
            raise ValueError("invalid bot identity")
        if not isinstance(destination, dict):
            raise ValueError("invalid status destination")
        if destination.get("type") != "channel":
            print("TELEGRAM_CHANNEL_RIGHTS=SKIP reason=not_channel")
            return 2
        member = bot.call(
            "getChatMember",
            {"chat_id": bot.status_chat_id, "user_id": user_id},
        )
        state = channel_membership_permissions(member)
    except Exception as exc:
        print(f"TELEGRAM_CHANNEL_RIGHTS=FAIL reason={type(exc).__name__}")
        return 2
    if state != "pass":
        print(f"TELEGRAM_CHANNEL_RIGHTS=FAIL reason={state}")
        return 2
    print("TELEGRAM_CHANNEL_RIGHTS=PASS post=yes edit=yes")
    print("Subscriber-visible message delivery is not verified.")
    return 0


def telegram_chat_rows(updates: list[dict]) -> list[dict[str, object]]:
    """Return unique chat summaries from Telegram updates."""

    chats: dict[str, dict[str, object]] = {}
    for update in updates:
        msg = update.get("message") or update.get("channel_post")
        if not msg:
            continue
        chat = msg.get("chat", {})
        chat_id = str(chat.get("id", ""))
        if not chat_id:
            continue
        chats[chat_id] = {
            "chat_id": chat_id,
            "type": chat.get("type"),
            "name": (
                chat.get("title")
                or chat.get("username")
                or chat.get("first_name")
            ),
            "text": msg.get("text"),
        }
    return list(chats.values())


def telegram_discover(cfg: Config) -> int:
    """List pending Telegram chats without exposing the bot token."""

    if not cfg.telegram_token:
        print(json.dumps({"status": "token_missing"}, ensure_ascii=False))
        return 2
    telegram = Telegram(cfg)
    try:
        bot = telegram.get_me()
        updates = telegram.call(
            "getUpdates",
            {
                "timeout": 0,
                "limit": 20,
                "allowed_updates": [
                    "message",
                    "channel_post",
                    "callback_query",
                ],
            },
        )
    except Exception as exc:
        payload = {"status": "error", "error_type": exc.__class__.__name__}
        print(json.dumps(payload, ensure_ascii=False))
        return 2
    chats = telegram_chat_rows(updates)
    payload = {
        "status": "ok" if chats else "waiting_for_update",
        "bot": bot.get("username"),
        "chats": chats,
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0 if chats else 2
