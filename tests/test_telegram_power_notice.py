"""Check the Telegram power notice parser without network access."""

from datetime import UTC, datetime
from unittest import TestCase
from unittest.mock import Mock, patch

from telegram_power_notice import (
    NOTICE_EARLY_SECONDS,
    read_emergency_notice,
    read_power_recovery,
)


def post(
    number: int, text: str, stamp: str, username: str = "public_power"
) -> str:
    """Return the parts of the public widget that represent one post."""

    return (
        f'<div class="tgme_widget_message" data-post="{username}/{number}">'
        f'<div class="tgme_widget_message_text">{text}<br>Наступне:</div>'
        f'<time datetime="{stamp}">16:35</time></div>'
    )


class PublicPowerNoticeTests(TestCase):
    """Only a current, correctly ordered power restoration permits a send."""

    def test_emergency_notice_is_known_by_its_headline(self) -> None:
        """The newest one counts; other posts only mention the words."""

        stamp = "1970-01-01T01:00:00+00:00"
        self.assertIsNone(self.read_emergency(post(1, "🟢 03:00", stamp)))
        for text in (
            "✅ <b>Аварійне</b> відключення скасовано<br>Група: 1.1",
            "✅ Екстрене відключення скасовано",
            "ℹ️ ДТЕК: аварійне відключення скасовано",
            "⚠️ ДТЕК повідомляє про аварійне або екстрене відключення",
            "⚠️ ДТЕК · оголошення про екстрені або аварійні відключення",
        ):
            with self.subTest(text=text):
                contents = post(7, text, stamp) + post(8, "Картка", stamp)
                self.assertEqual(self.read_emergency(contents), 7)
        for text in (
            "🪫 Планове відключення<br>Зараз аварійні відключення",
            "⚡ Напруга мережі<br>⚠️ YASNO · Аварійні відключення",
            "🔴 03:00 Світло зникло",
        ):
            with self.subTest(text=text):
                self.assertIsNone(self.read_emergency(post(7, text, stamp)))

    def read_emergency(self, fragment: str) -> int | None:
        """Find the emergency notice in a mocked Telegram response."""

        reply = Mock(status_code=200)
        reply.iter_content.return_value = [fragment.encode()]
        with patch("telegram_power_notice.requests.get") as get:
            get.return_value.__enter__.return_value = reply
            return read_emergency_notice("public_power")

    def read_notice(
        self, fragment: str, after: float = 1800, recovered: float = 3600
    ) -> int | None:
        """Read from a mocked Telegram response at a fixed clock time.

        The clock is 5400 (01:30 UTC), the outage started at ``after``
        and this bot confirmed the recovery at ``recovered``.
        """

        reply = Mock(status_code=200)
        reply.iter_content.return_value = [fragment.encode()]
        with (
            patch("telegram_power_notice.requests.get") as get,
            patch("telegram_power_notice.time.time", return_value=5400),
        ):
            get.return_value.__enter__.return_value = reply
            return read_power_recovery("public_power", after, recovered)

    def test_recovery_ignores_unrelated_channel_and_card(self) -> None:
        """The exact channel recovery remains the latest relevant notice."""

        stamp = "1970-01-01T01:00:00+00:00"
        restored = "🟢 <b>03:00</b> Світло з&#39;явилося"
        contents = post(1836, restored, stamp)
        contents += post(1837, "Картка напруги", stamp)
        contents += post(1838, restored, stamp, "other_channel")
        self.assertEqual(self.read_notice(contents), 1836)

    def test_new_loss_or_invalid_date_blocks_prior_notice(self) -> None:
        """Do not accept a recovery after a newer interruption or bad date."""

        stamp = "1970-01-01T01:00:00+00:00"
        contents = post(1836, "🟢 03:00 Світло з’явилося", stamp)
        for text, date in (
            ("🔴 03:01 Світло зникло", stamp),
            ("🟢 03:01 Світло з’явилося", "invalid"),
        ):
            with self.subTest(text=text):
                self.assertIsNone(
                    self.read_notice(contents + post(1837, text, date))
                )
        self.assertIsNone(self.read_notice(contents, after=3700))

    def test_earlier_recovery_notice_is_not_this_recovery(self) -> None:
        """An old notice from a short earlier recovery must be ignored."""

        # Outage starts at 1800; power flickers back at 2400 and the
        # other bot posts a notice; this bot confirms recovery at 5000.
        earlier = post(
            1836, "🟢 00:40 Світло з’явилося", "1970-01-01T00:40:00+00:00"
        )
        self.assertIsNone(self.read_notice(earlier, recovered=5000))
        # The current notice arrives later, after a delay.
        current = post(
            1840, "🟢 01:25 Світло з’явилося", "1970-01-01T01:25:00+00:00"
        )
        self.assertEqual(
            self.read_notice(earlier + current, recovered=5000), 1840
        )

    def test_clock_tolerance_around_this_recovery(self) -> None:
        """Accept a slightly early notice; reject one far in the future."""

        tolerance = NOTICE_EARLY_SECONDS
        early = 3600 - tolerance
        stamp = datetime.fromtimestamp(early, UTC).isoformat()
        contents = post(1836, "🟢 00:55 Світло з’явилося", stamp)
        self.assertEqual(self.read_notice(contents), 1836)
        too_early = datetime.fromtimestamp(early - 1, UTC).isoformat()
        contents = post(1836, "🟢 00:54 Світло з’явилося", too_early)
        self.assertIsNone(self.read_notice(contents))
        future = datetime.fromtimestamp(5400 + 61, UTC).isoformat()
        contents = post(1836, "🟢 01:31 Світло з’явилося", future)
        self.assertIsNone(self.read_notice(contents))
