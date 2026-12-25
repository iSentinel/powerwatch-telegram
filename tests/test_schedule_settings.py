"""Tests for schedule and picture card settings read once at start."""

from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from schedule_env import apply_schedule_settings, schedule_env
from test_app import APP, config

import app_config
import message_text

NAMES = (
    "YASNO_CACHE_FILE",
    "YASNO_TRUSTED_CACHE_FILE",
    "YASNO_GROUP",
    "TELEGRAM_YASNO_STATUS_ENABLED",
    "COMMUNITY_OUTAGE_CACHE_FILE",
    "COMMUNITY_OUTAGE_REGION",
    "COMMUNITY_OUTAGE_GROUP",
    "DTEK_REGION",
    "DTEK_GROUP",
    "TELEGRAM_GRAPHIC_CHANNEL_ENABLED",
    "TELEGRAM_GRAPHIC_OWNER_APPROVED",
    "TELEGRAM_OUTAGE_NOTICE_ENABLED",
    "TELEGRAM_POWER_NOTICE_CHANNEL",
    "TELEGRAM_POWER_NOTICE_MAX_WAIT_MIN",
)


def loaded(values: dict[str, str]) -> dict[str, object]:
    """Load the schedule settings from an environment with only these."""

    with patch.dict(os.environ, values):
        for name in NAMES:
            if name not in values:
                os.environ.pop(name, None)
        return app_config.schedule_settings()


class ScheduleSettingsTests(unittest.TestCase):
    """The environment is read into Config, not at every use."""

    def test_everything_is_off_without_environment_values(self):
        """Unset values load as empty text and False."""

        settings = loaded({})
        self.assertEqual(settings.pop("yasno_status_group"), "12.1")
        wait = settings.pop("telegram_power_notice_max_wait_sec")
        self.assertEqual(wait, 15 * 60.0)
        # The warning is on by default, but needs a schedule to work.
        self.assertIs(settings.pop("telegram_outage_notice_enabled"), True)
        self.assertEqual(len(settings), len(NAMES) - 2)
        for name, value in settings.items():
            with self.subTest(name=name):
                self.assertIn(value, ("", False))

    def test_values_are_copied_from_the_environment(self):
        """Paths, groups and regions arrive unchanged."""

        settings = loaded(
            {
                "YASNO_CACHE_FILE": "/data/raw.json",
                "YASNO_TRUSTED_CACHE_FILE": "/data/trusted.json",
                "YASNO_GROUP": "12.1",
                "COMMUNITY_OUTAGE_CACHE_FILE": "/data/mirror.json",
                "COMMUNITY_OUTAGE_REGION": "kyiv",
                "COMMUNITY_OUTAGE_GROUP": "3.2",
                "DTEK_REGION": "kyiv",
                "DTEK_GROUP": "4.1",
            }
        )
        self.assertEqual(settings["yasno_cache_file"], "/data/raw.json")
        self.assertEqual(
            settings["yasno_trusted_cache_file"], "/data/trusted.json"
        )
        self.assertEqual(settings["yasno_group"], "12.1")
        self.assertEqual(
            settings["community_outage_cache_file"], "/data/mirror.json"
        )
        self.assertEqual(settings["community_outage_region"], "kyiv")
        self.assertEqual(settings["community_outage_group"], "3.2")
        self.assertEqual(settings["dtek_region"], "kyiv")
        self.assertEqual(settings["dtek_group"], "4.1")

    def test_power_notice_settings_are_loaded(self):
        """The channel loses outer spaces, minutes become seconds."""

        settings = loaded(
            {
                "TELEGRAM_POWER_NOTICE_CHANNEL": " example ",
                "TELEGRAM_POWER_NOTICE_MAX_WAIT_MIN": "5",
            }
        )
        self.assertEqual(settings["telegram_power_notice_channel"], "example")
        self.assertEqual(settings["telegram_power_notice_max_wait_sec"], 300.0)
        defaults = config()
        self.assertEqual(defaults.telegram_power_notice_channel, "")
        self.assertEqual(defaults.telegram_power_notice_max_wait_sec, 900.0)

    def test_running_bot_uses_its_own_wait_limit(self):
        """The wait ends by the loaded limit, not by the environment."""

        monitor = SimpleNamespace(
            cfg=config(telegram_power_notice_max_wait_sec=60.0),
            last_recovery_at=1000.0,
        )
        expired = APP.Monitor.power_notice_wait_expired
        env = {"TELEGRAM_POWER_NOTICE_MAX_WAIT_MIN": "120"}
        with (
            patch.dict(os.environ, env),
            patch.object(APP.logger, "warning"),
        ):
            with patch.object(APP.time, "time", return_value=1059.0):
                self.assertFalse(expired(monitor))
            with patch.object(APP.time, "time", return_value=1061.0):
                self.assertTrue(expired(monitor))

    def test_unset_and_empty_group_stay_different_for_the_text_status(self):
        """Unset means group 12.1, an empty value stays empty."""

        self.assertEqual(loaded({})["yasno_status_group"], "12.1")
        self.assertEqual(loaded({"YASNO_GROUP": ""})["yasno_status_group"], "")
        self.assertEqual(
            loaded({"YASNO_GROUP": "7.2"})["yasno_status_group"], "7.2"
        )
        self.assertEqual(config().yasno_status_group, "12.1")

    def status_group(self, group: dict[str, str]) -> str:
        """Return the group the text status block asks the schedule for."""

        monitor = SimpleNamespace(cfg=config(), language="uk")
        env = {
            "TELEGRAM_YASNO_STATUS_ENABLED": "1",
            "YASNO_TRUSTED_CACHE_FILE": "/fake/cache",
            **group,
        }
        with (
            patch.dict(os.environ, env),
            patch.object(
                message_text, "multiphase_status_text", return_value="S"
            ),
            patch.object(message_text, "append_yasno_forecast") as append,
        ):
            if not group:
                os.environ.pop("YASNO_GROUP", None)
            apply_schedule_settings(monitor)
            message_text.channel_status_text(monitor)
        return append.call_args.args[2]

    def test_text_status_keeps_an_explicitly_empty_group_empty(self):
        """An operator's empty YASNO_GROUP never turns into group 12.1."""

        self.assertEqual(self.status_group({"YASNO_GROUP": ""}), "")
        self.assertEqual(self.status_group({}), "12.1")
        self.assertEqual(self.status_group({"YASNO_GROUP": "3.1"}), "3.1")

    def test_switches_accept_only_the_exact_value_one(self):
        """Words such as "true" or "yes" do not turn a switch on."""

        switches = {
            "TELEGRAM_YASNO_STATUS_ENABLED": "telegram_yasno_status_enabled",
            "TELEGRAM_GRAPHIC_CHANNEL_ENABLED": (
                "telegram_graphic_channel_enabled"
            ),
            "TELEGRAM_GRAPHIC_OWNER_APPROVED": (
                "telegram_graphic_owner_approved"
            ),
        }
        for name, field in switches.items():
            for raw in ("0", "", "true", "yes", "on", " 1", "1 ", "01"):
                with self.subTest(name=name, raw=raw):
                    self.assertFalse(loaded({name: raw})[field])
            self.assertTrue(loaded({name: "1"})[field])

    def test_load_config_includes_the_schedule_settings(self):
        """A started bot carries the values in its Config."""

        env = {"SHELLY_HOST": "192.0.2.10", "YASNO_GROUP": "7.2"}
        with patch.dict(os.environ, env):
            self.assertEqual(APP.load_config().yasno_group, "7.2")

    def test_config_built_without_the_new_fields_keeps_them_off(self):
        """Older code that builds a Config by hand still works."""

        cfg = config()
        self.assertEqual(cfg.yasno_trusted_cache_file, "")
        self.assertFalse(cfg.telegram_graphic_channel_enabled)

    def test_later_environment_changes_do_not_reach_a_running_bot(self):
        """Only the values present at start are used."""

        monitor = SimpleNamespace(
            cfg=config(telegram_status_chat_id="-100123")
        )
        check = APP.Monitor.graphic_channel_opted_in
        flags = {
            "TELEGRAM_GRAPHIC_CHANNEL_ENABLED": "1",
            "TELEGRAM_GRAPHIC_OWNER_APPROVED": "1",
        }
        with patch.dict(os.environ, flags):
            self.assertFalse(check(monitor))
        with schedule_env(monitor, flags):
            self.assertTrue(check(monitor))

    def test_helper_restores_the_settings_after_the_block(self):
        """The test helper leaves a monitor as it found it."""

        monitor = SimpleNamespace(cfg=config(yasno_group="1.1"))
        with schedule_env(monitor, {"YASNO_GROUP": "9.9"}):
            self.assertEqual(monitor.cfg.yasno_group, "9.9")
        self.assertEqual(monitor.cfg.yasno_group, "1.1")
        self.assertNotEqual(os.environ.get("YASNO_GROUP"), "9.9")


if __name__ == "__main__":
    unittest.main()
