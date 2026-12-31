"""Draw the local web page `/dashboard`: voltage now and for the last day.

`dashboard_html` returns one complete page. It needs no scripts, no internet
and no other files, so it also works when only the home network is left. The
page only shows data, nothing can be changed on it.
"""

from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from advanced_features import connect_ro, format_stamp, outage_history
from telegram_i18n import duration_text, tr

DAY = 24 * 3600
# One point of the chart covers ten minutes.
STEP = 600
# Size of the chart in its own units; the browser scales it to the card.
WIDTH, HEIGHT = 360, 180
LEFT, RIGHT, TOP, BOTTOM = 32, 352, 8, 156
# The voltage axis never covers less, so that small changes look small.
MIN_SPAN = 10
STATES = ("online", "recovering", "offline", "stale", "starting")

CSS = """
:root{color-scheme:light;--page:#f3f4f6;--card:#fff;--line:#dfe2e7;
--text:#191919;--muted:#5f6670;--series:#257de0;
--good:#0aac23;--warn:#b86b00;--bad:#dc3c3d}
@media(prefers-color-scheme:dark){:root{color-scheme:dark;--page:#101214;
--card:#191919;--line:#34383e;--text:#efefef;--muted:#a3a9b2;
--series:#338ced;--warn:#fbb315}}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--text);
font:16px/1.45 system-ui,sans-serif}
.page{max-width:1240px;margin:auto;padding:clamp(14px,3vw,36px)}
h1{font-size:1.5rem;margin:0}
h2{font-size:1.1rem;margin:0}
h3{font-size:.9rem;margin:18px 0 4px}
.muted{color:var(--muted);font-size:.86rem;margin:4px 0}
main{display:grid;gap:16px;margin:18px 0;
grid-template-columns:repeat(auto-fit,minmax(min(100%,300px),1fr))}
article{background:var(--card);border:1px solid var(--line);
border-radius:14px;padding:18px;max-width:480px;min-width:0}
.head{display:flex;justify-content:space-between;align-items:center;gap:8px}
.state::before{content:"";display:inline-block;width:.6em;height:.6em;
border-radius:50%;margin-right:.45em;background:var(--muted)}
.state-online::before{background:var(--good)}
.state-recovering::before,.state-stale::before{background:var(--warn)}
.state-offline::before{background:var(--bad)}
.volts{font-size:2.8rem;font-weight:700;line-height:1.1;margin:14px 0 4px}
.volts small{font-size:1rem;font-weight:400;color:var(--muted)}
svg{display:block;width:100%;height:auto;margin-top:12px}
svg text{fill:var(--muted);font-size:12px}
.grid{stroke:var(--line)}
.limit{stroke:var(--warn);stroke-dasharray:5 4}
.range{fill:var(--series);opacity:.22}
.average{fill:none;stroke:var(--series);stroke-width:2;
stroke-linejoin:round;stroke-linecap:round}
.hit{fill:transparent}
.hit:hover{fill:var(--muted);opacity:.25}
ul{margin:0;padding-left:1.1em;font-size:.9rem}
details{margin-top:14px;font-size:.9rem}
summary{cursor:pointer}
table{width:100%;border-collapse:collapse;margin-top:6px;
font-variant-numeric:tabular-nums}
th,td{text-align:right;padding:3px 4px;border-top:1px solid var(--line)}
th:first-child,td:first-child{text-align:left}
"""


class Point(NamedTuple):
    """The voltage of one part of the day."""

    start: float
    low: float
    average: float
    high: float


@dataclass(frozen=True)
class PhasePanel:
    """Everything the page shows about one phase."""

    label: str
    state: str
    voltage: float | None = None
    frequency: float | None = None
    age: float | None = None
    points: list[Point] = field(default_factory=list)
    hours: list[Point] = field(default_factory=list)
    losses: list[tuple[float, float | None]] = field(default_factory=list)
    history_ok: bool = True


@dataclass(frozen=True)
class PageView:
    """What is the same for the whole page."""

    language: str
    timezone: str
    now: float
    low_limit: float
    high_limit: float

    def text(self, key: str, **values: object) -> str:
        """Return one text of the page, safe to put into HTML."""

        return escape(tr(self.language, f"web_{key}", **values))


class Scale(NamedTuple):
    """Turn a time and a voltage into a place on the chart."""

    start: float
    bottom: float
    top: float

    def x(self, moment: float) -> float:
        """Return the horizontal place of a moment."""

        share = min(1.0, max(0.0, (moment - self.start) / DAY))
        return round(LEFT + share * (RIGHT - LEFT), 1)

    def y(self, voltage: float) -> float:
        """Return the vertical place of a voltage."""

        share = (voltage - self.bottom) / (self.top - self.bottom)
        return round(BOTTOM - share * (BOTTOM - TOP), 1)


def voltage_points(
    path: Path, phase: str, now: float, step: int = STEP
) -> list[Point]:
    """Read the last day in parts of `step` seconds.

    A part without measurements is left out, so the chart shows a gap.
    """

    with closing(connect_ro(path)) as db:
        rows = db.execute(
            "SELECT CAST(ts/:step AS INTEGER)*:step,MIN(voltage),"
            "AVG(voltage),MAX(voltage) FROM measurements "
            "WHERE phase=:phase AND ts>:since AND ts<=:now "
            "GROUP BY 1 ORDER BY 1",
            {"step": step, "phase": phase, "since": now - DAY, "now": now},
        ).fetchall()
    return [Point(*map(float, row)) for row in rows]


def voltage_axis(panels: list[PhasePanel]) -> tuple[int, int, int]:
    """Return bottom, top and step of one axis that suits every phase."""

    points = [point for panel in panels for point in panel.points]
    low = min((point.low for point in points), default=225.0)
    high = max((point.high for point in points), default=235.0)
    missing = max(0.0, MIN_SPAN - (high - low)) / 2
    low, high = low - missing, high + missing
    step = next(
        (size for size in (5, 10, 20, 50) if (high - low) / size <= 5), 100
    )
    return (
        math.floor(low / step) * step,
        math.ceil(high / step) * step,
        step,
    )


def clock_marks(view: PageView) -> list[datetime]:
    """Return the moments 0, 6, 12 and 18 o'clock within the last day."""

    zone = ZoneInfo(view.timezone)
    first = datetime.fromtimestamp(view.now - DAY, zone)
    midnight = first.replace(hour=0, minute=0, second=0, microsecond=0)
    marks = [midnight + timedelta(hours=hours) for hours in range(0, 54, 6)]
    return [
        mark
        for mark in marks
        if view.now - DAY <= mark.timestamp() <= view.now
    ]


def grid_svg(view: PageView, scale: Scale, step: int) -> str:
    """Draw the grid, its numbers and the limits of the warnings."""

    parts = []
    for volts in range(int(scale.bottom), int(scale.top) + 1, step):
        y = scale.y(volts)
        parts.append(
            f'<path class="grid" d="M{LEFT} {y}H{RIGHT}"/>'
            f'<text x="{LEFT - 6}" y="{y + 4}" text-anchor="end">'
            f"{volts}</text>"
        )
    for mark in clock_marks(view):
        parts.append(
            f'<text x="{scale.x(mark.timestamp())}" y="{HEIGHT - 6}" '
            f'text-anchor="middle">{mark:%H:%M}</text>'
        )
    for limit in (view.low_limit, view.high_limit):
        if scale.bottom < limit < scale.top:
            y = scale.y(limit)
            parts.append(f'<path class="limit" d="M{LEFT} {y}H{RIGHT}"/>')
    return "".join(parts)


def without_gaps(points: list[Point]) -> list[list[Point]]:
    """Split the points where measurements are missing."""

    runs: list[list[Point]] = []
    for point in points:
        if runs and point.start - runs[-1][-1].start <= STEP:
            runs[-1].append(point)
        else:
            runs.append([point])
    return runs


def run_svg(run: list[Point], scale: Scale) -> str:
    """Draw the average as a line and the lowest to highest as a band."""

    edges = [(scale.x(p.start), scale.x(p.start + STEP)) for p in run]
    upper = [
        f"{x} {scale.y(point.high)}"
        for point, pair in zip(run, edges, strict=True)
        for x in pair
    ]
    lower = [
        f"{x} {scale.y(point.low)}"
        for point, pair in zip(run, edges, strict=True)
        for x in pair
    ]
    middle = [
        f"{x} {scale.y(point.average)}"
        for point, pair in zip(run, edges, strict=True)
        for x in pair
    ]
    return (
        f'<path class="range" d="M{"L".join(upper + lower[::-1])}Z"/>'
        f'<path class="average" d="M{"L".join(middle)}"/>'
    )


def hints_svg(view: PageView, points: list[Point], scale: Scale) -> str:
    """Add the exact values that appear under the mouse pointer."""

    parts = []
    for point in points:
        x = scale.x(point.start)
        width = round(scale.x(point.start + STEP) - x, 1)
        hint = (
            f"{format_stamp(point.start, view.timezone)} · "
            f"{point.average:.1f} ({point.low:.1f}–{point.high:.1f})"
        )
        parts.append(
            f'<rect class="hit" x="{x}" y="{TOP}" width="{width}" '
            f'height="{BOTTOM - TOP}"><title>{escape(hint)}</title></rect>'
        )
    return "".join(parts)


def chart_svg(
    view: PageView, panel: PhasePanel, axis: tuple[int, int, int]
) -> str:
    """Draw the last 24 hours of one phase."""

    if not panel.points:
        return f'<p class="muted">{view.text("no_data")}</p>'
    bottom, top, step = axis
    scale = Scale(view.now - DAY, bottom, top)
    runs = "".join(run_svg(run, scale) for run in without_gaps(panel.points))
    return (
        f'<svg viewBox="0 0 {WIDTH} {HEIGHT}" role="img" '
        f'aria-label="{view.text("chart", phase=panel.label)}">'
        f"{grid_svg(view, scale, step)}{runs}"
        f"{hints_svg(view, panel.points, scale)}</svg>"
    )


def hours_table(view: PageView, panel: PhasePanel) -> str:
    """Repeat the chart as numbers, one row for each hour."""

    if not panel.hours:
        return ""
    names = ("time", "lowest", "average", "highest")
    head = "".join(f"<th>{view.text(name)}</th>" for name in names)
    rows = "".join(
        f"<tr><td>{format_stamp(hour.start, view.timezone)}</td>"
        f"<td>{hour.low:.1f}</td><td>{hour.average:.1f}</td>"
        f"<td>{hour.high:.1f}</td></tr>"
        for hour in reversed(panel.hours)
    )
    return (
        f"<details><summary>{view.text('by_hour')}</summary>"
        f"<table><thead><tr>{head}</tr></thead>"
        f"<tbody>{rows}</tbody></table></details>"
    )


def losses_list(view: PageView, panel: PhasePanel) -> str:
    """List the newest losses of the connection to the meter."""

    title = f"<h3>{view.text('losses')}</h3>"
    if not panel.losses:
        return f'{title}<p class="muted">{view.text("no_losses")}</p>'
    items = []
    for start, end in panel.losses:
        lasted = (
            view.text("ongoing")
            if end is None
            else escape(duration_text(end - start, view.language))
        )
        stamp = format_stamp(start, view.timezone)
        items.append(f"<li>{stamp} · {lasted}</li>")
    return f"{title}<ul>{''.join(items)}</ul>"


def history_html(
    view: PageView, panel: PhasePanel, axis: tuple[int, int, int]
) -> str:
    """Draw the part of the card that comes from the database."""

    if not panel.history_ok:
        return f'<p class="muted">{view.text("no_history")}</p>'
    return (
        chart_svg(view, panel, axis)
        + hours_table(view, panel)
        + losses_list(view, panel)
    )


def phase_card(
    view: PageView, panel: PhasePanel, axis: tuple[int, int, int]
) -> str:
    """Draw the card of one phase. An unknown value is a dash, not zero."""

    state = panel.state if panel.state in STATES else "starting"
    volts = "—" if panel.voltage is None else f"{panel.voltage:.1f}"
    details = []
    if panel.frequency is not None:
        details.append(view.text("frequency", value=f"{panel.frequency:.2f}"))
    if panel.age is None:
        details.append(view.text("never"))
    else:
        age = duration_text(panel.age, view.language)
        details.append(view.text("age", age=age))
    return (
        f'<article><div class="head"><h2>{escape(panel.label)}</h2>'
        f'<span class="state state-{state}">{view.text(state)}</span></div>'
        f'<p class="volts">{volts} <small>{view.text("volt")}</small></p>'
        f'<p class="muted">{" · ".join(details)}</p>'
        f"{history_html(view, panel, axis)}</article>"
    )


def dashboard_html(view: PageView, panels: list[PhasePanel]) -> str:
    """Return the whole page in the language of the bot."""

    axis = voltage_axis(panels)
    cards = "".join(phase_card(view, panel, axis) for panel in panels)
    stamp = format_stamp(view.now, view.timezone)
    return (
        f'<!doctype html><html lang="{view.language}"><head>'
        '<meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta http-equiv="refresh" content="60">'
        f"<title>{view.text('title')}</title><style>{CSS}</style></head>"
        f'<body><div class="page"><header><h1>{view.text("title")}</h1>'
        f'<p class="muted">{view.text("updated", stamp=stamp)}</p></header>'
        f'<main>{cards}</main><footer class="muted">'
        f"<p>{view.text('legend')}</p><p>{view.text('note')}</p>"
        "</footer></div></body></html>"
    )


def read_history(path: Path, phase: str, now: float) -> dict[str, Any]:
    """Read the chart, the table and the connection losses of one phase.

    When the database cannot be read, the page still shows the voltage now
    and says that the history is missing.
    """

    try:
        return {
            "points": voltage_points(path, phase, now),
            "hours": voltage_points(path, phase, now, 3600),
            "losses": outage_history(path, phase, 5),
        }
    except sqlite3.Error:
        return {"history_ok": False}
