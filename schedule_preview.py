"""Prepare measurements and the outage schedule for the picture card.

The functions read the saved schedule of YASNO, DTEK or the unofficial
copy and combine it with the current measurements. The result is used by
the picture card, by its preview and by the short text version.
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from app_config import Config
from message_text import format_time, phase_line
from outage_data_ua import read_snapshot
from telegram_i18n import tr
from telegram_widget_data import (
    MAX_KEPT_FORECAST_AGE,
    slots_from_community,
    widget_public_data,
)
from telegram_widget_fallback import widget_fallback_text
from yasno_cache import read_dtek_plan
from yasno_cache import read_verified_cache as read_yasno_verified_cache
from yasno_schedule import YasnoEmergency, tomorrow_bars
from yasno_schedule import parse_provider_state as parse_yasno_schedule
from yasno_schedule import read_cached as read_yasno_cache

if TYPE_CHECKING:
    from app import Monitor


def same_day_emergency_history(
    data: dict, group: str, fetched_at: datetime, now: datetime
) -> bool:
    """Use a once-valid notice only to suppress conflicting fallback plans."""
    if fetched_at > now:
        return False
    try:
        previous = parse_yasno_schedule(data, group, fetched_at, fetched_at)
    except (ValueError, TypeError, KeyError):
        return False
    current_day = now.astimezone(ZoneInfo("Europe/Kyiv")).date().isoformat()
    return isinstance(previous, YasnoEmergency) and previous.day == current_day


def cached_dtek_plan_args(path: str, group: str, now: datetime) -> dict:
    """Return DTEK slots for days when YASNO itself publishes none.

    The slots may be old. Their check time goes with them, so that the
    card can mark them.
    """

    plan = read_dtek_plan(path, group, now, max_age_s=MAX_KEPT_FORECAST_AGE)
    if plan is None:
        return {}
    return {
        "group": plan.group,
        "bars": plan.bars,
        "day": plan.day,
        "forecast_updated": plan.retrieved_at,
        "forecast_source": "community",
    }


def cached_yasno_preview_args(
    cfg: Config, now: float | None = None
) -> dict | None:
    """Read local YASNO; a truthy no-plan result inhibits unsafe fallback."""

    trusted = cfg.yasno_trusted_cache_file
    path = trusted or cfg.yasno_cache_file
    group = cfg.yasno_group
    if not path or not group:
        return None
    try:
        reader = read_yasno_verified_cache if trusted else read_yasno_cache
        data, fetched_at = reader(path)
        clock = time.time() if now is None else now
        current = datetime.fromtimestamp(clock, ZoneInfo("UTC"))
    except (ValueError, OSError, KeyError, TypeError):
        return None
    try:
        result = parse_yasno_schedule(data, group, current, fetched_at)
    except (ValueError, OSError, KeyError, TypeError):
        plan = cached_dtek_plan_args(path, group, current)
        if plan:
            return plan
        if trusted and same_day_emergency_history(
            data, group, fetched_at, current
        ):
            # Retain neither obsolete notice nor bars; block fallback only.
            return {"group": group, "forecast_source": "yasno"}
        return None
    return yasno_result_args(result, path, group, current)


def emergency_shutdowns(cfg: Config, now: float | None = None) -> bool | None:
    """Return whether YASNO reports emergency shutdowns for the group.

    None means that this is not known: the saved answer is old, or YASNO
    has not published anything for today. The end of the shutdowns counts
    only when YASNO itself publishes a schedule again.
    """

    forecast = cached_yasno_preview_args(cfg, now) or {}
    if "forecast_notice" in forecast:
        return True
    if forecast.get("forecast_source") == "yasno" and "bars" in forecast:
        return False
    return None


def cached_tomorrow_bars(cfg: Config, source: str, now: datetime) -> str:
    """Return the saved plan for tomorrow, or "" when there is none yet.

    `source` names who published the plan for today. Tomorrow is taken
    from the same place, so that two plans are never mixed.
    """

    trusted = cfg.yasno_trusted_cache_file
    path, group = trusted or cfg.yasno_cache_file, cfg.yasno_group
    if source == "community":
        plan = read_dtek_plan(path, group, now, days_ahead=1)
        return plan.bars if plan else ""
    try:
        reader = read_yasno_verified_cache if trusted else read_yasno_cache
        data, fetched_at = reader(path)
        return tomorrow_bars(data, group, now, fetched_at) or ""
    except (ValueError, OSError, KeyError, TypeError):
        return ""


def yasno_result_args(
    result: object, path: str, group: str, current: datetime
) -> dict:
    """Turn a parsed YASNO answer into arguments for the card state."""

    args = {
        "group": result.group,
        "day": result.day,
        "forecast_updated": result.retrieved_at,
        "forecast_source": "yasno",
    }
    if isinstance(result, YasnoEmergency):
        # The schedule stays visible; the emergency is a separate mark.
        args["forecast_notice"] = "emergency"
        args.update(cached_dtek_plan_args(path, group, current))
    else:
        args["bars"] = result.bars
    return args


def cached_community_preview_args(
    cfg: Config, now: float | None = None
) -> dict:
    """Use an independently labelled community cache only if valid."""

    path = cfg.community_outage_cache_file
    region = cfg.community_outage_region
    group = cfg.community_outage_group
    if not path or not region or not group:
        return {}
    try:
        cache = read_snapshot(path)
        clock = time.time() if now is None else now
        bars, day, updated = slots_from_community(
            cache,
            region,
            group,
            now=datetime.fromtimestamp(clock, ZoneInfo("UTC")),
        )
        return {
            "group": group,
            "bars": bars,
            "day": day,
            "forecast_updated": updated,
        }
    except (ValueError, OSError, KeyError, TypeError):
        return {}


def private_widget_preview_text(monitor: Monitor) -> str:
    """Compose one private caption from fresh Shelly and safe forecasts."""

    with monitor.config_lock:
        reading = monitor.state.snapshot()
        language = monitor.language
        phases = None
        if monitor.meter_type == "pro3em":
            phases = {
                phase: monitor.phase_states[phase].snapshot()
                for phase in ("L2", "L3")
            }
    clock = time.time()
    forecast = cached_yasno_preview_args(
        monitor.cfg, clock
    ) or cached_community_preview_args(monitor.cfg, clock)
    return widget_fallback_text(
        widget_public_data(
            reading, language=language, phases=phases, now=clock, **forecast
        )
    )


def private_graphic_preview_state(monitor: Monitor) -> str:
    """Create private read-only meter state and fresh verified YASNO data."""

    with monitor.config_lock:
        snapshot = monitor.state.snapshot()
        phases = {
            phase: monitor.phase_states[phase].snapshot()
            for phase in monitor.active_phases()
            if phase != "L1"
        }
        language = monitor.language
        max_age = monitor.cfg.stale_after
        limits = (
            monitor.critical_low,
            monitor.warning_low,
            monitor.warning_high,
            monitor.critical_high,
        )
    clock = time.time()
    forecast = cached_yasno_preview_args(monitor.cfg, clock) or {}
    return widget_public_data(
        snapshot,
        language=language,
        phases=phases or None,
        max_sample_age=max_age,
        voltage_limits=limits,
        now=clock,
        **forecast,
    )


def compact_preview_text(monitor: Monitor) -> str:
    """Show fresh measurements or explicit unknown status privately."""

    with monitor.config_lock:
        lang = monitor.language
        snap = monitor.state.snapshot()
        connection = str(snap["connectivity"])
        if connection not in {"online", "offline", "starting", "recovering"}:
            connection = "starting"
        lines = [
            tr(lang, "compact_preview_title", phases=monitor.phase_labels()),
            "",
            tr(lang, "status_" + connection),
        ]
        lines.extend(phase_line(monitor, p) for p in monitor.active_phases())
        frequency = snap.get("frequency")
        if connection == "online" and frequency is not None:
            lines.append(tr(lang, "status_frequency", value=float(frequency)))
        stamp = snap.get("last_success")
        if stamp is not None:
            lines.append(
                tr(
                    lang,
                    "last_l1",
                    phase=monitor.phase_label("L1"),
                    stamp=format_time(float(stamp), monitor.cfg),
                )
            )
        else:
            lines.append(
                tr(lang, "no_measurements", phase=monitor.phase_label("L1"))
            )
        lines.append(tr(lang, "compact_preview_note"))
        return "\n".join(lines)
