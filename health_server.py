"""Answer the local web requests of the bot: state, metrics, dashboard.

`start_health_server` listens on `HEALTH_HOST` and `HEALTH_PORT` and
answers `/health`, `/ready`, `/status.json`, `/metrics`, `/dashboard` and
`/api/v1/power/summary`.
The pages only show the state of the bot, they never change it.
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING

from dashboard_page import PageView, PhasePanel, dashboard_html, read_history
from power_summary import SUMMARY_PATH, power_summary
from storage import RECOVERY_ROTATION_PENDING_KEY

if TYPE_CHECKING:
    from app import Monitor

OUTAGE_COUNT_HELP = (
    "# HELP shelly_outages_total Legacy name for Shelly connectivity "
    "losses after hysteresis; not verified mains outages."
)
OUTAGE_DURATION_HELP = (
    "# HELP shelly_outage_duration_today_seconds Legacy name for "
    "connectivity-loss duration; not electricity downtime."
)


def connectivity_metric_lines(
    outage_count: int, stats: dict[str, float]
) -> list[str]:
    """Keep legacy Prometheus series while adding clear source semantics."""

    count, seconds = stats["count"], stats["duration"]
    return [
        "# HELP shelly_connectivity_losses_total "
        "Shelly connection-loss transitions after hysteresis.",
        f"shelly_connectivity_losses_total {outage_count}",
        "# HELP shelly_connectivity_losses_today "
        "Shelly connection-loss intervals today.",
        f"shelly_connectivity_losses_today {count}",
        "# HELP shelly_connectivity_loss_duration_today_seconds "
        "Connectivity-loss duration, not measured mains downtime.",
        f"shelly_connectivity_loss_duration_today_seconds {seconds:.3f}",
        OUTAGE_COUNT_HELP,
        f"shelly_outages_total {outage_count}",
        "# HELP shelly_outages_today Legacy connectivity-loss count today.",
        f"shelly_outages_today {count}",
        OUTAGE_DURATION_HELP,
        f"shelly_outage_duration_today_seconds {seconds:.3f}",
    ]


def live_metric_value(snap: dict[str, object], key: str) -> str:
    """Return a live metric value or NaN when the sample is stale."""

    value = snap[f"live_{key}"]
    return "NaN" if value is None else str(value)


def phase_metrics(monitor: Monitor, phase: str) -> list[str]:
    """Render Prometheus metrics for one configured phase."""

    if not monitor.phase_configured(phase):
        return [f'shelly_phase_configured{{phase="{phase}"}} 0']
    snap = phase_service_snapshot(monitor, phase)
    voltage = live_metric_value(snap, "voltage")
    frequency = live_metric_value(snap, "frequency")
    age = snap["sample_age_seconds"]
    if age is None:
        age = -1
    connectivity = snap["connectivity"]
    state_labels = f'phase="{phase}",state="{connectivity}"'
    return [
        f'shelly_phase_configured{{phase="{phase}"}} 1',
        f'shelly_voltage_volts{{phase="{phase}"}} {voltage}',
        f'shelly_frequency_hz{{phase="{phase}"}} {frequency}',
        f'shelly_last_success_age_seconds{{phase="{phase}"}} {age:.3f}',
        f'shelly_outages_total{{phase="{phase}"}} {snap["outage_count"]}',
        f'shelly_connectivity_losses_total{{phase="{phase}"}} '
        f"{snap['outage_count']}",
        f"shelly_connectivity_state{{{state_labels}}} 1",
    ]


def telegram_poll_success_age(monitor: Monitor) -> float | None:
    """Report age of last completed Telegram command poll, if known."""

    last = monitor.telegram_last_poll_success
    return None if last is None else max(0.0, time.monotonic() - last)


def read_status_pending_rows(monitor: Monitor) -> dict[str, str] | None:
    """Read status pending markers read-only; None if unreadable."""

    try:
        uri = monitor.storage.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as db:
            return dict(
                db.execute(
                    "SELECT key,value FROM meta WHERE key IN (?,?,?)",
                    (
                        "telegram_graphic_publish_pending",
                        "telegram_legacy_text_confirm_pending",
                        RECOVERY_ROTATION_PENDING_KEY,
                    ),
                )
            )
    except (sqlite3.Error, OSError, ValueError):
        return None


def status_delivery_snapshot(monitor: Monitor) -> dict[str, object]:
    """Read pending flags without opening a writable database connection."""

    enabled = bool(monitor.telegram.enabled)
    last = getattr(monitor, "last_status_success", None)
    age = None if last is None else max(0.0, time.monotonic() - last)
    result = {
        "enabled": enabled,
        "graphic_pending": None,
        "text_pending": None,
        "reconciliation_required": None,
        "recovery_rotation_pending": None,
        "last_success_age_seconds": age,
    }
    rows = read_status_pending_rows(monitor) if enabled else None
    if rows is None:
        return result
    graphic = "telegram_graphic_publish_pending" in rows
    text = "telegram_legacy_text_confirm_pending" in rows
    result.update(
        graphic_pending=graphic,
        text_pending=text,
        reconciliation_required=graphic or text,
        # True while the new card after a recovery is not published yet,
        # for example while waiting for the public power-on notice.
        recovery_rotation_pending=RECOVERY_ROTATION_PENDING_KEY in rows,
    )
    return result


def status_delivery_metrics(monitor: Monitor) -> list[str]:
    """Expose unknown state as NaN; never export chat or message IDs."""

    state = status_delivery_snapshot(monitor)
    lines = []
    keys = (
        "graphic_pending",
        "text_pending",
        "reconciliation_required",
        "recovery_rotation_pending",
    )
    for key in keys:
        value = state[key]
        metric = "NaN" if value is None else str(int(value))
        lines.append(f"shelly_telegram_status_{key} {metric}")
    age = state["last_success_age_seconds"]
    value = "NaN" if age is None else f"{age:.3f}"
    lines.append(f"shelly_telegram_status_success_age_seconds {value}")
    return lines


def periodic_job_metrics(monitor: Monitor) -> list[str]:
    """Render how many times each background job has failed since start."""

    failures = dict(monitor.periodic_failures)
    return [
        f'shelly_periodic_job_failures_total{{job="{name}"}} {count}'
        for name, count in sorted(failures.items())
    ]


def metrics_text(monitor: Monitor) -> str:
    """Render legacy-compatible and three-phase Prometheus metrics."""
    snap = phase_service_snapshot(monitor, "L1")
    now = time.time()
    age = snap["sample_age_seconds"]
    if age is None:
        age = -1
    voltage = live_metric_value(snap, "voltage")
    frequency = live_metric_value(snap, "frequency")
    outage_stats = monitor.storage.outage_stats(now, "L1")
    maintenance = int(monitor.maintenance_active())
    loop_age = time.monotonic() - monitor.last_loop_tick
    poll_age = telegram_poll_success_age(monitor)
    poll_age_metric = "NaN" if poll_age is None else f"{poll_age:.3f}"
    lines = [
        f"shelly_voltage_volts {voltage}",
        f"shelly_frequency_hz {frequency}",
        f"shelly_last_success_age_seconds {age:.3f}",
        *connectivity_metric_lines(snap["outage_count"], outage_stats),
        f"shelly_telegram_enabled {int(monitor.telegram.enabled)}",
        f"shelly_telegram_failures_total {monitor.telegram_failures}",
        "shelly_telegram_consecutive_failures "
        f"{monitor.telegram_consecutive_failures}",
        f"shelly_telegram_poll_success_age_seconds {poll_age_metric}",
        *status_delivery_metrics(monitor),
        f"shelly_maintenance_active {maintenance}",
        f"shelly_monitor_loop_age_seconds {loop_age:.3f}",
        f"shelly_meter_readings_dropped_total {monitor.dropped_readings}",
        *periodic_job_metrics(monitor),
    ]
    for state in ("starting", "online", "recovering", "offline"):
        active = 1 if snap["connectivity"] == state else 0
        lines.append(f'shelly_connectivity{{state="{state}"}} {active}')
    for phase in ("L1", "L2", "L3"):
        lines.extend(phase_metrics(monitor, phase))
    return "\n".join(lines) + "\n"


def sample_age(last: float | None, now: float) -> float | None:
    """Treat a timestamp ahead of the local clock as unknown after rollback."""
    if last is None:
        return None
    age = now - float(last)
    return age if math.isfinite(age) and age >= 0 else None


def add_live_measurement_fields(
    payload: dict[str, object], stale_after: float
) -> None:
    """Expose current readings without changing last-known history fields."""

    sample_at = payload["last_success"]
    age = sample_age(sample_at, time.time())
    fresh = (
        payload["connectivity"] in {"online", "recovering"}
        and age is not None
        and age <= stale_after
    )
    payload["sample_age_seconds"] = age
    payload["sample_is_stale"] = not fresh
    payload["live_voltage"] = payload["voltage"] if fresh else None
    payload["live_frequency"] = payload["frequency"] if fresh else None


def phase_service_snapshot(monitor: Monitor, phase: str) -> dict[str, object]:
    """Add safe current values for each configured voltage phase."""

    if not monitor.phase_configured(phase):
        return {"connectivity": "not_configured"}
    phase_data = monitor.phase_states[phase].snapshot()
    add_live_measurement_fields(phase_data, monitor.cfg.stale_after)
    return phase_data


def phase_snapshots(monitor: Monitor) -> dict[str, dict[str, object]]:
    """Return the state of L1, L2 and L3, also when a phase is not set up."""

    return {
        phase: phase_service_snapshot(monitor, phase)
        for phase in ("L1", "L2", "L3")
    }


def service_snapshot(monitor: Monitor) -> dict[str, object]:
    """Return liveness plus phase/watchdog state for HTTP diagnostics."""

    payload = monitor.state.snapshot()
    add_live_measurement_fields(payload, monitor.cfg.stale_after)
    payload["phases"] = phase_snapshots(monitor)
    payload["line_labels"] = monitor.phase_labels().split(", ")
    payload["watchdog"] = {
        "loop_age": time.monotonic() - monitor.last_loop_tick,
        "telegram_failures": monitor.telegram_failures,
        "telegram_consecutive_failures": monitor.telegram_consecutive_failures,
        "telegram_poll_success_age_seconds": telegram_poll_success_age(
            monitor
        ),
    }
    payload["telegram_status_delivery"] = status_delivery_snapshot(monitor)
    payload["maintenance"] = monitor.maintenance_active()
    return payload


def dashboard_rows(monitor: Monitor) -> list[dict[str, object]]:
    """Show only fresh live measurements in local dashboard cards."""

    rows = []
    for phase in monitor.active_phases():
        label = monitor.phase_label(phase)
        snap = phase_service_snapshot(monitor, phase)
        if snap["connectivity"] == "not_configured":
            rows.append(
                {"phase": label, "state": "not configured", "voltage": None}
            )
            continue
        state = snap["connectivity"]
        if snap["sample_is_stale"] and state in {"online", "recovering"}:
            state = "stale"
        rows.append(
            {
                "phase": label,
                "state": state,
                "voltage": snap["live_voltage"],
                "frequency": snap["live_frequency"],
                "sample_age_seconds": snap["sample_age_seconds"],
            }
        )
    return rows


def dashboard_text(monitor: Monitor) -> str:
    """Collect the data of the web page and return its HTML."""

    now = time.time()
    path = monitor.storage.path
    panels = [
        PhasePanel(
            label=str(row["phase"]),
            state=str(row["state"]),
            voltage=row["voltage"],
            frequency=row.get("frequency"),
            age=row.get("sample_age_seconds"),
            **read_history(path, phase, now),
        )
        for phase, row in zip(
            monitor.active_phases(), dashboard_rows(monitor), strict=True
        )
    ]
    view = PageView(
        monitor.language,
        monitor.cfg.timezone,
        now,
        monitor.warning_low,
        monitor.warning_high,
    )
    return dashboard_html(view, panels)


class HealthHandler(BaseHTTPRequestHandler):
    """Serve local read-only monitoring HTTP endpoints."""

    monitor: Monitor

    def do_GET(self) -> None:  # noqa: N802
        """Route one monitoring HTTP request."""

        if self.path == "/metrics":
            self.reply(200, metrics_text(self.monitor), "text/plain")
        elif self.path == "/dashboard":
            page = dashboard_text(self.monitor)
            self.reply(200, page, "text/html; charset=utf-8")
        elif self.path in {"/", "/health", "/status.json"}:
            self.reply_json(200, service_snapshot(self.monitor))
        elif self.path == SUMMARY_PATH:
            snapshots = phase_snapshots(self.monitor)
            self.reply_json(200, power_summary(snapshots, time.time()))
        elif self.path == "/ready":
            self.reply_json(*readiness(self.monitor))
        else:
            self.send_error(404)

    def reply_json(self, status: int, payload: dict) -> None:
        """Send a JSON response with the requested HTTP status."""

        self.reply(status, json.dumps(payload), "application/json")

    def reply(self, status: int, text: str, content_type: str) -> None:
        """Send one HTTP response with explicit content metadata."""

        body = text.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if content_type.startswith("text/html"):
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; "
                "base-uri 'none'; frame-ancestors 'none'",
            )
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args) -> None:
        """Disable the default HTTP server access log."""

        return


def health_handler(monitor: Monitor):
    """Build an HTTP handler class bound to one monitor instance."""

    class BoundHealthHandler(HealthHandler):
        """Bind the shared HTTP handler to one monitor instance."""

    BoundHealthHandler.monitor = monitor
    return BoundHealthHandler


def pending_readiness(
    monitor: Monitor, snap: dict[str, object]
) -> tuple[int, dict] | None:
    """Reject intermediate startup and recovery before reporting ready."""

    if snap["connectivity"] == "recovering":
        return 503, {
            "ready": False,
            "reason": "recovery not yet confirmed",
            "connectivity": "recovering",
            "successes": snap["consecutive_successes"],
            "required_successes": monitor.cfg.recovery_after_successes,
        }
    if snap["connectivity"] != "online":
        return 503, {
            "ready": False,
            "reason": "waiting for confirmed online sample",
            "connectivity": snap["connectivity"],
        }
    return None


def phase_readiness(
    monitor: Monitor, snap: dict[str, object], now: float
) -> tuple[int, dict]:
    """Apply the existing freshness and recovery rules to one phase."""

    last = snap["last_success"]
    if snap["connectivity"] == "offline":
        payload = {
            "ready": False,
            "reason": "shelly offline",
            "connectivity": "offline",
        }
        if last is not None:
            payload["age"] = sample_age(last, now)
        return 503, payload
    if last is None:
        return 503, {
            "ready": False,
            "reason": "no successful sample yet",
            "connectivity": snap["connectivity"],
        }
    pending = pending_readiness(monitor, snap)
    if pending is not None:
        return pending
    age = sample_age(last, now)
    if age is None or age > monitor.cfg.stale_after:
        return 503, {
            "ready": False,
            "reason": "sample is stale",
            "age": age,
            "connectivity": snap["connectivity"],
        }
    return 200, {
        "ready": True,
        "age": age,
        "connectivity": snap["connectivity"],
    }


def readiness(monitor: Monitor) -> tuple[int, dict]:
    """Require fresh, confirmed data from every active voltage phase."""

    phases = monitor.active_phases()
    states = monitor.phase_states.copy()
    results = {}
    for phase in phases:
        state = states.get(phase)
        snap = (
            state.snapshot()
            if state
            else {"connectivity": "starting", "last_success": None}
        )
        results[phase] = phase_readiness(monitor, snap, time.time())
    code, payload = results["L1"]
    if len(phases) == 1:
        return code, payload
    details = {phase: result[1] for phase, result in results.items()}
    unavailable = [phase for phase in phases if results[phase][0] != 200]
    payload = {**payload, "phases": details, "unready_phases": unavailable}
    if unavailable and code == 200:
        payload.update(ready=False, reason="active phase not ready")
        return 503, payload
    return code, payload


def start_health_server(monitor: Monitor) -> ThreadingHTTPServer:
    """Start health/metrics server in a daemon thread."""

    server = ThreadingHTTPServer(
        (monitor.cfg.health_host, monitor.cfg.health_port),
        health_handler(monitor),
    )
    threading.Thread(
        target=server.serve_forever,
        name="health-server",
        daemon=True,
    ).start()
    return server
