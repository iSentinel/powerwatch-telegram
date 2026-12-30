"""Smooth, font-based Design Polish v5 cards for Shelly and YASNO."""

from __future__ import annotations

import math
import os
import time
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from telegram_card_png import (
    HEIGHT,
    KYIV,
    WIDTH,
    current_measurement,
    valid_forecast,
)
from telegram_schedule_periods import duration_label, schedule_periods
from telegram_widget_data import (
    forecast_is_old,
    numeric,
    valid_emergency_notice,
)

SCALE = 2
# Telegram shrinks the 960 px wide card about 2.5 times on a phone.
# Text below this size becomes too small to read there.
SMALL_TEXT = 24
BACKGROUND = "#0B1422"
PANEL = "#14243A"
PANEL_LIGHT = "#1B304B"
TEXT = "#F3F7FF"
MUTED = "#A6B9D0"
GREEN = "#3DD5A1"
RED = "#FF7786"
AMBER = "#F3BE69"
BLUE = "#83BBF7"
SLOT_COLORS = {"O": GREEN, "X": RED, "?": AMBER}
PAST_COLORS = {"O": "#22584B", "X": "#654354", "?": "#685540"}
# Where the slanted lines of an outage start inside a half-hour tile.
HATCH_SHIFTS = {"X": (3, 15, 27, 39, 51), "?": (9, 44)}
STATE_COLORS = {
    "online": GREEN,
    "offline": RED,
    "stale": AMBER,
    "unknown": AMBER,
    "partial": AMBER,
}
QUALITY_COLORS = {
    "normal": GREEN,
    "low": AMBER,
    "high": AMBER,
    "critical_low": RED,
    "critical_high": RED,
    "unknown": MUTED,
}
CARD_TEXT = {
    "uk": {
        "title": "Електромережа",
        "meter": "Датчик напруги",
        "voltage": "ПОТОЧНА НАПРУГА",
        "online": "НА ЗВ'ЯЗКУ",
        "offline": "НЕМАЄ ЗВ'ЯЗКУ",
        "stale": "ЗАСТАРІЛІ ДАНІ",
        "unknown": "НЕМАЄ ДАНИХ",
        "partial": "ЧАСТКОВІ ДАНІ",
        "since": "з {time}",
        "normal": "Напруга в нормі",
        "low": "Знижена напруга",
        "high": "Підвищена напруга",
        "critical_low": "Критично низька",
        "critical_high": "Критично висока",
        "quality_unknown": "Пороги недоступні",
        "unavailable": "Напруга недоступна",
        "frequency": "ЧАСТОТА",
        "volts": "В",
        "hertz": "Гц",
        "measured": "Виміряно",
        "forecast": "Графік відключень",
        "source": "YASNO · ДТЕК Київ",
        "source_dtek": "ДТЕК Київ · неофіційна копія",
        "group": "Група {group}",
        "no_forecast": "Графік тимчасово недоступний",
        "emergency": "Аварійні відключення",
        "emergency_detail": "Плановий графік не діє",
        "checked": "Лише прогноз YASNO · перевірено {time}",
        "checked_dtek": "Лише прогноз · перевірено {time}",
        "checked_old": "Графік застарів · перевірено {time}",
        "emergency_plan": (
            "YASNO: аварійні відключення, графік може не діяти"
        ),
        "O": "Є світло",
        "X": "Відключення",
        "?": "Можливо",
        "phase_normal": "В нормі",
        "phase_low": "Знижена",
        "phase_high": "Підвищена",
        "extra": (
            "ЩЕ {count} ІНТЕРВАЛ",
            "ЩЕ {count} ІНТЕРВАЛИ",
            "ЩЕ {count} ІНТЕРВАЛІВ",
        ),
    },
    "ru": {
        "title": "Электросеть",
        "meter": "Датчик напряжения",
        "voltage": "ТЕКУЩЕЕ НАПРЯЖЕНИЕ",
        "online": "НА СВЯЗИ",
        "offline": "НЕТ СВЯЗИ",
        "stale": "ДАННЫЕ УСТАРЕЛИ",
        "unknown": "НЕТ ДАННЫХ",
        "partial": "ЧАСТИЧНЫЕ ДАННЫЕ",
        "since": "с {time}",
        "normal": "Напряжение в норме",
        "low": "Пониженное напряжение",
        "high": "Повышенное напряжение",
        "critical_low": "Критически низкое",
        "critical_high": "Критически высокое",
        "quality_unknown": "Пороги недоступны",
        "unavailable": "Напряжение недоступно",
        "frequency": "ЧАСТОТА",
        "volts": "В",
        "hertz": "Гц",
        "measured": "Измерено",
        "forecast": "График отключений",
        "source": "YASNO · ДТЭК Киев",
        "source_dtek": "ДТЭК Киев · неофициальная копия",
        "group": "Группа {group}",
        "no_forecast": "График временно недоступен",
        "emergency": "Аварийные отключения",
        "emergency_detail": "Плановый график не действует",
        "checked": "Только прогноз YASNO · проверено {time}",
        "checked_dtek": "Только прогноз · проверено {time}",
        "checked_old": "График устарел · проверено {time}",
        "emergency_plan": (
            "YASNO: аварийные отключения, график может не действовать"
        ),
        "O": "Есть свет",
        "X": "Отключение",
        "?": "Возможно",
        "phase_normal": "В норме",
        "phase_low": "Пониженное",
        "phase_high": "Повышенное",
        "extra": (
            "ЕЩЁ {count} ИНТЕРВАЛ",
            "ЕЩЁ {count} ИНТЕРВАЛА",
            "ЕЩЁ {count} ИНТЕРВАЛОВ",
        ),
    },
    "en": {
        "title": "Power monitor",
        "meter": "Voltage sensor",
        "voltage": "LIVE VOLTAGE",
        "online": "CONNECTED",
        "offline": "OFFLINE",
        "stale": "STALE DATA",
        "unknown": "NO DATA",
        "partial": "PARTIAL DATA",
        "since": "since {time}",
        "normal": "Voltage in range",
        "low": "Low voltage",
        "high": "High voltage",
        "critical_low": "Critically low",
        "critical_high": "Critically high",
        "quality_unknown": "Thresholds unavailable",
        "unavailable": "Voltage unavailable",
        "frequency": "FREQUENCY",
        "volts": "V",
        "hertz": "Hz",
        "measured": "Measured",
        "forecast": "Outage schedule",
        "source": "YASNO · DTEK Kyiv",
        "source_dtek": "DTEK Kyiv · unofficial copy",
        "group": "Group {group}",
        "no_forecast": "Schedule temporarily unavailable",
        "emergency": "Emergency shutdowns",
        "emergency_detail": "Planned schedule suspended",
        "checked": "YASNO forecast only · checked {time}",
        "checked_dtek": "Forecast only · checked {time}",
        "checked_old": "Old schedule · checked {time}",
        "emergency_plan": (
            "YASNO: emergency shutdowns, schedule may not apply"
        ),
        "O": "Power scheduled",
        "X": "Scheduled off",
        "?": "Possible outage",
        "phase_normal": "In range",
        "phase_low": "Low",
        "phase_high": "High",
        "phase_quality_unknown": "No thresholds",
        "extra": ("{count} MORE PERIOD", "{count} MORE PERIODS"),
    },
}
FONT_FILES = {
    "regular": "opentype/inter/Inter-Regular.otf",
    "medium": "opentype/inter/Inter-Medium.otf",
    "semibold": "opentype/inter/Inter-SemiBold.otf",
}


def plural_form(count: int, forms: tuple[str, ...]) -> str:
    """Pick the word form that matches a number.

    Two forms are the English pair (one, many). Three forms follow the
    Ukrainian and Russian rule: 1 interval, 2-4 intervals, 5+ intervals,
    decided by the last digits (21 goes with 1, 12 goes with 5+).
    """

    if len(forms) == 2:
        return forms[0] if count == 1 else forms[1]
    if count % 10 == 1 and count % 100 != 11:
        return forms[0]
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return forms[1]
    return forms[2]


@lru_cache(maxsize=96)
def font(root: str, weight: str, size: int):
    """Load the Docker-provided Inter face using FreeType."""

    path = Path(root, FONT_FILES[weight])
    if not path.is_file():
        raise ValueError("V5_FONT_MISSING")
    return ImageFont.truetype(str(path), size * SCALE)


class Painter:
    """Paint vector glyphs at 2x and downsample the whole card."""

    def __init__(self, language: str = "uk"):
        """Keep rendering independent of the network and filesystem state."""

        self.language = language
        self.labels = CARD_TEXT[language]
        self.image = Image.new(
            "RGB", (WIDTH * SCALE, HEIGHT * SCALE), BACKGROUND
        )
        self.draw = ImageDraw.Draw(self.image)
        self.font_root = os.getenv("TELEGRAM_V5_FONT_ROOT", "/usr/share/fonts")

    def rect(self, box, color, radius=0, border=None, stroke=1):
        """Draw one smooth rounded rectangle in logical pixels."""

        scaled = tuple(round(v * SCALE) for v in box)
        self.draw.rounded_rectangle(
            scaled,
            radius=radius * SCALE,
            fill=color,
            outline=border,
            width=stroke * SCALE,
        )

    def text(self, x, y, value, size, color=TEXT, weight="regular"):
        """Draw actual Unicode glyphs, not bitmap font tiles."""

        face = font(self.font_root, weight, size)
        self.draw.text(
            (x * SCALE, y * SCALE),
            value,
            font=face,
            fill=color,
            anchor="lt",
        )

    def line(self, start, end, color, stroke=3):
        """Draw one straight line in logical pixels."""

        points = [(x * SCALE, y * SCALE) for x, y in (start, end)]
        self.draw.line(points, fill=color, width=stroke * SCALE)

    def measure(self, value, size, weight="regular"):
        """Report the final-resolution width of the rendered text."""

        face = font(self.font_root, weight, size)
        return self.draw.textlength(value, font=face) / SCALE

    def save(self, path):
        """Write a reproducible 960x800 RGB image with smooth text."""

        reduced = self.image.resize(
            (WIDTH, HEIGHT), resample=Image.Resampling.LANCZOS
        )
        reduced.save(path, "PNG", optimize=True)


def voltage_quality(voltage: float, limits: object) -> str:
    """Classify only with valid thresholds supplied by the running bot."""

    if not isinstance(limits, (list, tuple)) or len(limits) != 4:
        return "unknown"
    values = [numeric(value, 0, 500) for value in limits]
    if any(value is None for value in values) or values != sorted(values):
        return "unknown"
    critical_low, warning_low, warning_high, critical_high = values
    if voltage <= critical_low:
        return "critical_low"
    if voltage >= critical_high:
        return "critical_high"
    if voltage <= warning_low:
        return "low"
    if voltage >= warning_high:
        return "high"
    return "normal"


def phase_measurements(state: dict, now: float) -> dict:
    """Validate each phase independently before rendering any value."""

    secondary = state.get("p")
    phases = {"L": state}
    if isinstance(secondary, dict) and set(secondary) == {"L2", "L3"}:
        phases = {"L1": state, **secondary}
    result = {}
    for phase, source in phases.items():
        source = source if isinstance(source, dict) else {}
        data = current_measurement(source, now)
        if data["status"] == "online":
            data["quality"] = voltage_quality(
                data["voltage"], state.get("limits")
            )
        if data["status"] in ("online", "offline"):
            data["since"] = numeric(source.get("c"), 1, now + 2)
        result[phase] = data
    return result


def shared_since(phases: dict) -> float | None:
    """Return when all phases entered their shared state, if it is known.

    Several phases share a state from the moment the last of them
    entered it. One unknown start makes the shared start unknown.
    """

    moments = [result.get("since") for result in phases.values()]
    return None if None in moments else max(moments)


def since_text(painter: Painter, since: float, now: float) -> str:
    """Say when a state began: the time, and the date if it was not today."""

    began = datetime.fromtimestamp(since, KYIV)
    today = datetime.fromtimestamp(now, KYIV).date()
    form = "%H:%M" if began.date() == today else "%d.%m %H:%M"
    return painter.labels["since"].format(time=began.strftime(form))


def status_pill(painter: Painter, status: str, since: str = "") -> None:
    """Show the connection state in a pill as wide as its text.

    When the start of the state is known, it follows the state name.
    """

    label = f"{painter.labels[status]}  {since}".rstrip()
    color = STATE_COLORS[status]
    left = 834 - painter.measure(label, SMALL_TEXT, "semibold")
    painter.rect((left, 34, 899, 82), PANEL_LIGHT, 17)
    painter.rect((left + 16, 50, left + 32, 66), color, 8)
    painter.text(left + 45, 46, label, SMALL_TEXT, color, "semibold")


def header(painter: Painter, phases: dict, now: float) -> None:
    """Show meter connectivity separately from electrical severity."""

    painter.rect((34, 16, 926, 100), PANEL, 24)
    painter.text(63, 28, painter.labels["title"], 34, TEXT, "semibold")
    painter.text(64, 66, painter.labels["meter"], SMALL_TEXT, MUTED)
    statuses = {result["status"] for result in phases.values()}
    status = next(iter(statuses)) if len(statuses) == 1 else "partial"
    since = shared_since(phases) if len(statuses) == 1 else None
    status_pill(
        painter, status, since_text(painter, since, now) if since else ""
    )


def quality_label(
    painter: Painter, result: dict, short: bool = False
) -> tuple[str, str]:
    """Provide both a severity label and color for a fresh measurement.

    The short wording is for the narrow phase tiles, where the voltage
    stands right above the label.
    """

    quality = result["quality"]
    key = "quality_unknown" if quality == "unknown" else quality
    label = painter.labels[key]
    if short:
        label = painter.labels.get("phase_" + key, label)
    return label, QUALITY_COLORS[quality]


def frequency_text(painter: Painter, result: dict) -> str:
    """Format known meter frequency using the selected language's units."""

    hz = result.get("frequency")
    return f"{hz:.2f} {painter.labels['hertz']}" if hz is not None else "—"


def live_measurement(painter: Painter, result: dict) -> None:
    """Show one large voltage and explicit measured severity."""

    labels = painter.labels
    painter.rect((34, 112, 926, 300), PANEL, 26)
    painter.text(63, 132, labels["voltage"], SMALL_TEXT, MUTED, "medium")
    status = result["status"]
    if status != "online":
        painter.text(63, 186, labels["unavailable"], 43, TEXT, "semibold")
        color = STATE_COLORS[status]
        painter.text(64, 250, labels[status], SMALL_TEXT, color)
        return
    label, color = quality_label(painter, result)
    volts = f"{result['voltage']:.1f}"
    painter.text(62, 166, volts, 85, color, "semibold")
    x = 75 + painter.measure(volts, 85, "semibold")
    painter.text(x, 197, labels["volts"], 35, color, "medium")
    painter.text(64, 258, label, 25, color, "semibold")
    painter.text(650, 140, labels["frequency"], SMALL_TEXT, MUTED, "medium")
    painter.text(
        650, 182, frequency_text(painter, result), 32, TEXT, "semibold"
    )
    local = datetime.fromtimestamp(result["time"], KYIV)
    when = f"{labels['measured']} {local:%H:%M}"
    painter.text(650, 248, when, SMALL_TEXT, MUTED)


def phase_column(painter: Painter, phase: str, result: dict, x: int) -> None:
    """Show one phase with its independent voltage and severity."""

    painter.rect((x, 112, x + 288, 300), PANEL_LIGHT, 19)
    painter.text(x + 16, 126, phase, SMALL_TEXT, TEXT, "semibold")
    status = result["status"]
    if status != "online":
        painter.text(x + 16, 172, "—", 50, MUTED, "semibold")
        color = STATE_COLORS[status]
        painter.text(x + 16, 238, painter.labels[status], SMALL_TEXT, color)
        return
    label, color = quality_label(painter, result, short=True)
    volts = f"{result['voltage']:.1f}"
    painter.text(x + 16, 164, volts, 47, color, "semibold")
    unit_x = x + 25 + painter.measure(volts, 47, "semibold")
    painter.text(unit_x, 178, painter.labels["volts"], 26, color)
    painter.text(x + 16, 222, label, SMALL_TEXT, color, "semibold")
    local = datetime.fromtimestamp(result["time"], KYIV)
    details = f"{frequency_text(painter, result)}  ·  {local:%H:%M}"
    painter.text(x + 16, 258, details, SMALL_TEXT, TEXT)


def marker(painter: Painter, x: int, y: int, kind: str) -> None:
    """Draw a small sample of a grid tile: the same color and lines.

    Power is plain, an outage has close lines and a possible outage has
    one line, so the states differ even without color vision.
    """

    painter.rect((x, y, x + 26, y + 16), SLOT_COLORS[kind], 4)
    for shift in {"X": (3, 10, 17), "?": (10,)}.get(kind, ()):
        painter.line((x + shift, y + 1), (x + shift + 6, y + 15), PANEL)


def forecast_legend(painter: Painter) -> None:
    """Explain each forecast state without confusing it with a meter."""

    for x, kind in ((64, "O"), (344, "X"), (624, "?")):
        marker(painter, x, 581, kind)
        painter.text(x + 36, 578, painter.labels[kind], SMALL_TEXT, TEXT)


def strike_elapsed_half(
    painter: Painter, left: int, y: int, half: int
) -> None:
    """Cross a completed half-hour in its exposed colored side."""
    # The central hour label covers the inner part of each half.
    x = left + (5 if half == 0 else 44)
    painter.line((x, y + 28), (x + 16, y + 7), MUTED)


def hatch(painter: Painter, left: int, y: int, kind: str) -> None:
    """Cover an outage half-hour with dark slanted lines.

    A certain outage gets close lines and a possible one gets sparse
    lines, so the grid can be read without telling red from green. The
    lines lean the other way than the stroke of a completed half-hour.
    """

    for shift in HATCH_SHIFTS.get(kind, ()):
        x = left + shift
        painter.line((x, y + 2), (x + 12, y + 33), PANEL)


def hour_label(painter: Painter, x: int, y: int, hour: int) -> None:
    """Write the hour at the top edge of its tile.

    The colored strip left below the label shows where the state changes
    in the middle of the hour.
    """

    label = f"{hour:02d}:00"
    width = painter.measure(label, SMALL_TEXT, "semibold")
    painter.rect((x + 26, y, x + 104, y + 24), BACKGROUND, 6)
    painter.text(
        x + 65 - width / 2, y + 3, label, SMALL_TEXT, TEXT, "semibold"
    )


def hourly_tile(
    painter: Painter,
    bars: str,
    hour: int,
    current: int,
    dimmed: bool = False,
) -> None:
    """Render one labelled hour with both independent half-hour states.

    A dimmed tile uses the quiet colors of the past for every half. It is
    for a schedule that may not apply because of emergency shutdowns.
    """

    x = 64 + 140 * (hour % 6)
    y = 413 + 40 * (hour // 6)
    for half in range(2):
        index = hour * 2 + half
        left = x + half * 65
        kind = bars[index]
        quiet = dimmed or index < current
        color = (PAST_COLORS if quiet else SLOT_COLORS)[kind]
        painter.rect((left, y, left + 65, y + 35), color, 5)
        hatch(painter, left, y, kind)
        if index < current:
            strike_elapsed_half(painter, left, y, half)
        elif index == current:
            box = (left + 1, y + 1, left + 64, y + 34)
            painter.rect(box, None, 5, border=TEXT, stroke=2)
    hour_label(painter, x, y, hour)


def visible_periods(bars: str) -> list[tuple[str, str, str, int]]:
    """Retain up to six ordered forecast periods with an overflow marker."""

    intervals = schedule_periods(bars)
    return intervals if len(intervals) <= 6 else intervals[:5]


def period_slot(index: int) -> tuple[int, int]:
    """Place a period in the two-column list: down the left, then right."""

    return 65 + 420 * (index // 3), 610 + 32 * (index % 3)


def forecast_periods(painter: Painter, bars: str) -> None:
    """List the exact start, end and length of each period under the grid."""

    rows = visible_periods(bars)
    for index, (kind, start, end, minutes) in enumerate(rows):
        x, y = period_slot(index)
        marker(painter, x, y + 3, kind)
        duration = duration_label(minutes, painter.language)
        window = f"{start} – {end} ({duration})"
        painter.text(x + 36, y, window, SMALL_TEXT, TEXT, "medium")
    extra = len(schedule_periods(bars)) - len(rows)
    if extra:
        x, y = period_slot(len(rows))
        more = plural_form(extra, painter.labels["extra"])
        label = more.format(count=extra)
        painter.text(x + 36, y, label, SMALL_TEXT, AMBER, "semibold")


def emergency_banner(painter: Painter) -> None:
    """Warn in one wide line that the schedule may not apply today."""

    label = painter.labels["emergency_plan"]
    painter.rect((64, 708, 898, 744), AMBER, 12)
    width = painter.measure(label, SMALL_TEXT, "semibold")
    painter.text(
        481 - width / 2, 714, label, SMALL_TEXT, BACKGROUND, "semibold"
    )


def forecast_heading(painter: Painter, state: dict, now: float) -> None:
    """Name the schedule, its source and its day."""

    painter.rect((34, 312, 926, 787), PANEL, 26)
    painter.text(63, 328, painter.labels["forecast"], 30, TEXT, "semibold")
    day = datetime.fromtimestamp(now, KYIV).strftime("%d.%m.%Y")
    suffix = "_dtek" if state.get("src") == "community" else ""
    source = painter.labels["source" + suffix]
    painter.text(63, 370, f"{source}  ·  {day}", SMALL_TEXT, MUTED)


def group_pill(painter: Painter, group: str) -> None:
    """Show the outage group in a pill as wide as its text."""

    label = painter.labels["group"].format(group=group)
    left = 864 - painter.measure(label, SMALL_TEXT, "semibold")
    painter.rect((left, 326, 898, 366), PANEL_LIGHT, 15)
    painter.text(left + 17, 333, label, SMALL_TEXT, BLUE, "semibold")


def forecast_note(painter: Painter, state: dict, now: float) -> None:
    """Say when the plan was last checked and warn when that is long ago."""

    checked = datetime.fromtimestamp(state["u"], KYIV)
    if forecast_is_old(state, now):
        stamp = checked.strftime("%d.%m %H:%M")
        note = painter.labels["checked_old"].format(time=stamp)
        painter.text(64, 753, note, SMALL_TEXT, AMBER, "semibold")
        return
    suffix = "_dtek" if state.get("src") == "community" else ""
    stamp = checked.strftime("%H:%M")
    note = painter.labels["checked" + suffix].format(time=stamp)
    painter.text(64, 753, note, SMALL_TEXT, MUTED)


def forecast_panel(
    painter: Painter, state: dict, bars: str, now: float
) -> None:
    """Keep all 24 labelled hours and the textual period breakdown."""

    forecast_heading(painter, state, now)
    if not bars:
        if valid_emergency_notice(state, now):
            painter.text(64, 476, painter.labels["emergency"], 34, AMBER)
            painter.text(
                64, 530, painter.labels["emergency_detail"], 26, MUTED
            )
            return
        painter.text(64, 476, painter.labels["no_forecast"], 34, MUTED)
        return
    group_pill(painter, state["g"])
    local = datetime.fromtimestamp(now, KYIV)
    current = local.hour * 2 + local.minute // 30
    emergency = valid_emergency_notice(state, now)
    for hour in range(24):
        hourly_tile(painter, bars, hour, current, emergency)
    forecast_legend(painter)
    forecast_periods(painter, bars)
    forecast_note(painter, state, now)
    if emergency:
        emergency_banner(painter)


def render_card_v5(
    state: dict, target: Path, now: float | None = None
) -> dict:
    """Render an offline-safe modern PNG without contacting any services."""

    if not isinstance(state, dict) or state.get("schema") != 1:
        raise ValueError("invalid widget state")
    clock = time.time() if now is None else float(now)
    if not math.isfinite(clock):
        raise ValueError("invalid clock")
    language = state.get("l")
    if not isinstance(language, str) or language not in CARD_TEXT:
        language = "uk"
    phases = phase_measurements(state, clock)
    primary = next(iter(phases.values()))
    bars = valid_forecast(state, clock)
    painter = Painter(language)
    header(painter, phases, clock)
    if len(phases) == 1:
        live_measurement(painter, primary)
    else:
        for slot, (phase, result) in enumerate(phases.items()):
            phase_column(painter, phase, result, 34 + 302 * slot)
    forecast_panel(painter, state, bars, clock)
    painter.save(target)
    return {
        "style": "v5",
        "status": primary["status"],
        "live_voltage_visible": primary["status"] == "online",
        "phases": {phase: data["status"] for phase, data in phases.items()},
        "forecast_visible": bool(bars),
        "forecast_off_slots": bars.count("X"),
        "image_bytes": target.stat().st_size,
    }
