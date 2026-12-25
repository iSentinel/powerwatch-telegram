"""Write the texts of the Telegram messages.

The functions get measurements and settings and return ready text in the
chosen language. They do not send anything.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from advanced_features import (
    format_stamp,
    outage_history,
    phase_stats,
    weekly_connection_stats,
    weekly_quality_stats,
)
from app_config import Config
from health_server import phase_service_snapshot
from runtime_state import RuntimeState
from storage import Storage
from telegram_channel_yasno import append_yasno_forecast
from telegram_i18n import duration_text, tr

if TYPE_CHECKING:
    from app import Monitor


def format_time(ts: float, cfg: Config) -> str:
    """Format local timestamp."""

    zone = ZoneInfo(cfg.timezone)
    return datetime.fromtimestamp(ts, zone).strftime("%d.%m.%Y %H:%M:%S")


def fmt(value: float | None) -> str:
    """Format an optional voltage value."""

    return "—" if value is None else f"{value:.1f}"


def format_duration(seconds: float | None) -> str:
    """Format an optional duration without excessive precision."""

    total = max(0, int(seconds or 0))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}ч {minutes}м"
    if minutes:
        return f"{minutes}м {secs}с"
    return f"{secs}с"


def offline_status_lines(
    snap: dict[str, object], ts: float, cfg: Config
) -> list[str]:
    """Render outage timing without presenting stale electrical values."""

    lines = []
    offline_since = snap.get("offline_since")
    if offline_since is not None:
        lines.append(
            "⏱ Недоступен: "
            f"{format_duration(time.time() - float(offline_since))}"
        )
    lines.extend(["", f"🕐 Последние данные: {format_time(ts, cfg)}"])
    return lines


def status_text(
    state: RuntimeState,
    storage: Storage,
    cfg: Config,
) -> str:
    """Render the stable Telegram status card without inventing zero volts."""

    snap = state.snapshot()
    connectivity = str(snap["connectivity"])
    labels = {
        "online": "🟢 Shelly: online",
        "recovering": "🟡 Shelly: восстанавливается",
        "offline": "🔴 Shelly: недоступен",
        "starting": "🟡 Shelly: запуск",
    }
    lines = ["⚡ Напряжение сети", "", labels.get(connectivity, connectivity)]
    if snap["voltage"] is None or snap["frequency"] is None:
        return "\n".join(lines + ["", "Нет корректных измерений."])
    ts = float(snap["last_success"] or time.time())
    if connectivity == "offline":
        return "\n".join(lines + offline_status_lines(snap, ts, cfg))
    stats = storage.day_stats(ts)
    lines.extend(
        [
            f"🔌 Сейчас: {float(snap['voltage']):.1f} V",
            f"〰️ Частота: {float(snap['frequency']):.2f} Hz",
            "",
            f"📉 Минимум сегодня: {fmt(stats['min'])} V",
            f"📈 Максимум сегодня: {fmt(stats['max'])} V",
            f"📊 Среднее сегодня: {fmt(stats['avg'])} V",
            f"🔢 Измерений сегодня: {stats['count']}",
            "",
            f"🕐 Обновлено: {format_time(ts, cfg)}",
        ]
    )
    return "\n".join(lines)


def localized_clock_skew(language: str, seconds: object) -> str:
    """Render a device time difference in the selected language."""

    if seconds is None:
        return tr(language, "device_unknown")
    try:
        value = float(seconds)
    except (TypeError, ValueError, OverflowError):
        return tr(language, "device_unknown")
    return f"{value:+.1f}{tr(language, 'unit_seconds')}"


def phase_line(monitor: Monitor, phase: str) -> str:
    """Render one localized phase line."""

    lang = monitor.language
    if not monitor.phase_configured(phase):
        return tr(lang, "phase_unconfigured", phase=phase)
    snap = phase_service_snapshot(monitor, phase)
    phase = monitor.phase_label(phase)
    connectivity = str(snap["connectivity"])
    if connectivity == "offline":
        return tr(lang, "phase_offline", phase=phase)
    if snap["voltage"] is None:
        return f"🟡 {phase}: {tr(lang, 'phase_no_data')}"
    voltage = float(snap["voltage"])
    if connectivity == "starting":
        return tr(
            lang,
            "phase_cached",
            phase=phase,
            voltage=voltage,
            unit=tr(lang, "unit_voltage"),
        )
    if snap["sample_is_stale"]:
        return f"🟡 {phase}: {tr(lang, 'reading_stale')}"
    if connectivity == "recovering":
        return tr(lang, "phase_recovering", phase=phase, voltage=voltage)
    warning = voltage <= monitor.warning_low or voltage >= monitor.warning_high
    critical = (
        voltage <= monitor.critical_low or voltage >= monitor.critical_high
    )
    icon = "🔴" if critical else "🟡" if warning else "🟢"
    return f"{icon} {phase}: {voltage:.1f} {tr(lang, 'unit_voltage')}"


def voltage_event_title(monitor: Monitor, kind: str, voltage: float) -> str:
    """Describe the measured level instead of assuming full recovery."""

    if kind != "recovered":
        return tr(monitor.language, f"event_{kind}")
    if not math.isfinite(voltage):
        key = "event_recovered_unknown"
    elif voltage <= monitor.critical_low:
        key = "event_recovered_critical_low"
    elif voltage >= monitor.critical_high:
        key = "event_recovered_critical_high"
    elif voltage <= monitor.warning_low:
        key = "event_recovered_warning_low"
    elif voltage >= monitor.warning_high:
        key = "event_recovered_warning_high"
    else:
        key = "event_recovered"
    return tr(monitor.language, key)


def voltage_event_lines(monitor: Monitor) -> list[str]:
    """Render the latest localized voltage transition."""

    event = monitor.last_voltage_event
    if event is None or not monitor.phase_configured(event[4]):
        return []
    kind, voltage, frequency, happened_at, phase = event
    last_success = monitor.state.snapshot().get("last_success")
    if (
        kind == "recovered"
        and last_success is not None
        and float(last_success) - happened_at >= 1800
    ):
        return []
    title = voltage_event_title(monitor, kind, voltage)
    if phase != "L1":
        icon, _, rest = title.partition(" ")
        title = f"{icon} {phase}: {rest}"
    zone = ZoneInfo(monitor.cfg.timezone)
    when = datetime.fromtimestamp(happened_at, zone).strftime("%H:%M")
    unit_v = tr(monitor.language, "unit_voltage")
    unit_f = tr(monitor.language, "unit_frequency")
    return [
        f"{title} · {when}",
        f"{voltage:.1f} {unit_v} · {frequency:.2f} {unit_f}",
        "",
    ]


def voltage_episode_summary_lines(monitor: Monitor) -> list[str]:
    """Render a finalized voltage episode summary, if one exists."""

    data = monitor.voltage_episode_summary()
    if not data:
        return []
    lang = monitor.language
    lines = [
        "",
        tr(lang, "episode_title"),
        tr(lang, "episode_period", **data),
        tr(lang, "episode_stats", **data),
        tr(lang, "episode_transitions", count=data["transitions"]),
        tr(lang, "episode_abnormal", duration=data["abnormal"]),
    ]
    if data["starts_on_recovery"]:
        lines.append(tr(lang, "episode_recovery_scope"))
    return lines


def instability_lines(monitor: Monitor) -> list[str]:
    """Render a compact instability indicator when its threshold is reached."""

    if not monitor.instability_enabled:
        return []
    snap = monitor.state.snapshot()
    sample_at = float(snap.get("last_success") or 0)
    event_at = (
        float(monitor.last_voltage_event[3])
        if monitor.last_voltage_event
        else 0
    )
    now = max(sample_at, event_at) or time.time()
    count = monitor.instability_transition_count(now)
    if count < 4:
        return []
    return ["", tr(monitor.language, "unstable", count=count)]


def multiphase_status_text(
    monitor: Monitor, include_event_context: bool = True
) -> str:
    """Render a coherent status for the selected voltage phases."""

    with monitor.config_lock:
        return render_voltage_status(monitor, include_event_context)


def recovery_banner_lines(monitor: Monitor) -> list[str]:
    """Show one confirmed outage restoration only while it is recent."""

    recovered_at = monitor.last_recovery_at
    duration = monitor.last_recovery_duration
    if duration is None or recovered_at is None:
        return []
    if not 0 <= time.time() - recovered_at < 30 * 60:
        return []
    return [
        tr(
            monitor.language,
            "power_recovered",
            duration=duration_text(duration, monitor.language),
        )
    ]


def channel_status_text(monitor: Monitor) -> str:
    """Preserve the standard status unless a verified YASNO card is enabled."""

    original = multiphase_status_text(monitor)
    cfg = monitor.cfg
    if not cfg.telegram_yasno_status_enabled:
        return original
    path = cfg.yasno_trusted_cache_file
    if not path:
        return original
    group = cfg.yasno_status_group
    return append_yasno_forecast(original, path, group, monitor.language)


def render_voltage_status(
    monitor: Monitor, include_event_context: bool
) -> str:
    """Render voltage and primary history under the configuration lock."""

    lang = monitor.language
    l1 = phase_service_snapshot(monitor, "L1")
    connectivity = str(l1["connectivity"])
    if l1["sample_is_stale"] and connectivity in {"online", "recovering"}:
        connectivity = "stale"
    show_event = include_event_context and connectivity == "online"
    lines = voltage_event_lines(monitor) if show_event else []
    lines.extend(
        [tr(lang, "network_title", phases=monitor.phase_labels()), ""]
    )
    lines.append(tr(lang, "status_" + connectivity))
    lines.extend(phase_line(monitor, p) for p in monitor.active_phases())
    frequency = l1["live_frequency"]
    if connectivity == "online" and frequency is not None:
        lines.append(tr(lang, "status_frequency", value=float(frequency)))
    if l1["voltage"] is None:
        notice = tr(lang, "no_measurements", phase=monitor.phase_label("L1"))
        return "\n".join(lines + ["", notice])
    ts = float(l1["last_success"] or time.time())
    lines.extend(primary_day_lines(monitor, time.time()))
    if connectivity == "online":
        lines.extend(recovery_banner_lines(monitor))
    lines.extend(instability_lines(monitor))
    if include_event_context:
        lines.extend(voltage_episode_summary_lines(monitor))
    lines.append(
        tr(
            lang,
            "last_l1",
            phase=monitor.phase_label("L1"),
            stamp=format_time(ts, monitor.cfg),
        )
    )
    return "\n".join(lines)


def primary_day_lines(monitor: Monitor, ts: float) -> list[str]:
    """Render primary history using its stable L1 database identifier."""

    stats = monitor.storage.day_stats(ts, "L1")
    return [
        "",
        tr(
            monitor.language,
            "l1_today",
            phase=monitor.phase_label("L1"),
            minimum=fmt(stats["min"]),
            maximum=fmt(stats["max"]),
            average=fmt(stats["avg"]),
        ),
    ]


def report_period_line(
    language: str, key: str, since: float, now: float, timezone: str
) -> str:
    """Label the actual local observation interval without extrapolating."""

    zone = ZoneInfo(timezone)
    start = datetime.fromtimestamp(since, zone).strftime("%d.%m.%Y %H:%M")
    end = datetime.fromtimestamp(now, zone).strftime("%d.%m.%Y %H:%M")
    return tr(language, key, start=start, end=end, zone=timezone)


def daily_phase_report_line(
    monitor: Monitor, phase: str, since: float, now: float
) -> tuple[str, bool]:
    """Format only actual local-day phase samples and connection losses."""

    data = phase_stats(monitor.cfg.database_path, phase, since, until=now)
    outages = monitor.storage.outage_stats(now, phase)
    line = tr(
        monitor.language,
        "summary_phase",
        phase=monitor.phase_label(phase),
        minimum=fmt(data["min"]),
        maximum=fmt(data["max"]),
        average=fmt(data["avg"]),
        samples=data["count"],
        count=outages["count"],
        duration=duration_text(float(outages["duration"]), monitor.language),
    )
    return line, bool(outages["count"])


def weekly_measurement_line(
    monitor: Monitor, phase: str, data: dict[str, float | int | None]
) -> str:
    """Format actual voltage samples without claiming unknown periods."""

    return tr(
        monitor.language,
        "weekly_phase",
        phase=monitor.phase_label(phase),
        minimum=fmt(data["min"]),
        maximum=fmt(data["max"]),
        average=fmt(data["avg"]),
        count=data["count"],
    )


def weekly_phase_lines(
    monitor: Monitor, phase: str, since: float, now: float
) -> list[str]:
    """Render seven-day quality with measured and unknown time separate."""

    data = weekly_quality_stats(
        monitor.cfg.database_path,
        phase,
        since,
        now,
        monitor.warning_low,
        monitor.warning_high,
    )
    outages = weekly_connection_stats(
        monitor.cfg.database_path, phase, since, now
    )
    lang = monitor.language
    return [
        weekly_measurement_line(monitor, phase, data),
        tr(
            lang,
            "weekly_coverage",
            observed=duration_text(data["observed"], lang),
            unknown=duration_text(data["unknown"], lang),
        ),
        tr(
            lang,
            "weekly_threshold",
            below=duration_text(data["below"], lang),
            above=duration_text(data["above"], lang),
        ),
        tr(
            lang,
            "weekly_connection",
            count=outages["count"],
            duration=duration_text(outages["duration"], lang),
        ),
    ]


def voltage_timeline_events(
    monitor: Monitor, since: float, now: float
) -> list[tuple[float, str]]:
    """Read retained state changes without inventing missing history."""

    raw = monitor.storage.get_meta("voltage_transition_history")
    try:
        events = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        return []
    if not isinstance(events, list):
        return []
    rows: list[tuple[float, str]] = []
    for item in events[-48:]:
        if not isinstance(item, dict):
            continue
        state, phase = item.get("state"), item.get("phase")
        if state not in {"low", "high", "normal"}:
            continue
        if phase not in monitor.active_phases():
            continue
        try:
            stamp = float(item["at"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if not since <= stamp <= now:
            continue
        stamp_text = format_stamp(stamp, monitor.cfg.timezone)
        label = tr(monitor.language, "events_state_" + state)
        message = tr(
            monitor.language,
            "events_warning",
            phase=monitor.phase_label(phase),
            state=label,
            time=stamp_text,
        )
        rows.append((stamp, message))
    return rows


def connectivity_timeline_events(
    monitor: Monitor, since: float, now: float
) -> list[tuple[float, str]]:
    """Read confirmed Shelly connectivity loss and recovery records."""

    rows: list[tuple[float, str]] = []
    for phase in monitor.active_phases():
        try:
            outages = outage_history(monitor.cfg.database_path, phase, 24)
        except (OSError, sqlite3.Error):
            continue
        for start, end in outages:
            label = monitor.phase_label(phase)
            if since <= start <= now:
                rows.append(
                    (
                        start,
                        tr(
                            monitor.language,
                            "events_connection",
                            phase=label,
                            time=format_stamp(start, monitor.cfg.timezone),
                        ),
                    )
                )
            if end is not None and since <= end <= now:
                rows.append(
                    (
                        end,
                        tr(
                            monitor.language,
                            "events_reconnected",
                            phase=label,
                            time=format_stamp(end, monitor.cfg.timezone),
                        ),
                    )
                )
    return rows
