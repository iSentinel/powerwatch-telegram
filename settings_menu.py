"""Show the private settings menu in Telegram and apply the choices.

`SettingsMenu` is a part of the `Monitor` class of `app.py`, kept in its
own file. It loads the saved settings, draws the pages and buttons of the
menu, checks every choice and saves it. It uses the database, the Telegram
client and the current values that `Monitor` keeps.
"""

from __future__ import annotations

import math
from contextlib import closing

from app_config import METER_MODELS
from status_timing import NEVER
from telegram_i18n import LANGUAGES, tr


class SettingsMenu:
    """The settings part of `Monitor`: pages, buttons and saved values."""

    def setting_defaults(self) -> dict[str, str]:
        """Return notification defaults from environment configuration."""

        return {
            "meter_type": self.cfg.shelly_meter_type,
            "language": self.cfg.telegram_language,
            "instability_enabled": "1"
            if self.cfg.voltage_instability_enabled
            else "0",
            "silent": "1" if self.cfg.telegram_silent_default else "0",
            "quiet_enabled": "1",
            "notify_cooldown": str(self.cfg.voltage_notification_cooldown_min),
            "status_edit_window": str(self.cfg.voltage_status_edit_window_min),
            "quiet_start": str(self.cfg.telegram_quiet_start_hour),
            "quiet_end": str(self.cfg.telegram_quiet_end_hour),
            "low_enabled": "1" if self.cfg.low_voltage_alert_enabled else "0",
            "low_v": str(self.cfg.low_voltage_alert_v),
            "recovery_v": str(self.cfg.low_voltage_recovery_v),
            "alerts_enabled": "1" if self.cfg.alerts_enabled else "0",
            "warning_low": str(self.cfg.warning_low),
            "critical_low": str(self.cfg.critical_low),
            "warning_high": str(self.cfg.warning_high),
            "critical_high": str(self.cfg.critical_high),
            "availability_enabled": "1"
            if self.cfg.availability_alerts_enabled
            else "0",
            "outage_notice_enabled": "1"
            if self.cfg.telegram_outage_notice_enabled
            else "0",
            "daily_enabled": "1" if self.cfg.daily_summary_enabled else "0",
            "daily_hour": str(self.cfg.daily_summary_hour),
            "daily_minute": str(self.cfg.daily_summary_minute),
            "pin_status": "1" if self.cfg.telegram_pin_status else "0",
            "alert_dwell": str(self.cfg.alert_dwell_sec),
            "warning_dwell": str(self.cfg.alert_dwell_sec),
            "recovery_dwell": str(self.cfg.alert_recovery_dwell_sec),
        }

    def setting_value(self, name: str) -> str:
        """Read one runtime setting with environment fallback."""

        stored = self.storage.get_meta(f"telegram_setting_{name}")
        if stored is not None:
            return stored
        if name == "warning_dwell":
            return self.setting_value("alert_dwell")
        return self.setting_defaults()[name]

    def load_runtime_settings(self) -> None:
        """Apply all persisted settings without restarting the service."""

        meter_type = self.setting_value("meter_type")
        if meter_type != self.meter_type:
            self.reconfigure_meter_type(meter_type)
        self.load_runtime_notification_settings()
        self.load_runtime_alert_settings()

    def load_runtime_notification_settings(self) -> None:
        """Apply Telegram delivery and display settings."""

        self.language = self.setting_value("language")
        self.instability_enabled = (
            self.setting_value("instability_enabled") == "1"
        )
        self.telegram.silent_default = self.setting_value("silent") == "1"
        self.telegram.quiet_enabled = (
            self.setting_value("quiet_enabled") == "1"
        )
        self.telegram.quiet_start_hour = int(self.setting_value("quiet_start"))
        self.telegram.quiet_end_hour = int(self.setting_value("quiet_end"))
        self.notification_cooldown_min = int(
            self.setting_value("notify_cooldown")
        )
        self.status_edit_window_min = int(
            self.setting_value("status_edit_window")
        )
        self.pin_status = self.setting_value("pin_status") == "1"

    def validated_warning_dwell(self) -> float:
        """Reject invalid saved warning dwell without disrupting alerts."""

        try:
            value = float(self.setting_value("warning_dwell"))
        except (TypeError, ValueError, OverflowError):
            return self.alert_dwell
        if not math.isfinite(value) or not 0 <= value <= 600:
            return self.alert_dwell
        return value

    def load_runtime_alert_settings(self) -> None:
        """Apply voltage thresholds, summaries, and alert timing settings."""

        self.low_voltage_alert_enabled = (
            self.setting_value("low_enabled") == "1"
        )
        self.low_voltage_alert_v = float(self.setting_value("low_v"))
        self.low_voltage_recovery_v = float(self.setting_value("recovery_v"))
        self.alerts_enabled = self.setting_value("alerts_enabled") == "1"
        self.warning_low = float(self.setting_value("warning_low"))
        self.critical_low = float(self.setting_value("critical_low"))
        self.warning_high = float(self.setting_value("warning_high"))
        self.critical_high = float(self.setting_value("critical_high"))
        self.availability_alerts_enabled = (
            self.setting_value("availability_enabled") == "1"
        )
        self.outage_notice_enabled = (
            self.setting_value("outage_notice_enabled") == "1"
        )
        self.daily_summary_enabled = self.setting_value("daily_enabled") == "1"
        self.daily_summary_hour = int(self.setting_value("daily_hour"))
        self.daily_summary_minute = int(self.setting_value("daily_minute"))
        self.alert_dwell = float(self.setting_value("alert_dwell"))
        self.warning_dwell = self.validated_warning_dwell()
        self.recovery_dwell = float(self.setting_value("recovery_dwell"))

    def settings_state_labels(self) -> dict[str, str]:
        """Return short localized labels used by the settings view."""

        cooldown = (
            tr(self.language, "minutes", value=self.notification_cooldown_min)
            if self.notification_cooldown_min
            else tr(self.language, "state_off")
        )
        on = tr(self.language, "state_on")
        off = tr(self.language, "state_off")
        return {
            "silent": tr(
                self.language,
                "silent" if self.telegram.silent_default else "audible",
            ),
            "quiet": on if self.telegram.quiet_enabled else off,
            "low": on if self.low_voltage_alert_enabled else off,
            "levels": on if self.alerts_enabled else off,
            "maintenance": on if self.maintenance_active() else off,
            "availability": on if self.availability_alerts_enabled else off,
            "outage_notice": on if self.outage_notice_enabled else off,
            "summary": on if self.daily_summary_enabled else off,
            "pin": on if self.pin_status else off,
            "instability": on if self.instability_enabled else off,
            "cooldown": cooldown,
            "edit_window": tr(
                self.language, "minutes", value=self.status_edit_window_min
            ),
        }

    def settings_text(self) -> str:
        """Render the localized Telegram notification policy."""

        labels = self.settings_state_labels()
        lines = [tr(self.language, "settings_title"), ""]
        lines.extend(self.settings_delivery_lines(labels))
        lines.extend(self.settings_alert_lines(labels))
        return "\n".join(lines)

    def settings_delivery_lines(self, labels: dict[str, str]) -> list[str]:
        """Render delivery, language, and edit-window setting lines."""

        lang = self.language
        quiet = (
            f"{self.telegram.quiet_start_hour:02d}:00–"
            f"{self.telegram.quiet_end_hour:02d}:00"
        )
        return [
            tr(
                lang,
                "settings_module",
                value=METER_MODELS.get(self.meter_type, self.meter_type),
            ),
            tr(
                lang,
                "settings_language",
                value={"ru": "RU", "uk": "UA", "en": "EN"}[lang],
            ),
            tr(lang, "settings_normal", value=labels["silent"]),
            tr(lang, "settings_quiet", state=labels["quiet"], hours=quiet),
            tr(lang, "settings_cooldown", value=labels["cooldown"]),
            tr(lang, "settings_edit", value=labels["edit_window"]),
            tr(lang, "settings_instability", state=labels["instability"]),
        ]

    def settings_alert_lines(self, labels: dict[str, str]) -> list[str]:
        """Render alert and schedule/status setting lines."""

        lines = self.settings_threshold_lines(labels)
        lines.extend(self.settings_schedule_lines(labels))
        return lines

    def settings_threshold_lines(self, labels: dict[str, str]) -> list[str]:
        """Render voltage threshold and maintenance setting lines."""

        lang = self.language
        voltage_range = (
            f"{self.critical_low:g}/{self.warning_low:g}–"
            f"{self.warning_high:g}/{self.critical_high:g} V"
        )
        return [
            tr(
                lang,
                "settings_low",
                state=labels["low"],
                voltage=self.low_voltage_alert_v,
            ),
            tr(lang, "settings_recovery", voltage=self.low_voltage_recovery_v),
            tr(lang, "settings_warning_dwell", dwell=self.warning_dwell),
            tr(
                lang,
                "settings_levels",
                state=labels["levels"],
                range=voltage_range,
            ),
            tr(lang, "settings_maintenance", state=labels["maintenance"]),
        ]

    def settings_schedule_lines(self, labels: dict[str, str]) -> list[str]:
        """Render phase, outage, summary, pin, and dwell setting lines."""

        lang = self.language
        summary_time = (
            f"{self.daily_summary_hour:02d}:{self.daily_summary_minute:02d}"
        )
        return [
            tr(
                lang,
                "settings_lines",
                phases=self.phase_labels(),
            ),
            tr(lang, "settings_outage", state=labels["availability"]),
            tr(lang, "settings_outage_notice", state=labels["outage_notice"]),
            tr(
                lang,
                "settings_summary",
                state=labels["summary"],
                time=summary_time,
            ),
            tr(lang, "settings_pin", state=labels["pin"]),
            tr(
                lang,
                "settings_dwell",
                dwell=self.alert_dwell,
                recovery=self.recovery_dwell,
            ),
        ]

    def settings_main_text(self) -> str:
        """Render a compact settings dashboard."""

        labels = self.settings_state_labels()
        lang = self.language
        return "\n".join(
            [
                tr(lang, "settings_title"),
                tr(
                    lang,
                    "settings_module",
                    value=METER_MODELS.get(self.meter_type, self.meter_type),
                ),
                tr(
                    lang,
                    "settings_language",
                    value={"ru": "RU", "uk": "UA", "en": "EN"}[lang],
                ),
                tr(
                    lang,
                    "settings_levels",
                    state=labels["levels"],
                    range=self.voltage_range_text(),
                ),
                tr(lang, "settings_warning_dwell", dwell=self.warning_dwell),
                tr(lang, "settings_outage", state=labels["availability"]),
                "",
                tr(lang, "settings_choose"),
            ]
        )

    def voltage_range_text(self) -> str:
        """Return the ordered warning and critical voltage range."""

        unit = tr(self.language, "unit_voltage")
        return (
            f"{self.critical_low:g}/{self.warning_low:g}–"
            f"{self.warning_high:g}/{self.critical_high:g} {unit}"
        )

    def settings_device_text(self) -> str:
        """Render the Shelly device settings page."""

        labels = self.settings_state_labels()
        return "\n".join(
            [
                tr(self.language, "settings_section_device"),
                tr(
                    self.language,
                    "settings_module",
                    value=METER_MODELS.get(self.meter_type, self.meter_type),
                ),
                tr(
                    self.language,
                    "settings_lines",
                    phases=self.phase_labels(),
                ),
                tr(self.language, "settings_pin", state=labels["pin"]),
            ]
        )

    def settings_notifications_text(self) -> str:
        """Render notification settings without unrelated controls."""

        labels = self.settings_state_labels()
        lang = self.language
        quiet = (
            f"{self.telegram.quiet_start_hour:02d}:00–"
            f"{self.telegram.quiet_end_hour:02d}:00"
        )
        return "\n".join(
            [
                tr(lang, "settings_section_notifications"),
                tr(
                    lang,
                    "settings_language",
                    value={"ru": "RU", "uk": "UA", "en": "EN"}[lang],
                ),
                tr(lang, "settings_normal", value=labels["silent"]),
                tr(lang, "settings_quiet", state=labels["quiet"], hours=quiet),
                tr(lang, "settings_cooldown", value=labels["cooldown"]),
                tr(lang, "settings_edit", value=labels["edit_window"]),
                tr(lang, "settings_instability", state=labels["instability"]),
            ]
        )

    def settings_voltage_text(self) -> str:
        """Render voltage thresholds and dwell settings."""

        labels = self.settings_state_labels()
        lang = self.language
        return "\n".join(
            [
                tr(lang, "settings_section_voltage"),
                tr(
                    lang,
                    "settings_low",
                    state=labels["low"],
                    voltage=self.low_voltage_alert_v,
                ),
                tr(
                    lang,
                    "settings_recovery",
                    voltage=self.low_voltage_recovery_v,
                ),
                tr(
                    lang,
                    "settings_levels",
                    state=labels["levels"],
                    range=self.voltage_range_text(),
                ),
                tr(lang, "settings_warning_dwell", dwell=self.warning_dwell),
                tr(
                    lang,
                    "settings_dwell",
                    dwell=self.alert_dwell,
                    recovery=self.recovery_dwell,
                ),
            ]
        )

    def settings_schedule_text(self) -> str:
        """Render outage, summary, and status schedule settings."""

        labels = self.settings_state_labels()
        summary_time = (
            f"{self.daily_summary_hour:02d}:{self.daily_summary_minute:02d}"
        )
        return "\n".join(
            [
                tr(self.language, "settings_section_schedule"),
                tr(
                    self.language,
                    "settings_outage",
                    state=labels["availability"],
                ),
                tr(
                    self.language,
                    "settings_outage_notice",
                    state=labels["outage_notice"],
                ),
                tr(
                    self.language,
                    "settings_summary",
                    state=labels["summary"],
                    time=summary_time,
                ),
                tr(self.language, "settings_pin", state=labels["pin"]),
            ]
        )

    def settings_service_text(self) -> str:
        """Render maintenance and local storage health."""

        labels = self.settings_state_labels()
        return "\n".join(
            [
                tr(self.language, "settings_section_service"),
                tr(
                    self.language,
                    "settings_maintenance",
                    state=labels["maintenance"],
                ),
                self.backup_health_text(),
            ]
        )

    def settings_title_value_text(
        self, title_key: str, value_key: str, **values: object
    ) -> str:
        """Render a focused page with a title and one current value."""

        return "\n".join(
            [
                tr(self.language, title_key),
                tr(self.language, value_key, **values),
            ]
        )

    def settings_meter_page_text(self) -> str:
        """Render the Shelly model selector summary."""

        value = METER_MODELS.get(self.meter_type, self.meter_type)
        return self.settings_title_value_text(
            "settings_section_meter", "settings_module", value=value
        )

    def settings_language_page_text(self) -> str:
        """Render the language selector summary."""

        value = {"ru": "RU", "uk": "UA", "en": "EN"}[self.language]
        return self.settings_title_value_text(
            "settings_section_language", "settings_language", value=value
        )

    def settings_quiet_page_text(self) -> str:
        """Render quiet-hours status and current window."""

        state = self.settings_state_labels()["quiet"]
        start = self.telegram.quiet_start_hour
        end = self.telegram.quiet_end_hour
        return self.settings_title_value_text(
            "settings_section_quiet",
            "settings_quiet",
            state=state,
            hours=f"{start:02d}:00–{end:02d}:00",
        )

    def settings_policy_page_text(self, page: str) -> str:
        """Render cooldown or edit-window current value."""

        labels = self.settings_state_labels()
        mapping = {
            "cooldown": (
                "settings_section_cooldown",
                "settings_cooldown",
                labels["cooldown"],
            ),
            "edit": (
                "settings_section_edit",
                "settings_edit",
                labels["edit_window"],
            ),
        }
        title, value_key, value = mapping[page]
        return self.settings_title_value_text(title, value_key, value=value)

    def settings_level_page_text(self, page: str) -> str:
        """Render low or high ordered voltage thresholds."""

        key = (
            "settings_section_low"
            if page == "low"
            else "settings_section_high"
        )
        labels = self.settings_state_labels()
        return self.settings_title_value_text(
            key,
            "settings_levels",
            state=labels["levels"],
            range=self.voltage_range_text(),
        )

    def settings_legacy_low_page_text(self) -> str:
        """Render legacy low-voltage alert thresholds."""

        labels = self.settings_state_labels()
        lines = [
            tr(self.language, "settings_section_legacy_low"),
            tr(
                self.language,
                "settings_low",
                state=labels["low"],
                voltage=self.low_voltage_alert_v,
            ),
            tr(
                self.language,
                "settings_recovery",
                voltage=self.low_voltage_recovery_v,
            ),
        ]
        return "\n".join(lines)

    def settings_dwell_page_text(self) -> str:
        """Render alert and recovery dwell values."""

        return self.settings_title_value_text(
            "settings_section_dwell",
            "settings_dwell",
            dwell=self.alert_dwell,
            recovery=self.recovery_dwell,
        )

    def settings_summary_time_page_text(self) -> str:
        """Render daily summary state and schedule."""

        labels = self.settings_state_labels()
        time_value = (
            f"{self.daily_summary_hour:02d}:{self.daily_summary_minute:02d}"
        )
        return self.settings_title_value_text(
            "settings_section_summary_time",
            "settings_summary",
            state=labels["summary"],
            time=time_value,
        )

    def settings_simple_page_text(self, page: str) -> str:
        """Render one focused settings subpage."""

        handlers = {
            "meter": self.settings_meter_page_text,
            "language": self.settings_language_page_text,
            "quiet": self.settings_quiet_page_text,
            "cooldown": lambda: self.settings_policy_page_text("cooldown"),
            "edit": lambda: self.settings_policy_page_text("edit"),
            "tests": lambda: tr(self.language, "settings_section_tests"),
            "low": lambda: self.settings_level_page_text("low"),
            "high": lambda: self.settings_level_page_text("high"),
            "legacy_low": self.settings_legacy_low_page_text,
            "dwell": self.settings_dwell_page_text,
            "summary_time": self.settings_summary_time_page_text,
            "reset": lambda: tr(self.language, "settings_reset_confirm"),
        }
        if page not in handlers:
            raise ValueError("unknown settings page")
        return handlers[page]()

    def settings_page_text(self, page: str = "main") -> str:
        """Render one compact settings page."""

        pages = {
            "main": self.settings_main_text,
            "device": self.settings_device_text,
            "notifications": self.settings_notifications_text,
            "voltage": self.settings_voltage_text,
            "schedule": self.settings_schedule_text,
            "service": self.settings_service_text,
        }
        if page in pages:
            return pages[page]()
        return self.settings_simple_page_text(page)

    def setting_button(self, text: str, data: str) -> dict[str, str]:
        """Build one Telegram settings callback button."""

        return {"text": text, "callback_data": f"cfg:{data}"}

    def translated_button(
        self, key: str, data: str, **values: object
    ) -> dict[str, str]:
        """Build one localized Telegram settings button."""

        return self.setting_button(tr(self.language, key, **values), data)

    def meter_setting_rows(self) -> list[list[dict[str, str]]]:
        """Build Shelly model selector rows."""

        button = self.setting_button
        return [
            [button("📟 Pro EM-50", "meter_em50")],
            [button("💰 EM Gen3", "meter_em_gen3")],
            [button("💰 PM Mini Gen3", "meter_pm_mini_gen3")],
            [button("💰 Plus PM Mini", "meter_plus_pm_mini")],
            [button("🔌 Plus 1PM", "meter_plus_1pm")],
            [
                button("🔌 1PM Gen3", "meter_1pm_gen3"),
                button("1PM Gen4", "meter_1pm_gen4"),
            ],
            [
                button("🔌 1PM Mini G3", "meter_1pm_mini_gen3"),
                button("1PM Mini G4", "meter_1pm_mini_gen4"),
            ],
            [button("⚡ Pro 3EM / 3CT63", "meter_pro3em")],
        ]

    def notification_setting_rows(self) -> list[list[dict[str, str]]]:
        """Build localized notification settings rows."""

        b = self.setting_button
        rows = [[b("RU", "lang_ru"), b("UA", "lang_uk"), b("EN", "lang_en")]]
        rows.extend(self.notification_policy_rows())
        rows.extend(self.notification_test_rows())
        rows.extend(self.notification_threshold_rows())
        return rows

    def notification_policy_rows(self) -> list[list[dict[str, str]]]:
        """Build quiet-hours, cooldown, and edit-window controls."""

        tb = self.translated_button
        return [
            [tb("button_silent", "silent_toggle")],
            [tb("button_quiet", "quiet_toggle")],
            [
                tb("button_cooldown_off", "cooldown_0"),
                tb("button_cooldown_min", "cooldown_3", value=3),
            ],
            [
                tb("button_cooldown_min", "cooldown_5", value=5),
                tb("button_cooldown_min", "cooldown_10", value=10),
            ],
            [
                tb("button_edit", "editwindow_3", value=3),
                tb("button_edit", "editwindow_5", value=5),
                tb("button_edit", "editwindow_10", value=10),
            ],
            [tb("button_instability", "instability_toggle")],
        ]

    def notification_test_rows(self) -> list[list[dict[str, str]]]:
        """Build explicit Telegram delivery and edit test controls."""

        tb = self.translated_button
        return [
            [
                tb("button_test_loud", "test_loud"),
                tb("button_test_silent", "test_silent"),
            ],
            [tb("button_test_edit", "test_edit")],
        ]

    def notification_threshold_rows(self) -> list[list[dict[str, str]]]:
        """Build quiet-hour and legacy low-voltage controls."""

        tb = self.translated_button
        return [
            [
                tb("button_start_dec", "start_dec"),
                tb("button_start_inc", "start_inc"),
            ],
            [tb("button_end_dec", "end_dec"), tb("button_end_inc", "end_inc")],
            [tb("button_low", "low_toggle")],
            [
                tb("button_threshold", "low_dec", delta="-5V"),
                tb("button_threshold", "low_inc", delta="+5V"),
            ],
            [
                tb("button_recovery", "rec_dec", delta="-5V"),
                tb("button_recovery", "rec_inc", delta="+5V"),
            ],
        ]

    def warning_dwell_setting_rows(self) -> list[list[dict[str, str]]]:
        """Build localizable warning-only confirmation presets."""

        button = self.setting_button
        return [
            [
                button(
                    tr(self.language, "button_warning_dwell", seconds=n),
                    f"warnwait_{n}",
                )
                for n in pair
            ]
            for pair in ((15, 60), (180, 300))
        ]

    def voltage_setting_rows(self) -> list[list[dict[str, str]]]:
        """Build warning and critical voltage setting rows."""

        button = self.setting_button
        return [
            [button("⚠️ Уровни ON/OFF", "alerts_toggle")],
            *self.warning_dwell_setting_rows(),
            [
                button("Warn low -5V", "warnlow_dec"),
                button("Warn low +5V", "warnlow_inc"),
            ],
            [
                button("Crit low -5V", "critlow_dec"),
                button("Crit low +5V", "critlow_inc"),
            ],
            [
                button("Warn high -5V", "warnhigh_dec"),
                button("Warn high +5V", "warnhigh_inc"),
            ],
            [
                button("Crit high -5V", "crithigh_dec"),
                button("Crit high +5V", "crithigh_inc"),
            ],
        ]

    def schedule_setting_rows(self) -> list[list[dict[str, str]]]:
        """Build outage, summary, pin, and maintenance setting rows."""

        button = self.setting_button
        return [
            [
                button(
                    tr(self.language, "button_outage"), "availability_toggle"
                )
            ],
            [button(tr(self.language, "button_summary"), "daily_toggle")],
            [
                button("Summary -1h", "dailyhour_dec"),
                button("Summary +1h", "dailyhour_inc"),
            ],
            [
                button("Summary -5m", "dailymin_dec"),
                button("Summary +5m", "dailymin_inc"),
            ],
            [button(tr(self.language, "button_pin"), "pin_toggle")],
            [
                button("Dwell -5s", "dwell_dec"),
                button("Dwell +5s", "dwell_inc"),
            ],
            [
                button("Recovery -5s", "recdwell_dec"),
                button("Recovery +5s", "recdwell_inc"),
            ],
            [
                button("🛠 Maintenance 60m", "maint_60"),
                button("Maintenance OFF", "maint_off"),
            ],
            [button(tr(self.language, "button_reset"), "reset")],
        ]

    def settings_nav_button(self, key: str, page: str) -> dict[str, str]:
        """Build one compact settings navigation button."""

        return {
            "text": tr(self.language, key),
            "callback_data": f"cfg:nav:{page}",
        }

    def settings_action_button(
        self, text: str, page: str, action: str
    ) -> dict[str, str]:
        """Build one page-preserving settings action button."""

        return {
            "text": text,
            "callback_data": f"cfg:set:{page}:{action}",
        }

    def settings_back_button(self, page: str) -> dict[str, str]:
        """Build one localized settings Back button."""

        return self.settings_nav_button("settings_back", page)

    def selected_choice(self, label: str, selected: bool) -> str:
        """Prefix the active settings choice with a check mark."""

        return f"✅ {label}" if selected else label

    def settings_main_rows(self) -> list[list[dict[str, str]]]:
        """Build the five compact top-level settings sections."""

        nav = self.settings_nav_button
        return [
            [
                nav("settings_section_device", "device"),
                nav("settings_section_voltage", "voltage"),
            ],
            [
                nav("settings_section_notifications", "notifications"),
                nav("settings_section_schedule", "schedule"),
            ],
            [nav("settings_section_service", "service")],
        ]

    def settings_device_rows(self) -> list[list[dict[str, str]]]:
        """Build device settings navigation."""

        return [
            [self.settings_nav_button("settings_change_meter", "meter")],
            [self.settings_back_button("main")],
        ]

    def settings_meter_rows(self) -> list[list[dict[str, str]]]:
        """Build a compact Shelly model selector."""

        choices = [
            ("Pro EM-50", "meter_em50", "pro_em50"),
            ("EM Gen3", "meter_em_gen3", "em_gen3"),
            ("PM Mini G3", "meter_pm_mini_gen3", "pm_mini_gen3"),
            ("Plus PM Mini", "meter_plus_pm_mini", "plus_pm_mini"),
            ("Plus 1PM", "meter_plus_1pm", "plus_1pm"),
            ("1PM Gen3", "meter_1pm_gen3", "1pm_gen3"),
            ("1PM Gen4", "meter_1pm_gen4", "1pm_gen4"),
            ("1PM Mini G3", "meter_1pm_mini_gen3", "1pm_mini_gen3"),
            ("1PM Mini G4", "meter_1pm_mini_gen4", "1pm_mini_gen4"),
            ("Pro 3EM", "meter_pro3em", "pro3em"),
        ]
        buttons = [
            self.settings_action_button(
                self.selected_choice(label, self.meter_type == value),
                "device",
                action,
            )
            for label, action, value in choices
        ]
        rows = [
            buttons[index : index + 2] for index in range(0, len(buttons), 2)
        ]
        rows.append([self.settings_back_button("device")])
        return rows

    def settings_notification_rows(self) -> list[list[dict[str, str]]]:
        """Build compact notification settings controls."""

        nav = self.settings_nav_button
        action = self.settings_action_button
        return [
            [
                nav("settings_section_language", "language"),
                action(
                    tr(self.language, "button_silent"),
                    "notifications",
                    "silent_toggle",
                ),
            ],
            [
                nav("settings_section_quiet", "quiet"),
                nav("settings_section_cooldown", "cooldown"),
            ],
            [
                nav("settings_section_edit", "edit"),
                action(
                    tr(self.language, "button_instability"),
                    "notifications",
                    "instability_toggle",
                ),
            ],
            [nav("settings_section_tests", "tests")],
            [self.settings_back_button("main")],
        ]

    def settings_language_rows(self) -> list[list[dict[str, str]]]:
        """Build language choices and return navigation."""

        choices = [("RU", "ru"), ("UA", "uk"), ("EN", "en")]
        buttons = [
            self.settings_action_button(
                self.selected_choice(label, self.language == value),
                "notifications",
                f"lang_{value}",
            )
            for label, value in choices
        ]
        return [buttons, [self.settings_back_button("notifications")]]

    def settings_quiet_rows(self) -> list[list[dict[str, str]]]:
        """Build quiet-hours controls."""

        action = self.settings_action_button

        def tb(key: str, act: str) -> dict[str, str]:
            """Build one quiet-hours action button."""

            return action(tr(self.language, key), "quiet", act)

        return [
            [tb("button_quiet", "quiet_toggle")],
            [
                tb("button_start_dec", "start_dec"),
                tb("button_start_inc", "start_inc"),
            ],
            [tb("button_end_dec", "end_dec"), tb("button_end_inc", "end_inc")],
            [self.settings_back_button("notifications")],
        ]

    def settings_choice_rows(
        self, page: str, prefix: str, values: tuple[int, ...]
    ) -> list[list[dict[str, str]]]:
        """Build two-column minute choices for cooldown or edit window."""

        current = (
            self.notification_cooldown_min
            if prefix == "cooldown"
            else self.status_edit_window_min
        )
        buttons = []
        for value in values:
            label = (
                "OFF"
                if value == 0
                else tr(self.language, "minutes", value=value)
            )
            buttons.append(
                self.settings_action_button(
                    self.selected_choice(label, current == value),
                    "notifications",
                    f"{prefix}_{value}",
                )
            )
        rows = [
            buttons[index : index + 2] for index in range(0, len(buttons), 2)
        ]
        rows.append([self.settings_back_button("notifications")])
        return rows

    def settings_test_rows(self) -> list[list[dict[str, str]]]:
        """Build explicit notification test controls."""

        action = self.settings_action_button
        return [
            [
                action(
                    tr(self.language, "button_test_loud"), "tests", "test_loud"
                ),
                action(
                    tr(self.language, "button_test_silent"),
                    "tests",
                    "test_silent",
                ),
            ],
            [
                action(
                    tr(self.language, "button_test_edit"), "tests", "test_edit"
                )
            ],
            [self.settings_back_button("notifications")],
        ]

    def settings_voltage_rows(self) -> list[list[dict[str, str]]]:
        """Build compact voltage threshold navigation."""

        nav = self.settings_nav_button
        action = self.settings_action_button
        return [
            [
                action(
                    tr(self.language, "button_levels"),
                    "voltage",
                    "alerts_toggle",
                )
            ],
            [
                nav("settings_section_low", "low"),
                nav("settings_section_high", "high"),
            ],
            [
                nav("settings_section_legacy_low", "legacy_low"),
                nav("settings_section_dwell", "dwell"),
            ],
            [self.settings_back_button("main")],
        ]

    def settings_low_rows(self) -> list[list[dict[str, str]]]:
        """Build low warning and critical threshold controls."""

        action = self.settings_action_button
        return [
            [
                action("Crit -5V", "low", "critlow_dec"),
                action("Crit +5V", "low", "critlow_inc"),
            ],
            [
                action("Warn -5V", "low", "warnlow_dec"),
                action("Warn +5V", "low", "warnlow_inc"),
            ],
            [self.settings_back_button("voltage")],
        ]

    def settings_high_rows(self) -> list[list[dict[str, str]]]:
        """Build high warning and critical threshold controls."""

        action = self.settings_action_button
        return [
            [
                action("Warn -5V", "high", "warnhigh_dec"),
                action("Warn +5V", "high", "warnhigh_inc"),
            ],
            [
                action("Crit -5V", "high", "crithigh_dec"),
                action("Crit +5V", "high", "crithigh_inc"),
            ],
            [self.settings_back_button("voltage")],
        ]

    def settings_legacy_low_rows(self) -> list[list[dict[str, str]]]:
        """Build the legacy low-voltage alert controls."""

        action = self.settings_action_button

        def tb(key: str, act: str, **values: object) -> dict[str, str]:
            """Build one legacy low-voltage action button."""

            text = tr(self.language, key, **values)
            return action(text, "legacy_low", act)

        return [
            [tb("button_low", "low_toggle")],
            [
                tb("button_threshold", "low_dec", delta="-5V"),
                tb("button_threshold", "low_inc", delta="+5V"),
            ],
            [
                tb("button_recovery", "rec_dec", delta="-5V"),
                tb("button_recovery", "rec_inc", delta="+5V"),
            ],
            [self.settings_back_button("voltage")],
        ]

    def settings_dwell_rows(self) -> list[list[dict[str, str]]]:
        """Build dwell and recovery-delay controls."""

        action = self.settings_action_button
        return [
            [
                action("Dwell -5s", "dwell", "dwell_dec"),
                action("Dwell +5s", "dwell", "dwell_inc"),
            ],
            [
                action("Recovery -5s", "dwell", "recdwell_dec"),
                action("Recovery +5s", "dwell", "recdwell_inc"),
            ],
            [self.settings_back_button("voltage")],
        ]

    def settings_schedule_rows(self) -> list[list[dict[str, str]]]:
        """Build schedule and status controls."""

        action = self.settings_action_button
        nav = self.settings_nav_button
        return [
            [
                action(
                    tr(self.language, "button_outage"),
                    "schedule",
                    "availability_toggle",
                )
            ],
            [
                action(
                    tr(self.language, "button_outage_notice"),
                    "schedule",
                    "outage_notice_toggle",
                )
            ],
            [
                action(
                    tr(self.language, "button_summary"),
                    "schedule",
                    "daily_toggle",
                )
            ],
            [nav("settings_section_summary_time", "summary_time")],
            [
                action(
                    tr(self.language, "button_pin"), "schedule", "pin_toggle"
                )
            ],
            [self.settings_back_button("main")],
        ]

    def settings_summary_time_rows(self) -> list[list[dict[str, str]]]:
        """Build daily summary time controls."""

        action = self.settings_action_button
        return [
            [
                action("Hour -1", "summary_time", "dailyhour_dec"),
                action("Hour +1", "summary_time", "dailyhour_inc"),
            ],
            [
                action("Minute -5", "summary_time", "dailymin_dec"),
                action("Minute +5", "summary_time", "dailymin_inc"),
            ],
            [self.settings_back_button("schedule")],
        ]

    def settings_service_rows(self) -> list[list[dict[str, str]]]:
        """Build maintenance and reset controls."""

        action = self.settings_action_button
        return [
            [
                action("🛠 Maintenance 60m", "service", "maint_60"),
                action("Maintenance OFF", "service", "maint_off"),
            ],
            [self.settings_nav_button("button_reset", "reset")],
            [self.settings_back_button("main")],
        ]

    def settings_reset_rows(self) -> list[list[dict[str, str]]]:
        """Build explicit reset confirmation controls."""

        return [
            [
                self.settings_action_button(
                    tr(self.language, "settings_reset_yes"), "service", "reset"
                )
            ],
            [self.settings_nav_button("settings_cancel", "service")],
        ]

    def settings_keyboard(self, page: str = "main") -> dict:
        """Build one compact settings keyboard page."""

        handlers = {
            "main": self.settings_main_rows,
            "device": self.settings_device_rows,
            "meter": self.settings_meter_rows,
            "notifications": self.settings_notification_rows,
            "language": self.settings_language_rows,
            "quiet": self.settings_quiet_rows,
            "cooldown": lambda: self.settings_choice_rows(
                "cooldown", "cooldown", (0, 3, 5, 10)
            ),
            "edit": lambda: self.settings_choice_rows(
                "edit", "editwindow", (3, 5, 10)
            ),
            "tests": self.settings_test_rows,
            "voltage": self.settings_voltage_rows,
            "low": self.settings_low_rows,
            "high": self.settings_high_rows,
            "legacy_low": self.settings_legacy_low_rows,
            "dwell": self.settings_dwell_rows,
            "schedule": self.settings_schedule_rows,
            "summary_time": self.settings_summary_time_rows,
            "service": self.settings_service_rows,
            "reset": self.settings_reset_rows,
        }
        if page not in handlers:
            raise ValueError("unknown settings page")
        return {"inline_keyboard": handlers[page]()}

    def apply_meter_setting(self, action: str, values: dict[str, str]) -> bool:
        """Select one supported Shelly monitoring backend."""

        choices = {
            "meter_em50": "pro_em50",
            "meter_em_gen3": "em_gen3",
            "meter_pm_mini_gen3": "pm_mini_gen3",
            "meter_plus_pm_mini": "plus_pm_mini",
            "meter_plus_1pm": "plus_1pm",
            "meter_1pm_gen3": "1pm_gen3",
            "meter_1pm_gen4": "1pm_gen4",
            "meter_1pm_mini_gen3": "1pm_mini_gen3",
            "meter_1pm_mini_gen4": "1pm_mini_gen4",
            "meter_pro3em": "pro3em",
        }
        if action not in choices:
            return False
        values["meter_type"] = choices[action]
        return True

    def apply_basic_setting(self, action: str, values: dict[str, str]) -> bool:
        """Apply toggles, choices, and quiet-hour actions."""

        if self.apply_toggle_or_language(action, values):
            return True
        if action.startswith("cooldown_"):
            return self.apply_minute_choice(
                action,
                values,
                "cooldown_",
                "notify_cooldown",
                {"0", "3", "5", "10"},
            )
        if action.startswith("editwindow_"):
            return self.apply_minute_choice(
                action,
                values,
                "editwindow_",
                "status_edit_window",
                {"3", "5", "10"},
            )
        if action not in {"start_dec", "start_inc", "end_dec", "end_inc"}:
            return False
        key = "quiet_start" if action.startswith("start") else "quiet_end"
        step = -1 if action.endswith("dec") else 1
        values[key] = str((int(values[key]) + step) % 24)
        return True

    def apply_toggle_or_language(
        self, action: str, values: dict[str, str]
    ) -> bool:
        """Apply one boolean toggle or language selection."""

        toggles = {
            "silent_toggle": "silent",
            "quiet_toggle": "quiet_enabled",
            "low_toggle": "low_enabled",
            "alerts_toggle": "alerts_enabled",
            "availability_toggle": "availability_enabled",
            "outage_notice_toggle": "outage_notice_enabled",
            "daily_toggle": "daily_enabled",
            "pin_toggle": "pin_status",
            "instability_toggle": "instability_enabled",
        }
        if action in toggles:
            key = toggles[action]
            values[key] = "0" if values[key] == "1" else "1"
            return True
        if not action.startswith("lang_"):
            return False
        language = action.removeprefix("lang_")
        if language not in LANGUAGES:
            raise ValueError("unsupported language")
        values["language"] = language
        return True

    def apply_minute_choice(
        self,
        action: str,
        values: dict[str, str],
        prefix: str,
        key: str,
        allowed: set[str],
    ) -> bool:
        """Apply one validated minute-based settings choice."""

        minutes = action.removeprefix(prefix)
        if minutes not in allowed:
            raise ValueError("unsupported minute setting")
        values[key] = minutes
        return True

    def apply_low_setting(self, action: str, values: dict[str, str]) -> bool:
        """Adjust low-voltage and recovery thresholds."""

        if action not in {"low_dec", "low_inc", "rec_dec", "rec_inc"}:
            return False
        key = "low_v" if action.startswith("low") else "recovery_v"
        step = -5.0 if action.endswith("dec") else 5.0
        candidate = max(100.0, min(260.0, float(values[key]) + step))
        values[key] = f"{candidate:g}"
        if float(values["recovery_v"]) > float(values["low_v"]):
            return True
        if key == "low_v":
            values["recovery_v"] = f"{min(265.0, candidate + 5):g}"
        else:
            values["low_v"] = f"{max(95.0, candidate - 5):g}"
        return True

    def apply_timing_setting(
        self, action: str, values: dict[str, str]
    ) -> bool:
        """Adjust daily-summary time and alert dwell values."""

        if action in {"dailyhour_dec", "dailyhour_inc"}:
            step = -1 if action.endswith("dec") else 1
            values["daily_hour"] = str((int(values["daily_hour"]) + step) % 24)
            return True
        if action in {"dailymin_dec", "dailymin_inc"}:
            step = -5 if action.endswith("dec") else 5
            values["daily_minute"] = str(
                (int(values["daily_minute"]) + step) % 60
            )
            return True
        if action in {
            "dwell_dec",
            "dwell_inc",
            "recdwell_dec",
            "recdwell_inc",
        }:
            key = (
                "recovery_dwell"
                if action.startswith("recdwell")
                else "alert_dwell"
            )
            step = -5.0 if action.endswith("dec") else 5.0
            previous = values[key]
            values[key] = (
                f"{max(0.0, min(300.0, float(values[key]) + step)):g}"
            )
            if key == "alert_dwell" and values["warning_dwell"] == previous:
                values["warning_dwell"] = values[key]
            return True
        return False

    def apply_warning_dwell_setting(
        self, action: str, values: dict[str, str]
    ) -> bool:
        """Configure warning-only dwell, keeping critical speed unchanged."""

        if not action.startswith("warnwait_"):
            return False
        seconds = action.removeprefix("warnwait_")
        if seconds not in {"15", "60", "180", "300"}:
            raise ValueError("unsupported warning dwell choice")
        values["warning_dwell"] = seconds
        return True

    def apply_level_setting(self, action: str, values: dict[str, str]) -> bool:
        """Adjust ordered warning and critical voltage thresholds."""

        prefixes = {
            "warnlow": "warning_low",
            "critlow": "critical_low",
            "warnhigh": "warning_high",
            "crithigh": "critical_high",
        }
        prefix = action.rsplit("_", 1)[0]
        if prefix not in prefixes or not action.endswith(("dec", "inc")):
            return False
        key = prefixes[prefix]
        step = -5.0 if action.endswith("dec") else 5.0
        values[key] = f"{max(100.0, min(300.0, float(values[key]) + step)):g}"
        order = (
            "critical_low",
            "warning_low",
            "warning_high",
            "critical_high",
        )
        ordered = [float(values[name]) for name in order]
        if ordered != sorted(ordered):
            raise ValueError("threshold order")
        return True

    def persist_settings(
        self, values: dict[str, str], original: dict[str, str], user_id: str
    ) -> None:
        """Commit changed settings and their audit together before applying."""

        with closing(self.storage.connect()) as db, db:
            for name, value in values.items():
                old = original.get(name)
                if old == value:
                    continue
                self.storage.set_meta(f"telegram_setting_{name}", value, db)
                self.storage.audit_setting(user_id, name, old, value, db)
        self.load_runtime_settings()

    def save_settings_action(
        self, action: str, user_id: str
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Read, change, and apply settings without interleaving a poll."""

        with self.config_lock:
            original = {
                name: self.setting_value(name)
                for name in self.setting_defaults()
            }
            values = original.copy()
            if action == "reset":
                values = self.setting_defaults()
            elif not (
                self.apply_meter_setting(action, values)
                or self.apply_basic_setting(action, values)
                or self.apply_low_setting(action, values)
                or self.apply_timing_setting(action, values)
                or self.apply_warning_dwell_setting(action, values)
                or self.apply_level_setting(action, values)
            ):
                raise ValueError("unknown settings action")
            self.persist_settings(values, original, user_id)
            return original, values

    def update_setting(self, action: str, user_id: str = "system") -> None:
        """Apply one settings action, then refresh Telegram if needed."""

        if action in {"maint_60", "maint_off"}:
            self.set_maintenance(60 if action == "maint_60" else 0)
            return
        original, values = self.save_settings_action(action, user_id)
        if original["pin_status"] != values["pin_status"]:
            self.sync_status_pin_setting()
        if original["language"] != values["language"]:
            self.telegram.set_commands(self.language)
            self.last_telegram = NEVER
            self.last_sent_connectivity = None
            self.update_status()

    def run_notification_test(self, action: str) -> None:
        """Run an explicit private Telegram delivery/edit test."""

        if action == "test_loud":
            self.telegram.send_test(tr(self.language, "test_loud"), True)
            return
        if action == "test_silent":
            self.telegram.send_test(tr(self.language, "test_silent"), False)
            return
        if action != "test_edit":
            raise ValueError("unknown notification test")
        message_id = self.telegram.send_test(
            tr(self.language, "test_edit_start"), False
        )
        self.telegram.edit(message_id, tr(self.language, "test_edit_done"))

    def settings_callback_action(self, action: str) -> tuple[str, str | None]:
        """Return target page and optional mutation from callback data."""

        if action.startswith("nav:"):
            return action.split(":", 1)[1], None
        if action.startswith("set:"):
            parts = action.split(":", 2)
            if len(parts) != 3 or not parts[1] or not parts[2]:
                raise ValueError("invalid settings callback")
            return parts[1], parts[2]
        return "main", action

    def settings_callback_context(self, query: dict) -> tuple | None:
        """Validate one settings callback and return its execution context."""

        message = query.get("message") or {}
        if (
            str(message.get("chat", {}).get("id", ""))
            != self.cfg.telegram_chat_id
        ):
            return None
        callback_id = str(query.get("id", ""))
        user_id = str((query.get("from") or {}).get("id", ""))
        if not self.is_admin(user_id):
            self.telegram.answer_callback(
                callback_id, tr(self.language, "only_admin")
            )
            return None
        data = str(query.get("data", ""))
        if not data.startswith("cfg:"):
            self.telegram.answer_callback(callback_id)
            return None
        return callback_id, user_id, message, data.split(":", 1)[1]

    def apply_settings_callback(self, action: str, user_id: str) -> None:
        """Run a settings mutation or explicit notification test."""

        if action.startswith("test_"):
            self.run_notification_test(action)
            return
        self.update_setting(action, user_id)
