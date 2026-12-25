"""Check the new status post when emergency shutdowns begin or end."""

from __future__ import annotations

import unittest
from datetime import timedelta
from unittest.mock import Mock, patch

from test_app import APP
from test_outage_notice import BEFORE_OUTAGE, CHANNEL, ScheduleBotTestCase
from test_qa_yasno_emergency_state import emergency_response
from test_yasno_schedule import response

from storage import RECOVERY_ROTATION_PENDING_KEY
from telegram_client import TelegramSendRefused

GRAPHIC = {
    "telegram_status_chat_id": CHANNEL,
    "telegram_graphic_channel_enabled": True,
    "telegram_graphic_owner_approved": True,
}


class EmergencyStatusTests(ScheduleBotTestCase):
    """The meter does not answer, only the saved schedule changes."""

    def setUp(self):
        """Start a bot with the picture card number 10 in the channel."""

        super().setUp()
        self.monitor = self.offline_bot(**GRAPHIC)
        self.monitor.storage.bind_status_post(
            self.monitor.status_message_key(), 10, CHANNEL, "photo", None
        )

    def offline_bot(self, **settings):
        """Start a bot without power; new posts get the numbers 11, 12..."""

        monitor = self.start_bot(**settings)
        monitor.state.connectivity = "offline"
        telegram = monitor.telegram
        telegram.send_status_photo = Mock(side_effect=range(11, 20))
        telegram.send = Mock(side_effect=range(11, 20))
        telegram.delete = Mock()
        telegram.pin = Mock()
        telegram.unpin = Mock()
        return monitor

    def check(self, data: dict | None = None, monitor=None) -> int:
        """Save this answer, run one check and return the post number."""

        monitor = monitor or self.monitor
        if data is not None:
            self.save(data, BEFORE_OUTAGE)
        self.monotonic += 60.0
        now = BEFORE_OUTAGE.timestamp()
        with (
            patch.object(APP.time, "time", return_value=now),
            patch.object(APP.time, "monotonic", return_value=self.monotonic),
        ):
            monitor.maybe_republish_for_emergency()
        return int(monitor.storage.get_meta(monitor.status_message_key()))

    def test_card_is_replaced_at_the_beginning_and_at_the_end(self):
        """Each change gives one new card, the old one is deleted."""

        plan, emergency = (
            response(BEFORE_OUTAGE),
            emergency_response(BEFORE_OUTAGE),
        )
        posts = [
            self.check(data)
            for data in (plan, emergency, emergency, plan, plan)
        ]
        self.assertEqual(posts, [10, 11, 11, 12, 12])
        deleted = [
            call.args[0]
            for call in self.monitor.telegram.delete.call_args_list
        ]
        self.assertEqual(deleted, [10, 11])
        for call in self.monitor.telegram.send_status_photo.call_args_list:
            self.assertIs(call.kwargs["notify"], False)

    def test_state_is_remembered_after_a_restart(self):
        """A change during the restart is noticed, the same state is not."""

        self.check(emergency_response(BEFORE_OUTAGE))
        restarted = self.offline_bot(**GRAPHIC)
        self.assertEqual(self.check(monitor=restarted), 10)
        plan = response(BEFORE_OUTAGE)
        self.assertEqual(self.check(plan, restarted), 11)

    def stop_after_sending(self, monitor, data: dict) -> None:
        """Stop the bot when the new post is saved, but its state is not."""

        with (
            patch.object(
                monitor, "finish_voltage_status_update", side_effect=SystemExit
            ),
            self.assertRaises(SystemExit),
        ):
            self.check(data, monitor)

    def test_stop_right_after_sending_gives_no_second_card(self):
        """The state is saved together with the number of the card."""

        plan = response(BEFORE_OUTAGE)
        emergency = emergency_response(BEFORE_OUTAGE)
        self.check(plan)
        self.stop_after_sending(self.monitor, emergency)
        restarted = self.offline_bot(**GRAPHIC)
        restarted.telegram.send_status_photo.side_effect = [21]
        self.assertEqual(self.check(monitor=restarted), 11)
        self.assertEqual(self.check(monitor=restarted), 11)
        self.assertEqual(self.check(plan, restarted), 21)

    def test_change_while_the_bot_is_stopped_is_still_shown(self):
        """The stopped bot showed the beginning, but not the end."""

        plan = response(BEFORE_OUTAGE)
        self.check(plan)
        emergency = emergency_response(BEFORE_OUTAGE)
        self.stop_after_sending(self.monitor, emergency)
        restarted = self.offline_bot(**GRAPHIC)
        restarted.telegram.send_status_photo.side_effect = [21]
        self.assertEqual(self.check(plan, restarted), 21)

    def test_other_new_card_does_not_confirm_a_refused_change(self):
        """The state went back, then a card came for another reason."""

        plan = response(BEFORE_OUTAGE)
        self.check(plan)
        send = self.monitor.telegram.send_status_photo
        send.side_effect = TelegramSendRefused("429")
        self.check(emergency_response(BEFORE_OUTAGE))
        self.save(plan, BEFORE_OUTAGE)
        send.side_effect = [11, 12]
        self.monitor.rotate_graphic_status_after_recovery()
        self.assertEqual(self.check(), 11)

    def test_unknown_state_changes_nothing(self):
        """Old or unfinished data does not mean the end of shutdowns."""

        emergency = emergency_response(BEFORE_OUTAGE)
        self.check(emergency)
        waiting = response(BEFORE_OUTAGE)
        waiting["12.1"]["today"]["status"] = "WaitingForSchedule"
        self.assertEqual(self.check(waiting), 10)
        old = BEFORE_OUTAGE - timedelta(hours=3)
        self.save(response(BEFORE_OUTAGE), old)
        self.assertEqual(self.check(), 10)
        self.assertEqual(self.check(emergency), 10)
        self.assertEqual(self.check(response(BEFORE_OUTAGE)), 11)

    def test_refused_card_is_tried_again(self):
        """Telegram said no, so the change is not shown yet."""

        self.check()
        send = self.monitor.telegram.send_status_photo
        send.side_effect = TelegramSendRefused("429")
        emergency = emergency_response(BEFORE_OUTAGE)
        self.assertEqual(self.check(emergency), 10)
        send.side_effect = [11]
        self.assertEqual(self.check(), 11)

    def test_card_without_an_answer_is_not_sent_twice(self):
        """It may be in the channel already."""

        self.check()
        send = self.monitor.telegram.send_status_photo
        send.side_effect = TimeoutError
        self.check(emergency_response(BEFORE_OUTAGE))
        self.check()
        self.assertEqual(send.call_count, 1)

    def test_wait_for_the_power_notice_matters_only_with_power(self):
        """With power the card waits; without it the card is replaced."""

        monitor = self.offline_bot(
            **GRAPHIC, telegram_power_notice_channel="example"
        )
        monitor.notice_channel_verified = Mock(return_value=False)
        self.check(monitor=monitor)
        monitor.storage.set_meta(RECOVERY_ROTATION_PENDING_KEY, "1000")
        monitor.state.connectivity = "online"
        emergency = emergency_response(BEFORE_OUTAGE)
        self.assertEqual(self.check(emergency, monitor), 10)
        monitor.state.connectivity = "offline"
        self.assertEqual(self.check(monitor=monitor), 11)
        pending = monitor.storage.get_meta(RECOVERY_ROTATION_PENDING_KEY)
        self.assertEqual(pending, "1000")

    def check_notice(self, monitor, notice: int | None) -> int:
        """Run one check while the channel shows this emergency notice."""

        with patch(
            "status_publisher.read_emergency_notice", return_value=notice
        ):
            return self.check(monitor=monitor)

    def test_card_moves_below_the_notice_of_another_bot(self):
        """One notice gives one new card, also after a restart."""

        settings = GRAPHIC | {"telegram_power_notice_channel": "Example"}
        monitor = self.offline_bot(**settings)
        monitor.notice_channel_verified = Mock(return_value=True)
        self.assertEqual(self.check_notice(monitor, None), 10)
        self.assertEqual(self.check_notice(monitor, 9), 10)
        monitor.telegram.send_status_photo.side_effect = [21, 31]
        self.assertEqual(self.check_notice(monitor, 20), 21)
        self.assertEqual(self.check_notice(monitor, 20), 21)
        monitor.telegram.delete.assert_called_once_with(10, CHANNEL)
        restarted = self.offline_bot(**settings)
        restarted.notice_channel_verified = Mock(return_value=True)
        self.assertEqual(self.check_notice(restarted, 20), 21)
        self.assertEqual(self.check_notice(monitor, 30), 31)

    def test_notice_of_an_unverified_channel_is_ignored(self):
        """Post numbers can be compared only within one channel."""

        monitor = self.offline_bot(
            **GRAPHIC, telegram_power_notice_channel="example"
        )
        monitor.telegram.call = Mock(return_value={"type": "channel"})
        self.assertEqual(self.check_notice(monitor, 20), 10)
        monitor.telegram.call.side_effect = RuntimeError
        self.assertEqual(self.check_notice(monitor, 20), 10)

    def test_text_post_is_replaced_too(self):
        """The channel may show the schedule as text."""

        monitor = self.offline_bot(telegram_status_chat_id=CHANNEL)
        monitor.storage.bind_status_post(
            monitor.status_message_key(), 10, CHANNEL, "text", None
        )
        self.assertEqual(self.check(monitor=monitor), 10)
        emergency = emergency_response(BEFORE_OUTAGE)
        self.assertEqual(self.check(emergency, monitor), 11)
        monitor.telegram.delete.assert_called_once_with(10, CHANNEL)
        self.stop_after_sending(monitor, response(BEFORE_OUTAGE))
        restarted = self.offline_bot(telegram_status_chat_id=CHANNEL)
        self.assertEqual(self.check(monitor=restarted), 12)

    def test_channel_without_a_schedule_is_left_alone(self):
        """The post says nothing about shutdowns, so it stays."""

        monitor = self.offline_bot(telegram_yasno_status_enabled=False)
        with patch("status_publisher.emergency_shutdowns") as read:
            monitor.maybe_republish_for_emergency()
        read.assert_not_called()


if __name__ == "__main__":
    unittest.main()
