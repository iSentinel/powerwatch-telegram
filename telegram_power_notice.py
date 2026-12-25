"""Read the newest notices of another bot from a configured public channel."""

from __future__ import annotations

import re
import time
from datetime import datetime
from html.parser import HTMLParser

import requests

CHANNEL_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{4,31}")
POWER_NOTICE = re.compile(
    r"(?:🟢\ufe0f?\s+[0-9]{2}:[0-9]{2}\s+Світло (з['’ʼ]явилося)"
    r"|🔴\ufe0f?\s+[0-9]{2}:[0-9]{2}\s+Світло зникло)(?=\s|$)"
)
# The headline of a post about an emergency outage: its beginning, a change
# or its end. The words must come first, so that a status post or a
# schedule that only mentions emergency shutdowns is not taken for one.
EMERGENCY_NOTICE = re.compile(
    r"[^а-яґєії]*(?:ДТЕК\b.{0,40}?\b)?"
    r"(?:аварійн|екстрен)\w*\b.{0,30}?\bвідключен",
    re.IGNORECASE,
)
MAX_CHANNEL_BYTES = 512 * 1024
# Clock tolerance for matching the public notice to this recovery.
# The other bot can post "power is back" before this bot confirms the
# recovery: the Shelly needs time to boot and the bot waits for several
# good readings. A notice published more than this many seconds before
# our confirmed recovery belongs to an earlier recovery and is ignored.
NOTICE_EARLY_SECONDS = 300
# Allow a notice time slightly in the future, in case the Telegram
# clock and this computer's clock differ a little.
CLOCK_SKEW_SECONDS = 60


class ChannelPowerNotices(HTMLParser):
    """Collect the text and timestamp of each exact channel post."""

    def __init__(self, username: str) -> None:
        """Prepare to read posts from the configured username only."""

        super().__init__(convert_charrefs=True)
        self.prefix = f"{username}/"
        self.post = 0
        self.div_depth = 0
        self.text_depth = 0
        self.text: list[str] = []
        self.published = ""
        self.latest: tuple[int, bool, float | None] | None = None
        self.emergency_post = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        """Track post boundaries, visible message text and publication time."""

        fields = dict(attrs)
        classes = fields.get("class", "").split()
        if tag == "div" and "tgme_widget_message" in classes:
            reference = fields.get("data-post", "")
            number = reference.removeprefix(self.prefix)
            if (
                reference.startswith(self.prefix)
                and number.isascii()
                and number.isdecimal()
            ):
                self.post = int(number)
                self.div_depth = 0
                self.text_depth = 0
                self.text.clear()
                self.published = ""
        if not self.post:
            return
        if tag == "div":
            self.div_depth += 1
            if "tgme_widget_message_text" in classes:
                self.text_depth = self.div_depth
        elif tag == "time":
            self.published = fields.get("datetime", "")
        elif tag == "br" and self.text_depth:
            self.text.append(" ")

    def handle_data(self, data: str) -> None:
        """Accept headline text only from the message body."""

        if self.text_depth:
            self.text.append(data)

    def handle_endtag(self, tag: str) -> None:
        """Finish a post when its outer wrapper closes."""

        if tag != "div" or not self.post:
            return
        if self.div_depth == self.text_depth:
            self.text_depth = 0
        self.div_depth -= 1
        if not self.div_depth:
            self.record_notice()
            self.post = 0

    def record_notice(self) -> None:
        """Remember the newest power notice and emergency notice."""

        text = " ".join("".join(self.text).split())
        if EMERGENCY_NOTICE.match(text):
            self.emergency_post = max(self.emergency_post, self.post)
        match = POWER_NOTICE.match(text)
        if not match or (self.latest and self.post <= self.latest[0]):
            return
        try:
            published = datetime.fromisoformat(self.published)
        except ValueError:
            published = None
        timestamp = (
            published.timestamp()
            if published is not None and published.tzinfo is not None
            else None
        )
        self.latest = self.post, bool(match[1]), timestamp


def read_power_recovery(
    username: str, outage_started: float, recovered_at: float
) -> int | None:
    """Return the public recovery post ID for this recovery only.

    The newest power notice in the channel must say that power is back,
    and it must be published within NOTICE_EARLY_SECONDS before
    ``recovered_at`` (the time this bot confirmed the recovery) or later.
    An older "power is back" post from an earlier recovery in the same
    outage is therefore never accepted. Returns None when no such post
    is visible, for example when it was deleted from the public page.
    """

    if not CHANNEL_NAME.fullmatch(username):
        return None
    notices = read_channel_notices(username)
    if notices is None or notices.latest is None:
        return None
    number, recovered, published = notices.latest
    earliest = max(outage_started, recovered_at - NOTICE_EARLY_SECONDS)
    if (
        recovered
        and published is not None
        and earliest <= published <= time.time() + CLOCK_SKEW_SECONDS
    ):
        return number
    return None


def read_emergency_notice(username: str) -> int | None:
    """Return the number of the newest post about an emergency outage."""

    if not CHANNEL_NAME.fullmatch(username):
        return None
    notices = read_channel_notices(username)
    return notices.emergency_post or None if notices else None


def read_channel_notices(username: str) -> ChannelPowerNotices | None:
    """Download the public channel page and find the notices in it."""

    scanner = ChannelPowerNotices(username)
    url = f"https://t.me/s/{username}"
    deadline = time.monotonic() + 5
    document = bytearray()
    with requests.get(
        url, timeout=(2, 3), allow_redirects=False, stream=True
    ) as reply:
        if reply.status_code != 200:
            return None
        for chunk in reply.iter_content(16384):
            document.extend(chunk)
            if (
                len(document) > MAX_CHANNEL_BYTES
                or time.monotonic() > deadline
            ):
                return None
    scanner.feed(document.decode("utf-8", errors="replace"))
    return scanner
