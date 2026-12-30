"""Append a source-labelled YASNO forecast to standard Telegram status text."""

from __future__ import annotations

from datetime import datetime, timezone

from telegram_schedule_periods import format_schedule_rows
from telegram_widget_data import MAX_KEPT_FORECAST_AGE
from yasno_cache import read_dtek_plan, read_verified_cache
from yasno_schedule import (
    KYIV,
    MAX_CAPTURE_AGE_S,
    YasnoEmergency,
    clock_for_slot,
    emergency_text,
    parse_provider_state,
)

MESSAGES = {
    "uk": (
        "група",
        "Планові відключення",
        "Можливі відключення",
        "Не заплановано відключень",
        "Графік недоступний або застарів",
        "Прогноз, а не показання електроживлення",
        "Графік застарів, перевірено",
    ),
    "ru": (
        "группа",
        "Плановые отключения",
        "Возможные отключения",
        "Плановых отключений нет",
        "График недоступен или устарел",
        "Прогноз, а не измерение электроснабжения",
        "График устарел, проверено",
    ),
    "en": (
        "group",
        "Planned outages",
        "Possible outages",
        "No planned outages",
        "Schedule unavailable or expired",
        "Forecast, not measured mains power",
        "Old schedule, checked",
    ),
}


def time_windows(bars: str, marker: str) -> list[str]:
    """Convert exact half-hour markers into time windows."""

    result = []
    begin = None
    for index in range(len(bars) + 1):
        matched = index < len(bars) and bars[index] == marker
        if matched and begin is None:
            begin = index
        elif not matched and begin is not None:
            result.append(f"{clock_for_slot(begin)}–{clock_for_slot(index)}")
            begin = None
    return result


def join_windows(values: list[str]) -> str:
    """Bound the number of ranges in a Telegram status message."""

    listed = ", ".join(values[:6])
    overflow = len(values) - 6
    return f"{listed} (+{overflow})" if overflow > 0 else listed


def forecast_section(
    group: str,
    bars: str,
    language: str,
    source: str = "YASNO · ДТЕК Київ",
) -> str:
    """Render chronological off/on windows with durations and source label."""

    words = MESSAGES.get(language, MESSAGES["uk"])
    certain = time_windows(bars, "X")
    possible = time_windows(bars, "?")
    lines = [f"🗓 {source} | {words[0]} {group}"]
    if certain:
        lines.append(f"🪫 {words[1]}:")
    if possible:
        lines.append(f"⚠️ {words[2]}:")
    if not certain and not possible:
        lines.append(f"ℹ️ {words[3]}")
    intervals = format_schedule_rows(bars, language)
    lines.extend(intervals[:8])
    if len(intervals) > 8:
        lines.append(f"… (+{len(intervals) - 8})")
    lines.append(f"ℹ️ {words[5]}")
    return "\n".join(lines)


def provider_section(
    path: str, group: str, language: str, now: datetime
) -> str:
    """Show the YASNO plan, or DTEK slots when YASNO has none for today."""

    words = MESSAGES.get(language, MESSAGES["uk"])
    try:
        payload, timestamp = read_verified_cache(path)
        result = parse_provider_state(payload, group, now, timestamp)
    except (ValueError, OSError, KeyError, TypeError):
        result = None
    if result is not None and not isinstance(result, YasnoEmergency):
        return forecast_section(result.group, result.bars, language)
    plan = read_dtek_plan(path, group, now, max_age_s=MAX_KEPT_FORECAST_AGE)
    lines = []
    if result is not None:
        lines.append(f"⚠️ YASNO · {emergency_text(language)}")
    if plan is not None:
        if now.timestamp() - plan.retrieved_at > MAX_CAPTURE_AGE_S:
            checked = datetime.fromtimestamp(plan.retrieved_at, KYIV)
            lines.append(f"⚠️ {words[6]} {checked:%d.%m %H:%M}")
        source = f"ДТЕК Київ · {plan.source}"
        lines.append(forecast_section(group, plan.bars, language, source))
    elif result is not None:
        lines.append(f"ℹ️ {words[5]}")
    else:
        lines.append(f"🗓 YASNO: {words[4]}")
    return "\n".join(lines)


def append_yasno_forecast(
    status: str,
    path: str,
    group: str,
    language: str,
    now: datetime | None = None,
) -> str:
    """Use only a verified local cache, never any Telegram or HTTP calls."""

    clock = now or datetime.now(timezone.utc)
    section = provider_section(path, group, language, clock)
    combined = status + "\n\n" + section
    # Telegram limits text to 4096 characters. UTF-16 is conservative.
    if len(combined.encode("utf-16-le")) // 2 > 4096:
        return status
    return combined
