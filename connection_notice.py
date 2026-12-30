"""Tell the Telegram channel that the meter stopped or started answering.

`ConnectionNotice` is a part of the `Monitor` class of `app.py`, kept in its
own file. A notice is saved in the database before it is sent. If Telegram
does not answer, the bot tries again every minute, also after a restart, and
then writes when the event happened. A notice is about the connection to the
meter: the reason may be a power cut, but also the router or the meter.
"""

from __future__ import annotations

import json
import time

from loguru import logger

from message_text import format_time
from telegram_client import TelegramSendRefused
from telegram_i18n import duration_text, tr

# Start of the name under which the unsent notice of a phase is saved.
NOTICE_KEY = "connection_notice"
PHASES = ("L1", "L2", "L3")
# Seconds between two attempts to send the waiting notices.
RETRY_SECONDS = 60.0
# Telegram said "no", for example the bot lost its rights: ask less often.
REFUSED_RETRY_SECONDS = 10 * 60.0
# A send without a clear answer may still have reached the channel, so it is
# repeated only a few times. Attempts that surely sent nothing do not count.
MAX_SENDS = 3
# An older notice is useless and is thrown away.
MAX_AGE_SECONDS = 24 * 3600
# A notice sent later than this says when the event happened.
LATE_SECONDS = 5 * 60


class ConnectionNotice:
    """The connection notices of `Monitor`, at most one waiting per phase."""

    def notice_key(self, phase: str) -> str:
        """Return the name under which the notice of a phase is saved."""

        return f"{NOTICE_KEY}:{phase}"

    def connection_notices_wanted(self) -> bool:
        """Return whether the notices are on and Telegram is set up."""

        return self.availability_alerts_enabled and self.telegram.enabled

    def report_connection_lost(self, phase: str, happened_at: float) -> None:
        """Announce that the meter stopped answering for this phase."""

        self.save_connection_notice(phase, happened_at, None)

    def report_connection_back(
        self, phase: str, happened_at: float, duration: float
    ) -> None:
        """Announce that the phase answers again after `duration` seconds.

        A lost connection that was not announced yet is replaced, so that
        the channel does not get an outdated message. For L1 the new status
        post already announces the return, so a notice is needed only when
        the channel never heard about the loss.
        """

        waiting = self.storage.get_meta(self.notice_key(phase))
        if phase != "L1" or waiting is not None:
            self.save_connection_notice(phase, happened_at, duration)

    def save_connection_notice(
        self, phase: str, happened_at: float, duration: float | None
    ) -> None:
        """Save one notice and try to send it at once.

        `duration` is empty when the connection was lost.
        """

        if not self.connection_notices_wanted():
            return
        notice = {"at": happened_at, "duration": duration, "sends": 0}
        self.storage.set_meta(self.notice_key(phase), json.dumps(notice))
        self.send_connection_notice(phase)

    def maybe_send_connection_notices(self) -> None:
        """Try again to send the notices that are still waiting."""

        clock = time.monotonic()
        if clock < self.next_connection_notice:
            return
        self.next_connection_notice = clock + RETRY_SECONDS
        for phase in PHASES:
            self.send_connection_notice(phase)

    def send_connection_notice(self, phase: str) -> None:
        """Send the waiting notice of a phase, if there is one."""

        key = self.notice_key(phase)
        saved = self.storage.get_meta(key)
        if saved is None:
            return
        notice = json.loads(saved)
        age = time.time() - notice["at"]
        if not self.connection_notices_wanted() or age > MAX_AGE_SECONDS:
            self.storage.delete_meta(key)
            return
        self.next_connection_notice = time.monotonic() + RETRY_SECONDS
        try:
            # An error here means that nothing was sent.
            self.telegram.get_me()
        except RuntimeError as exc:
            logger.warning("Telegram is down, notice {} waits: {}", phase, exc)
            return
        if self.try_connection_notice(phase, notice, age):
            self.storage.delete_meta(key)

    def try_connection_notice(
        self, phase: str, notice: dict, age: float
    ) -> bool:
        """Make one attempt; return whether the notice is finished.

        The attempt is counted before the request. If the bot stops during
        the request, the notice still cannot be repeated without end.
        """

        key = self.notice_key(phase)
        attempt = {**notice, "sends": notice["sends"] + 1}
        self.storage.set_meta(key, json.dumps(attempt))
        try:
            self.telegram.send(
                self.connection_notice_text(phase, notice, age),
                chat_id=self.telegram.status_chat_id,
            )
        except TelegramSendRefused as exc:
            logger.warning("Telegram refused notice {}: {}", phase, exc)
            # Nothing was posted, so this attempt does not count.
            self.storage.set_meta(key, json.dumps(notice))
            self.next_connection_notice = (
                time.monotonic() + REFUSED_RETRY_SECONDS
            )
            return False
        except RuntimeError as exc:
            logger.warning("Notice {} may be not sent: {}", phase, exc)
            return attempt["sends"] >= MAX_SENDS
        return True

    def connection_notice_text(
        self, phase: str, notice: dict, age: float
    ) -> str:
        """Describe the event, with its time when the message is late."""

        lang = self.language
        duration = notice["duration"]
        name = "availability" if phase == "L1" else "phase_sensor"
        if duration is None:
            text = tr(lang, f"{name}_offline", phase=phase)
        else:
            text = tr(
                lang,
                f"{name}_recovered",
                phase=phase,
                duration=duration_text(duration, lang),
            )
        if age > LATE_SECONDS:
            stamp = format_time(notice["at"], self.cfg)
            text += "\n" + tr(lang, "connection_notice_late", stamp=stamp)
        return text
