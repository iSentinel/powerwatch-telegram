"""Warn the Telegram channel shortly before a planned outage.

`OutageNotice` is a part of the `Monitor` class of `app.py`, kept in its
own file. It reads the same saved outage schedule as the picture card and
sends one message up to 30 minutes before the power should go off. The
schedule is a forecast, so the message says when it is planned, not that
it will surely happen.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from app_config import Config
from schedule_preview import (
    cached_tomorrow_bars,
    cached_yasno_preview_args,
)
from telegram_client import TelegramSendRefused
from telegram_i18n import tr
from yasno_schedule import KYIV, MAX_CAPTURE_AGE_S

# The schedule is read again after this many seconds. A message that
# Telegram refused is also tried again after this time.
OUTAGE_CHECK_SECONDS = 60.0
# Start of the name under which the last announced outage is saved.
OUTAGE_NOTICE_KEY = "telegram_outage_notice_start"


@dataclass(frozen=True)
class PlannedOutage:
    """One outage of the schedule, in Kyiv time."""

    start: datetime
    end: datetime


def next_outage(marks: str, now: datetime) -> PlannedOutage | None:
    """Return the outage that starts at the next half hour, if any.

    `marks` has one letter for each half hour, starting at midnight of
    the current day in Kyiv: "X" is a planned outage, "O" is power and
    "?" is a possible outage. Only planned outages count. They start on a
    half hour, so an outage is found up to 30 minutes before its start.
    """

    local = now.astimezone(KYIV)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    half_hour = timedelta(minutes=30)
    start = (local - midnight) // half_hour + 1
    if marks[start : start + 1] != "X" or marks[start - 1] == "X":
        return None
    end = start
    while marks[end : end + 1] == "X":
        end += 1
    return PlannedOutage(
        midnight + start * half_hour, midnight + end * half_hour
    )


def planned_marks(cfg: Config, now: datetime) -> tuple[str, bool]:
    """Return the marks of today and, when published, of tomorrow.

    The marks are empty without a fresh schedule: an old one is only shown
    on the card, no warnings are sent by it. The second value tells
    whether the supplier reports emergency shutdowns, during which the
    schedule may not apply.
    """

    forecast = cached_yasno_preview_args(cfg, now.timestamp()) or {}
    emergency = "forecast_notice" in forecast
    if "bars" not in forecast:
        return "", emergency
    if now.timestamp() - forecast["forecast_updated"] > MAX_CAPTURE_AGE_S:
        return "", emergency
    source = forecast["forecast_source"]
    marks = forecast["bars"] + cached_tomorrow_bars(cfg, source, now)
    return marks, emergency


class OutageNotice:
    """The planned outage part of `Monitor`: one message before each."""

    def outage_notice_wanted(self) -> bool:
        """Return whether the channel shows the schedule and wants notices."""

        return self.outage_notice_enabled and self.schedule_in_channel()

    def outage_notice_key(self) -> str:
        """Return the name of the saved start of the last announced outage.

        Every pair of channel and schedule group has its own saved start.
        After a change of the settings the new channel or group still gets
        its message, and the old one does not get it twice.
        """

        chat = self.telegram.status_chat_id
        return f"{OUTAGE_NOTICE_KEY}:{chat}:{self.cfg.yasno_group}"

    def maybe_outage_notice(self) -> None:
        """Announce the next planned outage once, while the power is on."""

        clock = time.monotonic()
        if clock < self.next_outage_check or not self.outage_notice_wanted():
            return
        self.next_outage_check = clock + OUTAGE_CHECK_SECONDS
        if self.state.snapshot()["connectivity"] != "online":
            return
        now = datetime.fromtimestamp(time.time(), KYIV)
        marks, emergency = planned_marks(self.cfg, now)
        outage = next_outage(marks, now)
        if outage is None:
            return
        start = str(int(outage.start.timestamp()))
        if self.storage.get_meta(self.outage_notice_key()) != start:
            text = self.outage_notice_text(outage, emergency)
            self.send_outage_notice(text, start)

    def outage_notice_text(
        self, outage: PlannedOutage, emergency: bool
    ) -> str:
        """Describe the outage and how far the schedule can be trusted."""

        lines = [
            tr(
                self.language,
                "outage_notice",
                start=f"{outage.start:%H:%M}",
                end=f"{outage.end:%H:%M}",
            )
        ]
        if emergency:
            lines.append(tr(self.language, "outage_notice_emergency"))
        lines.append(
            tr(
                self.language,
                "outage_notice_forecast",
                group=self.cfg.yasno_group,
            )
        )
        return "\n".join(lines)

    def send_outage_notice(self, text: str, start: str) -> None:
        """Send the message and remember it, so that it is not repeated.

        The outage is saved as announced before the request. If Telegram
        does not answer, the message may still be in the channel, so it is
        not sent again. A clear refusal is tried again later.
        """

        key = self.outage_notice_key()
        self.storage.set_meta(key, start)
        try:
            self.telegram.send(text, chat_id=self.telegram.status_chat_id)
        except TelegramSendRefused:
            self.storage.delete_meta(key)
            raise
