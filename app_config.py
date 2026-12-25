"""Settings of the bot: what can be set and how it is read at start.

Everything comes from environment variables (see ``.env.example``).
``load_config`` reads them once, checks the values and returns one
``Config`` object. The rest of the bot reads settings only from it.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram_i18n import LANGUAGES


def read_version() -> str:
    """Read the packaged software version from the adjacent VERSION file."""

    path = Path(__file__).with_name("VERSION")
    try:
        version = path.read_text().strip()
    except OSError as exc:
        raise RuntimeError(f"cannot read VERSION file: {path}") from exc
    if not version:
        raise RuntimeError(f"VERSION file is empty: {path}")
    return version


VERSION = read_version()

# Policy for TELEGRAM_POWER_NOTICE_CHANNEL: the new status card waits for
# the public "power is back" post, but only for a limited time. After
# TELEGRAM_POWER_NOTICE_MAX_WAIT_MIN minutes with every phase online, the
# bot publishes the card without the notice, so the order of the two
# posts is best effort, never a reason to keep an old card forever.
POWER_NOTICE_MAX_WAIT_DEFAULT_MIN = 15
POWER_NOTICE_MAX_WAIT_LIMIT_MIN = 120

METER_MODELS = {
    "pro_em50": "Shelly Pro EM-50",
    "em_gen3": "Shelly EM Gen3",
    "pm_mini_gen3": "Shelly PM Mini Gen3",
    "plus_pm_mini": "Shelly Plus PM Mini",
    "plus_1pm": "Shelly Plus 1PM",
    "1pm_gen3": "Shelly 1PM Gen3",
    "1pm_gen4": "Shelly 1PM Gen4",
    "1pm_mini_gen3": "Shelly 1PM Mini Gen3",
    "1pm_mini_gen4": "Shelly 1PM Mini Gen4",
    "pro3em": "Shelly Pro 3EM / Pro 3EM-3CT63",
}

METER_RPC = {
    "pro_em50": "EM1.GetStatus",
    "em_gen3": "EM1.GetStatus",
    "pm_mini_gen3": "PM1.GetStatus",
    "plus_pm_mini": "PM1.GetStatus",
    "plus_1pm": "Switch.GetStatus",
    "1pm_gen3": "Switch.GetStatus",
    "1pm_gen4": "Switch.GetStatus",
    "1pm_mini_gen3": "Switch.GetStatus",
    "1pm_mini_gen4": "Switch.GetStatus",
}


@dataclass(frozen=True, slots=True)
class Config:
    """Runtime configuration."""

    shelly_host: str
    shelly_meter_type: str
    em1_id: int
    shelly_user: str
    shelly_password: str
    shelly_timeout: float
    phase_l2_host: str
    phase_l2_em1_id: int
    phase_l2_user: str
    phase_l2_password: str
    phase_l3_host: str
    phase_l3_em1_id: int
    phase_l3_user: str
    phase_l3_password: str
    poll_interval: float
    telegram_token: str
    telegram_chat_id: str
    telegram_status_chat_id: str
    telegram_interval: float
    telegram_min_edit_interval: float
    telegram_allowed_user_ids: tuple[str, ...]
    telegram_admin_user_ids: tuple[str, ...]
    persist_update_offset: bool
    telegram_silent_default: bool
    telegram_language: str
    telegram_quiet_start_hour: int
    telegram_quiet_end_hour: int
    voltage_notification_cooldown_min: int
    voltage_status_edit_window_min: int
    low_voltage_alert_enabled: bool
    low_voltage_alert_v: float
    low_voltage_recovery_v: float
    significant_change: float
    retention_days: int
    database_path: Path
    timezone: str
    health_host: str
    health_port: int
    stale_after: float
    offline_after_failures: int
    recovery_after_successes: int
    offline_log_interval: float
    availability_alerts_enabled: bool
    alerts_enabled: bool
    voltage_instability_enabled: bool
    warning_low: float
    warning_high: float
    critical_low: float
    critical_high: float
    alert_dwell_sec: float
    alert_recovery_dwell_sec: float
    daily_summary_enabled: bool
    daily_summary_hour: int
    daily_summary_minute: int
    backup_dir: Path
    telegram_pin_status: bool
    # Outage schedule sources and picture card switches. An empty value
    # or False turns the matching feature off.
    yasno_cache_file: str = ""
    yasno_trusted_cache_file: str = ""
    yasno_group: str = ""
    # The group of the text status block. It comes from the same
    # YASNO_GROUP variable, but an unset variable means group 12.1 here,
    # while a variable set to an empty value stays empty.
    yasno_status_group: str = "12.1"
    telegram_yasno_status_enabled: bool = False
    community_outage_cache_file: str = ""
    community_outage_region: str = ""
    community_outage_group: str = ""
    dtek_region: str = ""
    dtek_group: str = ""
    telegram_graphic_channel_enabled: bool = False
    telegram_graphic_owner_approved: bool = False
    # Warn the channel 30 minutes before a planned outage.
    telegram_outage_notice_enabled: bool = True
    # Public channel whose "power is back" post the new card waits for,
    # and how long. An empty name means that the card does not wait.
    telegram_power_notice_channel: str = ""
    # Show big changes of any phase sooner than small ones.
    telegram_adaptive_status_enabled: bool = False
    telegram_power_notice_max_wait_sec: float = (
        POWER_NOTICE_MAX_WAIT_DEFAULT_MIN * 60.0
    )


def env_bool(name: str, default: bool = False) -> bool:
    """Read a boolean environment variable."""

    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def power_notice_max_wait_seconds() -> float:
    """Read how long to wait for the public power-on notice, in seconds.

    TELEGRAM_POWER_NOTICE_MAX_WAIT_MIN accepts whole minutes from 1 to
    POWER_NOTICE_MAX_WAIT_LIMIT_MIN. Empty or invalid values use the
    default of POWER_NOTICE_MAX_WAIT_DEFAULT_MIN minutes.
    """

    raw = os.getenv("TELEGRAM_POWER_NOTICE_MAX_WAIT_MIN", "").strip()
    minutes = int(raw) if raw.isascii() and raw.isdecimal() else 0
    if not 1 <= minutes <= POWER_NOTICE_MAX_WAIT_LIMIT_MIN:
        minutes = POWER_NOTICE_MAX_WAIT_DEFAULT_MIN
    return minutes * 60.0


def parse_user_ids(raw: str) -> tuple[str, ...]:
    """Parse a comma-separated Telegram user allow-list."""

    values = tuple(item.strip() for item in raw.split(",") if item.strip())
    if any(not item.lstrip("-").isdigit() for item in values):
        raise ValueError("TELEGRAM_ALLOWED_USER_IDS must contain numeric IDs")
    return values


def secret_setting(env_name: str, file_env_name: str) -> str:
    """Read a secret from an env value or an optional secret file."""

    direct = os.getenv(env_name, "").strip()
    if direct:
        return direct
    secret_file = os.getenv(file_env_name, "").strip()
    if not secret_file:
        return ""
    try:
        return Path(secret_file).read_text().strip()
    except FileNotFoundError:
        return ""


def telegram_policy_settings() -> dict[str, object]:
    """Load Telegram notification-policy settings."""

    return {
        "persist_update_offset": env_bool(
            "TELEGRAM_PERSIST_UPDATE_OFFSET", True
        ),
        "telegram_silent_default": env_bool(
            "TELEGRAM_SILENT_BY_DEFAULT", True
        ),
        "telegram_language": os.getenv("TELEGRAM_LANGUAGE", "ru")
        .strip()
        .lower(),
        "telegram_quiet_start_hour": int(
            os.getenv("TELEGRAM_QUIET_START_HOUR", "23")
        ),
        "telegram_quiet_end_hour": int(
            os.getenv("TELEGRAM_QUIET_END_HOUR", "7")
        ),
        "voltage_notification_cooldown_min": int(
            os.getenv("VOLTAGE_NOTIFICATION_COOLDOWN_MIN", "5")
        ),
        "voltage_status_edit_window_min": int(
            os.getenv("VOLTAGE_STATUS_EDIT_WINDOW_MIN", "10")
        ),
        "low_voltage_alert_enabled": env_bool(
            "LOW_VOLTAGE_ALERT_ENABLED", True
        ),
        "low_voltage_alert_v": float(os.getenv("LOW_VOLTAGE_ALERT_V", "180")),
        "low_voltage_recovery_v": float(
            os.getenv("LOW_VOLTAGE_RECOVERY_V", "185")
        ),
    }


def telegram_settings() -> dict[str, object]:
    """Load Telegram-specific configuration values."""

    settings = {
        "telegram_token": secret_setting(
            "TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_TOKEN_FILE"
        ),
        "telegram_chat_id": secret_setting(
            "TELEGRAM_CHAT_ID", "TELEGRAM_CHAT_ID_FILE"
        ),
        "telegram_status_chat_id": os.getenv(
            "TELEGRAM_STATUS_CHAT_ID", ""
        ).strip(),
        "telegram_adaptive_status_enabled": env_bool(
            "TELEGRAM_ADAPTIVE_STATUS_ENABLED", False
        ),
        "telegram_interval": float(
            os.getenv("TELEGRAM_UPDATE_INTERVAL_SEC", "60")
        ),
        "telegram_min_edit_interval": float(
            os.getenv("TELEGRAM_MIN_EDIT_INTERVAL_SEC", "15")
        ),
        "telegram_allowed_user_ids": parse_user_ids(
            os.getenv("TELEGRAM_ALLOWED_USER_IDS", "")
        ),
        "telegram_admin_user_ids": parse_user_ids(
            os.getenv("TELEGRAM_ADMIN_USER_IDS", "")
        ),
    }
    settings.update(telegram_policy_settings())
    return settings


def shelly_settings() -> dict[str, object]:
    """Load phase sensor connection settings."""

    return {
        "shelly_host": os.getenv("SHELLY_HOST", "").strip(),
        "shelly_meter_type": os.getenv("SHELLY_METER_TYPE", "pro_em50")
        .strip()
        .lower(),
        "em1_id": int(os.getenv("SHELLY_EM1_ID", "0")),
        "shelly_user": os.getenv("SHELLY_USERNAME", "admin"),
        "shelly_password": secret_setting(
            "SHELLY_PASSWORD", "SHELLY_PASSWORD_FILE"
        ),
        "shelly_timeout": float(os.getenv("SHELLY_TIMEOUT_SEC", "4")),
        "phase_l2_host": os.getenv("PHASE_L2_HOST", "").strip(),
        "phase_l2_em1_id": int(os.getenv("PHASE_L2_EM1_ID", "0")),
        "phase_l2_user": os.getenv("PHASE_L2_USERNAME", "admin"),
        "phase_l2_password": secret_setting(
            "PHASE_L2_PASSWORD", "PHASE_L2_PASSWORD_FILE"
        ),
        "phase_l3_host": os.getenv("PHASE_L3_HOST", "").strip(),
        "phase_l3_em1_id": int(os.getenv("PHASE_L3_EM1_ID", "0")),
        "phase_l3_user": os.getenv("PHASE_L3_USERNAME", "admin"),
        "phase_l3_password": secret_setting(
            "PHASE_L3_PASSWORD", "PHASE_L3_PASSWORD_FILE"
        ),
    }


def monitoring_core_settings(poll: float) -> dict[str, object]:
    """Load storage, polling, health, and connectivity settings."""

    return {
        "poll_interval": poll,
        "significant_change": float(os.getenv("SIGNIFICANT_CHANGE_V", "0.5")),
        "retention_days": int(os.getenv("RETENTION_DAYS", "90")),
        "database_path": Path(
            os.getenv("DATABASE_PATH", "/data/voltage.sqlite3")
        ),
        "timezone": os.getenv("TIMEZONE", "Europe/Kyiv"),
        # Local-only by default: /dashboard and /metrics have no login.
        # compose.yaml sets 0.0.0.0 inside the container and publishes
        # the port on 127.0.0.1 of the host.
        "health_host": os.getenv("HEALTH_HOST", "127.0.0.1"),
        "health_port": int(os.getenv("HEALTH_PORT", "8080")),
        "stale_after": float(
            os.getenv("STALE_AFTER_SEC", str(max(45, poll * 3)))
        ),
        "offline_after_failures": int(
            os.getenv("SHELLY_OFFLINE_AFTER_FAILURES", "3")
        ),
        "recovery_after_successes": int(
            os.getenv("SHELLY_RECOVERY_AFTER_SUCCESSES", "2")
        ),
        "offline_log_interval": float(
            os.getenv("SHELLY_OFFLINE_LOG_INTERVAL_SEC", "300")
        ),
        "backup_dir": Path(
            os.getenv("BACKUP_DIR", "/var/backups/shelly-voltage")
        ),
    }


def monitoring_alert_settings() -> dict[str, object]:
    """Load voltage alert, summary, and status pin settings."""

    return {
        "availability_alerts_enabled": env_bool("AVAILABILITY_ALERTS_ENABLED"),
        "alerts_enabled": env_bool("ALERTS_ENABLED"),
        "voltage_instability_enabled": env_bool(
            "VOLTAGE_INSTABILITY_ENABLED", True
        ),
        "warning_low": float(os.getenv("WARNING_LOW_V", "207")),
        "warning_high": float(os.getenv("WARNING_HIGH_V", "253")),
        "critical_low": float(os.getenv("CRITICAL_LOW_V", "190")),
        "critical_high": float(os.getenv("CRITICAL_HIGH_V", "255")),
        "alert_dwell_sec": float(os.getenv("ALERT_DWELL_SEC", "15")),
        "alert_recovery_dwell_sec": float(
            os.getenv("ALERT_RECOVERY_DWELL_SEC", "30")
        ),
        "daily_summary_enabled": env_bool("DAILY_SUMMARY_ENABLED", True),
        "daily_summary_hour": int(os.getenv("DAILY_SUMMARY_HOUR", "22")),
        "daily_summary_minute": int(os.getenv("DAILY_SUMMARY_MINUTE", "55")),
        "telegram_pin_status": env_bool("TELEGRAM_PIN_STATUS", False),
    }


def monitoring_settings(poll: float) -> dict[str, object]:
    """Load all local monitoring settings."""

    settings = monitoring_core_settings(poll)
    settings.update(monitoring_alert_settings())
    return settings


def env_switch(name: str) -> bool:
    """Return True only when a deployment switch is set to exactly "1"."""

    return os.getenv(name) == "1"


def schedule_settings() -> dict[str, object]:
    """Load outage schedule sources and picture card switches."""

    return {
        "yasno_cache_file": os.getenv("YASNO_CACHE_FILE", ""),
        "yasno_trusted_cache_file": os.getenv("YASNO_TRUSTED_CACHE_FILE", ""),
        "yasno_group": os.getenv("YASNO_GROUP", ""),
        "yasno_status_group": os.getenv("YASNO_GROUP", "12.1"),
        "telegram_yasno_status_enabled": env_switch(
            "TELEGRAM_YASNO_STATUS_ENABLED"
        ),
        "community_outage_cache_file": os.getenv(
            "COMMUNITY_OUTAGE_CACHE_FILE", ""
        ),
        "community_outage_region": os.getenv("COMMUNITY_OUTAGE_REGION", ""),
        "community_outage_group": os.getenv("COMMUNITY_OUTAGE_GROUP", ""),
        "dtek_region": os.getenv("DTEK_REGION", ""),
        "dtek_group": os.getenv("DTEK_GROUP", ""),
        "telegram_graphic_channel_enabled": env_switch(
            "TELEGRAM_GRAPHIC_CHANNEL_ENABLED"
        ),
        "telegram_graphic_owner_approved": env_switch(
            "TELEGRAM_GRAPHIC_OWNER_APPROVED"
        ),
        "telegram_outage_notice_enabled": env_bool(
            "TELEGRAM_OUTAGE_NOTICE_ENABLED", True
        ),
        "telegram_power_notice_channel": os.getenv(
            "TELEGRAM_POWER_NOTICE_CHANNEL", ""
        ).strip(),
        "telegram_power_notice_max_wait_sec": power_notice_max_wait_seconds(),
    }


def load_config() -> Config:
    """Load and validate configuration from the environment."""

    poll = float(os.getenv("POLL_INTERVAL_SEC", "10"))
    values = shelly_settings()
    values.update(telegram_settings())
    values.update(monitoring_settings(poll))
    values.update(schedule_settings())
    cfg = Config(**values)
    validate_config(cfg)
    return cfg


def validate_shelly_config(cfg: Config) -> None:
    """Validate Shelly and phase connection settings."""

    if not cfg.shelly_host:
        raise ValueError("SHELLY_HOST is required")
    if cfg.shelly_meter_type not in METER_MODELS:
        choices = ", ".join(sorted(METER_MODELS))
        raise ValueError(f"SHELLY_METER_TYPE must be one of: {choices}")
    if cfg.em1_id not in {0, 1}:
        raise ValueError("SHELLY_EM1_ID must be 0 or 1")
    if cfg.phase_l2_em1_id not in {0, 1} or cfg.phase_l3_em1_id not in {0, 1}:
        raise ValueError("PHASE_L2/L3_EM1_ID must be 0 or 1")
    if cfg.shelly_timeout <= 0:
        raise ValueError("SHELLY_TIMEOUT_SEC must be > 0")
    if cfg.poll_interval < 1:
        raise ValueError("POLL_INTERVAL_SEC must be >= 1")


def validate_telegram_config(cfg: Config) -> None:
    """Validate Telegram timing and notification settings."""

    if cfg.telegram_interval < 5:
        raise ValueError("TELEGRAM_UPDATE_INTERVAL_SEC must be >= 5")
    if cfg.telegram_language not in LANGUAGES:
        raise ValueError("TELEGRAM_LANGUAGE must be ru, uk, or en")
    if cfg.telegram_min_edit_interval < 1:
        raise ValueError("TELEGRAM_MIN_EDIT_INTERVAL_SEC must be >= 1")
    hours = (cfg.telegram_quiet_start_hour, cfg.telegram_quiet_end_hour)
    if any(hour < 0 or hour > 23 for hour in hours):
        raise ValueError("Telegram quiet hours must be between 0 and 23")
    if not 0 <= cfg.voltage_notification_cooldown_min <= 60:
        raise ValueError(
            "VOLTAGE_NOTIFICATION_COOLDOWN_MIN must be between 0 and 60"
        )
    if cfg.voltage_status_edit_window_min not in {3, 5, 10}:
        raise ValueError("VOLTAGE_STATUS_EDIT_WINDOW_MIN must be 3, 5, or 10")
    if cfg.low_voltage_recovery_v <= cfg.low_voltage_alert_v:
        raise ValueError(
            "LOW_VOLTAGE_RECOVERY_V must exceed LOW_VOLTAGE_ALERT_V"
        )


def validate_monitoring_config(cfg: Config) -> None:
    """Validate storage, health and voltage alert settings."""

    if cfg.stale_after < cfg.poll_interval:
        raise ValueError("STALE_AFTER_SEC must be >= POLL_INTERVAL_SEC")
    if cfg.offline_after_failures < 1 or cfg.recovery_after_successes < 1:
        raise ValueError("connectivity hysteresis values must be >= 1")
    if cfg.offline_log_interval < cfg.poll_interval:
        raise ValueError(
            "SHELLY_OFFLINE_LOG_INTERVAL_SEC must be >= POLL_INTERVAL_SEC"
        )
    if cfg.retention_days < 1:
        raise ValueError("RETENTION_DAYS must be >= 1")
    if cfg.alert_dwell_sec < 0 or cfg.alert_recovery_dwell_sec < 0:
        raise ValueError("alert dwell values must be >= 0")
    if not 0 <= cfg.daily_summary_hour <= 23:
        raise ValueError("DAILY_SUMMARY_HOUR must be 0..23")
    if not 0 <= cfg.daily_summary_minute <= 59:
        raise ValueError("DAILY_SUMMARY_MINUTE must be 0..59")
    ZoneInfo(cfg.timezone)
    thresholds = [
        cfg.critical_low,
        cfg.warning_low,
        cfg.warning_high,
        cfg.critical_high,
    ]
    if thresholds != sorted(thresholds):
        raise ValueError("Voltage thresholds are not ordered")


def validate_config(cfg: Config) -> None:
    """Validate configuration without network calls."""

    numeric_settings = (
        cfg.shelly_timeout,
        cfg.poll_interval,
        cfg.telegram_interval,
        cfg.telegram_min_edit_interval,
        cfg.low_voltage_alert_v,
        cfg.low_voltage_recovery_v,
        cfg.significant_change,
        cfg.stale_after,
        cfg.offline_log_interval,
        cfg.warning_low,
        cfg.warning_high,
        cfg.critical_low,
        cfg.critical_high,
        cfg.alert_dwell_sec,
        cfg.alert_recovery_dwell_sec,
    )
    if not all(math.isfinite(value) for value in numeric_settings):
        raise ValueError("numeric settings must be finite")
    validate_shelly_config(cfg)
    validate_telegram_config(cfg)
    validate_monitoring_config(cfg)
