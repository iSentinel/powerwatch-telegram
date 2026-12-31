#!/usr/bin/env python3
"""Shelly Pro EM-50 voltage monitor with optional Telegram integration."""

from __future__ import annotations

import argparse
import os
import queue
import signal
import sqlite3
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path

import requests
from loguru import logger

from app_config import METER_MODELS, METER_RPC, VERSION, Config, load_config
from connection_notice import ConnectionNotice
from disk_space import DiskSpace
from health_server import start_health_server
from outage_notice import OutageNotice
from reports import Reports
from runtime_state import RuntimeState
from schedule_history import ScheduleHistory
from self_checks import (
    db_check,
    doctor,
    probe,
    telegram_channel_rights_check,
    telegram_destinations_check,
    telegram_discover,
)
from settings_menu import SettingsMenu
from shelly_client import Pro3EMClient, RpcMeterClient, ShellyClient
from status_publisher import StatusPublisher
from status_timing import NEVER, PhaseStatus
from storage import GRAPHIC_PUBLISH_PENDING_KEY, Storage
from telegram_client import Telegram
from telegram_commands import TelegramCommands
from telegram_i18n import tr
from voltage_events import VoltageEvents
from writer_fence import WriterFenceError, writer_lease

# How long an unconfirmed status send may block new posts before the
# administrators get a private message about it.
STUCK_PUBLISH_ALERT_SECONDS = 30 * 60
# A background job that fails this many times in a row is reported to
# the administrators once. An hour without a failure ends the row.
PERIODIC_ALERT_FAILURES = 3
PERIODIC_FAILURE_QUIET_SEC = 3600.0
# After a restart the end of the last recorded outage is shown as the
# start of the current connection only if the bot paused this briefly.
# During a longer pause an outage may have passed without a record.
ONLINE_SINCE_MAX_PAUSE_SEC = 600.0
# How many meter answers may wait for the main loop. At the default
# poll interval of 10 seconds this is one hour of measurements.
READING_QUEUE_SIZE = 360
STOP = threading.Event()


def periodic_error_text(error: Exception) -> str:
    """Describe a failed background job without exposing secrets.

    Storage errors name only the failed database operation, so their
    text is safe and is needed to find the cause. Other errors may quote
    network data, so only the error type is reported for them.
    """

    name = type(error).__name__
    if isinstance(error, (sqlite3.Error, WriterFenceError)):
        return f"{name}: {error}"
    return name


def safe_meter_error(error: Exception) -> str:
    """Classify Shelly errors without exposing hosts or untrusted content."""

    if isinstance(error, (requests.exceptions.Timeout, TimeoutError)):
        return "timeout"
    if isinstance(error, requests.exceptions.HTTPError):
        return "http_error"
    if isinstance(error, requests.exceptions.ConnectionError):
        return "connection_error"
    if isinstance(error, ConnectionRefusedError):
        return "connection_refused"
    if isinstance(error, (ConnectionError, OSError)):
        return "connection_error"
    if isinstance(error, (ValueError, TypeError, KeyError)):
        return "invalid_response"
    return "read_error"


@dataclass(frozen=True, slots=True)
class MeterReading:
    """One answer of the meter, or the error of a failed read.

    The reader thread creates it and the main loop handles it later, so
    it carries everything the main loop needs to know about the read.
    """

    # Clock time when the read finished.
    taken_at: float
    # The client that made the read. A reading of a client that was
    # replaced since then (the meter model was changed) is not used.
    client: ShellyClient
    # Voltage, frequency and answer time in milliseconds for each phase.
    # None when the read failed.
    values: dict[str, tuple[float, float, float]] | None = None
    # Why the read failed. None when it succeeded.
    error: Exception | None = None


class Monitor(
    SettingsMenu,
    Reports,
    TelegramCommands,
    StatusPublisher,
    VoltageEvents,
    OutageNotice,
    ConnectionNotice,
    ScheduleHistory,
    DiskSpace,
):
    """Coordinate polling, persistence, and Telegram."""

    def __init__(self, cfg: Config) -> None:
        """Create storage, meter clients, Telegram, and runtime state."""
        self.cfg = cfg
        self.config_lock = threading.RLock()
        self.status_publish_lock = threading.RLock()
        self.status_cleanup_lock = threading.Lock()
        # Guards the pair "meter model and its client" (see meter_setup).
        # It is held only for a moment and never during a network request.
        self.meter_lock = threading.Lock()
        # When this process first saw the current unconfirmed status send,
        # and which marker it already reported to the administrators.
        self.stuck_publish_seen_at: float | None = None
        self.stuck_publish_alerted: str | None = None
        self.storage = Storage(cfg.database_path, cfg.timezone)
        self.meter_type = cfg.shelly_meter_type
        self.state = RuntimeState()
        self.shelly = self.create_primary_client()
        self.phase_states = {"L1": self.state}
        self.phase_clients = {"L1": self.shelly}
        self.configure_phases()
        self.telegram = Telegram(cfg)
        # Meter answers wait here between the reader thread and the main
        # loop. The event tells the main loop that a new answer came.
        self.readings: queue.Queue[MeterReading] = queue.Queue(
            READING_QUEUE_SIZE
        )
        self.reading_ready = threading.Event()
        self.dropped_readings = 0
        # When the reader thread last reported, and when to check it again.
        self.last_answer_tick = time.monotonic()
        self.next_silence_check = 0.0
        self.next_disk_check = 0.0
        self.initialize_runtime_policy()
        self.initialize_runtime_counters()

    def initialize_runtime_policy(self) -> None:
        """Initialize mutable alert and notification settings."""

        cfg = self.cfg
        self.low_voltage_alert_enabled = cfg.low_voltage_alert_enabled
        self.language = cfg.telegram_language
        self.instability_enabled = cfg.voltage_instability_enabled
        self.notification_cooldown_min = cfg.voltage_notification_cooldown_min
        self.status_edit_window_min = cfg.voltage_status_edit_window_min
        self.low_voltage_alert_v = cfg.low_voltage_alert_v
        self.low_voltage_recovery_v = cfg.low_voltage_recovery_v
        self.alerts_enabled = cfg.alerts_enabled
        self.warning_low, self.warning_high = cfg.warning_low, cfg.warning_high
        self.critical_low, self.critical_high = (
            cfg.critical_low,
            cfg.critical_high,
        )
        self.availability_alerts_enabled = cfg.availability_alerts_enabled
        self.daily_summary_enabled = cfg.daily_summary_enabled
        self.daily_summary_hour = cfg.daily_summary_hour
        self.daily_summary_minute = cfg.daily_summary_minute
        self.outage_notice_enabled = cfg.telegram_outage_notice_enabled
        self.pin_status = cfg.telegram_pin_status
        self.alert_dwell = cfg.alert_dwell_sec
        self.warning_dwell = cfg.alert_dwell_sec
        self.recovery_dwell = cfg.alert_recovery_dwell_sec

    def initialize_runtime_counters(self) -> None:
        """Initialize transient counters and transition state."""

        self.last_sent_voltage: float | None = None
        self.last_sent_connectivity: str | None = None
        self.last_sent_phases: dict[str, PhaseStatus] = {}
        self.last_telegram = NEVER
        self.last_status_success: float | None = None
        self.last_failure_log = 0.0
        self.alert_level = "normal"
        self.low_voltage_active = False
        self.low_voltage_candidate_since: float | None = None
        self.last_voltage_event: (
            tuple[str, float, float, float, str] | None
        ) = None
        self.next_prune = 0.0
        self.last_summary_day: str | None = None
        self.last_summary_attempt = -300.0
        self.weekly_digest_attempts: dict[str, float] = {}
        self.last_recovery_duration: float | None = None
        self.last_recovery_at: float | None = None
        self.maintenance_until = 0.0
        self.last_loop_tick = time.monotonic()
        self.telegram_failures = 0
        self.telegram_consecutive_failures = 0
        self.telegram_last_poll_success: float | None = None
        self.last_db_maintenance = 0.0
        self.next_status_cleanup = 0.0
        self.next_outage_check = 0.0
        self.next_connection_notice = 0.0
        self.next_emergency_check = 0.0
        self.next_schedule_save = 0.0
        self.last_db_maintenance_attempt = -300.0
        self.periodic_failures: dict[str, int] = {}
        self.periodic_streaks: dict[str, tuple[int, float]] = {}
        self.alert_candidate: tuple[str, float] | None = None
        self.phase_alert_levels = {"L2": "normal", "L3": "normal"}
        self.phase_alert_candidates: dict[str, tuple[str, float]] = {}
        self.phase_low_active = {"L2": False, "L3": False}
        self.phase_low_candidates: dict[str, float] = {}

    def create_primary_client(self) -> ShellyClient:
        """Create a read-only client for the selected Shelly model."""

        if self.meter_type == "pro3em":
            return Pro3EMClient(self.cfg)
        rpc_method = METER_RPC.get(self.meter_type)
        if rpc_method is None:
            raise ValueError("unsupported Shelly meter type")
        if self.meter_type == "pro_em50":
            return ShellyClient(self.cfg)
        return RpcMeterClient(self.cfg, rpc_method)

    def reconfigure_meter_type(self, meter_type: str) -> None:
        """Rebuild read-only clients/states for a selected Shelly backend."""

        if meter_type not in METER_MODELS:
            raise ValueError("unsupported Shelly meter type")
        with self.config_lock:
            self.cfg = replace(self.cfg, shelly_meter_type=meter_type)
            with self.meter_lock:
                self.meter_type = meter_type
                self.shelly = self.create_primary_client()
            self.state = RuntimeState()
            self.phase_states = {"L1": self.state}
            self.phase_clients = {"L1": self.shelly}
            self.configure_phases()
            for phase in self.phase_states:
                self.restore_phase(phase)
            self.last_sent_voltage = None
            self.last_sent_connectivity = None
            self.last_telegram = NEVER

    def configure_phases(self) -> None:
        """Create states for the selected independent voltage phases."""

        if self.meter_type == "pro3em":
            for phase in ("L2", "L3"):
                self.phase_states[phase] = RuntimeState()
                self.phase_clients[phase] = self.shelly

    def active_phases(self) -> tuple[str, ...]:
        """Return stable database identifiers for the selected phases."""

        return ("L1", "L2", "L3") if self.meter_type == "pro3em" else ("L1",)

    def phase_label(self, phase: str) -> str:
        """Display L for one phase while preserving historical L1 records."""

        return "L" if phase == "L1" and self.meter_type != "pro3em" else phase

    def phase_labels(self) -> str:
        """List only the independent voltage phases of the selected model."""

        return ", ".join(self.phase_label(p) for p in self.active_phases())

    def phase_configured(self, phase: str) -> bool:
        """Return whether a phase has an active sensor configuration."""

        return phase in self.phase_clients

    def restore_phase(self, phase: str) -> None:
        """Restore one configured phase from SQLite."""

        state = self.phase_states[phase]
        latest = self.storage.latest(phase)
        if latest:
            state.restore(*latest)
        total = self.storage.outage_total(phase)
        state.restore_last_outage_duration(
            self.storage.latest_closed_outage_duration(phase)
        )
        opened = self.storage.open_outage_started(phase)
        if opened is None:
            state.restore_outage_count(total)
            state.restore_online_since(
                self.restored_online_since(phase, latest)
            )
        else:
            state.restore_outage(opened, total)

    def restored_online_since(
        self, phase: str, latest: tuple[float, float, float] | None
    ) -> float | None:
        """Return when the last recorded outage ended, if it can be trusted.

        The newest stored measurement shows how long the bot paused. After
        a long pause the time stays unknown, because an outage may have
        passed without a record.

        The stored times must also be in order: the outage ended, then a
        measurement was stored, then the bot started. A clock that jumped
        back breaks this order, and the time stays unknown.
        """

        outage = self.storage.latest_closed_outage(phase)
        if outage is None or latest is None:
            return None
        ended, sampled, now = outage[1], latest[0], time.time()
        if not ended <= sampled <= now:
            return None
        if now - sampled > ONLINE_SINCE_MAX_PAUSE_SEC:
            return None
        return ended

    def poll_secondary_phase(self, phase: str) -> bool:
        """Poll one optional phase without affecting L1 compatibility."""

        state = self.phase_states[phase]
        client = self.phase_clients[phase]
        try:
            voltage, frequency, rpc_ms = client.read()
        except Exception as exc:
            return self.record_secondary_failure(phase, state, exc)
        self.accept_phase_sample(
            phase, (voltage, frequency, rpc_ms), time.time()
        )
        return True

    def record_secondary_failure(
        self,
        phase: str,
        state: RuntimeState,
        exc: Exception,
        now: float | None = None,
    ) -> bool:
        """Record an optional-phase failure and its independent outage.

        ``now`` is the time of the failed read, when it is known.
        """

        reason = safe_meter_error(exc)
        changed = state.error(reason, self.cfg.offline_after_failures, now=now)
        snap = state.snapshot()
        if changed and snap["connectivity"] == "offline":
            self.clear_voltage_event(phase)
            started = float(snap["offline_since"] or time.time())
            if self.storage.begin_outage(started, phase):
                self.report_connection_lost(phase, started)
        logger.debug("{} poll unavailable: {}", phase, reason)
        return False

    def poll_optional_phases(self) -> None:
        """Poll all configured phases after the legacy-compatible L1 poll."""

        for phase in ("L2", "L3"):
            if self.phase_configured(phase):
                self.poll_secondary_phase(phase)

    def initialize(self) -> None:
        """Initialize storage and start health service."""

        self.storage.initialize()
        self.load_runtime_settings()
        self.last_summary_day = self.storage.get_meta("daily_summary_day")
        self.restore_voltage_event()
        self.restore_alert_detectors()
        self.restore_recovery_stability_timer()
        self.restore_voltage_status_window()
        self.restore_voltage_episode()
        for phase in self.phase_states:
            self.restore_phase(phase)
        latest = self.storage.latest("L1")
        if latest:
            logger.info(
                "Restored L1 last valid sample: {:.1f} V / {:.2f} Hz",
                latest[1],
                latest[2],
            )
        start_health_server(self)
        stored_maintenance = self.storage.get_meta("maintenance_until")
        self.maintenance_until = float(stored_maintenance or 0)
        mode = "enabled" if self.telegram.enabled else "disabled"
        logger.info("Telegram integration: {}", mode)
        if self.telegram.enabled:
            try:
                self.telegram.set_commands(self.language)
            except Exception as exc:
                logger.warning("Telegram command registration failed: {}", exc)
            self.sync_status_pin_setting()
            self.clear_status_controls()

    def record_poll_failure(
        self, exc: Exception, taken_at: float | None = None
    ) -> None:
        """Record one failed poll and persist an offline transition.

        ``taken_at`` is the time of the failed read, when it is known.
        """

        reason = safe_meter_error(exc)
        changed = self.state.error(
            reason, self.cfg.offline_after_failures, now=taken_at
        )
        snap = self.state.snapshot()
        now = time.monotonic()
        should_warn = (
            changed
            or int(snap["consecutive_failures"]) == 1
            or now - self.last_failure_log >= self.cfg.offline_log_interval
        )
        if should_warn:
            logger.warning(
                "Shelly {} after {} failed poll(s): {}",
                snap["connectivity"],
                snap["consecutive_failures"],
                reason,
            )
            self.last_failure_log = now
        else:
            logger.debug("Shelly read still unavailable: {}", reason)
        if changed and snap["connectivity"] == "offline":
            self.clear_voltage_event()
            started = float(snap["offline_since"] or time.time())
            if self.storage.begin_outage(started):
                self.report_connection_lost("L1", started)

    def accept_phase_sample(
        self,
        phase: str,
        sample: tuple[float, float, float],
        now: float,
        *,
        persisted: bool = False,
    ) -> None:
        """Update phase state and alerts after an optional stored sample."""

        voltage, frequency, rpc_ms = sample
        if not persisted:
            self.storage.add(now, voltage, frequency, phase)
        state = self.phase_states[phase]
        changed = state.success(
            voltage,
            frequency,
            rpc_ms,
            self.cfg.recovery_after_successes,
            now=now,
        )
        if phase == "L1":
            self.maybe_prune()
            if changed and state.snapshot()["connectivity"] == "online":
                duration = self.storage.end_outage(now, phase)
                if duration is not None:
                    self.report_connection_back(phase, now, duration)
                    self.rotate_status_after_recovery(duration)
            self.maybe_low_voltage_alert(voltage, frequency)
            self.maybe_alert(voltage, frequency)
            return
        if changed and state.snapshot()["connectivity"] == "online":
            duration = self.storage.end_outage(now, phase)
            if duration is not None:
                self.report_connection_back(phase, now, duration)
        self.maybe_secondary_alerts(phase, voltage, frequency)

    def record_phase_missing(
        self, phase: str, reason: str, now: float | None = None
    ) -> None:
        """Record a missing Pro3EM phase without storing a fake sample.

        ``now`` is the time of the read, when it is known.
        """

        error = RuntimeError(reason)
        if phase == "L1":
            self.record_poll_failure(error, now)
            return
        self.record_secondary_failure(
            phase, self.phase_states[phase], error, now
        )

    def meter_setup(self) -> tuple[ShellyClient, bool]:
        """Return the meter client and whether it reads three phases.

        Both are taken in one step, so a model change in the settings
        cannot give the client of one model with the read method of
        another. config_lock is not used here on purpose: the main loop
        holds it while it waits for Telegram, and the reader thread must
        not wait with it.
        """

        with self.meter_lock:
            return self.shelly, self.meter_type == "pro3em"

    def read_meter(self) -> MeterReading:
        """Ask the meter once and return its answer or the read error.

        This is the only step of a poll that waits for the meter. It
        touches neither the database nor Telegram, so the reader thread
        can repeat it on schedule while the main loop is busy.
        """

        # If the meter model is changed during the read, apply_reading
        # sees another client and drops this answer.
        client, three_phase = self.meter_setup()
        started = time.monotonic()
        try:
            if three_phase:
                values = client.read_phases()
            else:
                values = {"L1": client.read()}
        except Exception as exc:
            return MeterReading(time.time(), client, error=exc)
        if time.monotonic() - started > self.read_limit():
            # Nobody knows when such a late answer was measured.
            return MeterReading(time.time(), client, error=TimeoutError())
        return MeterReading(time.time(), client, values)

    def read_limit(self) -> float:
        """Return how many seconds one whole read of the meter may take.

        `SHELLY_TIMEOUT_SEC` limits only the wait for the next piece of an
        answer. One read has up to four such waits: to connect and to get
        the answer, and both once more when Shelly asks for the password.
        """

        return 4 * self.cfg.shelly_timeout

    def check_reader_silence(self) -> None:
        """Count failed reads while the reader thread itself hangs.

        If an answer comes in tiny pieces, or the search for the address of
        the meter hangs, the reader reports neither an answer nor an error.
        Without this check the last state would stay "online" forever.
        """

        now = time.monotonic()
        silent = now - self.last_answer_tick
        if now < self.next_silence_check or (
            silent <= self.cfg.poll_interval + self.read_limit()
        ):
            return
        self.next_silence_check = now + self.cfg.poll_interval
        logger.warning("The read of the meter hangs for {:.0f} s", silent)
        self.apply_reading(
            MeterReading(time.time(), self.shelly, error=TimeoutError())
        )

    def apply_reading(self, reading: MeterReading) -> bool:
        """Store one meter answer and update states, outages and alerts.

        Everything is recorded with the time of the read, not the time of
        this call. Returns True when the answer held a valid measurement.
        """

        with self.config_lock:
            if reading.client is not self.shelly:
                # The meter model was changed after this read was made.
                return False
            if self.meter_type == "pro3em":
                return self.apply_pro3em_reading(reading)
            return self.apply_single_reading(reading)

    def apply_single_reading(self, reading: MeterReading) -> bool:
        """Handle the answer of a single-phase meter."""

        if reading.values is None:
            self.record_poll_failure(reading.error, reading.taken_at)
            return False
        self.accept_phase_sample("L1", reading.values["L1"], reading.taken_at)
        return True

    def apply_pro3em_reading(self, reading: MeterReading) -> bool:
        """Handle one Pro3EM answer: store all valid phases together."""

        phases = ("L1", "L2", "L3")
        now = reading.taken_at
        if reading.values is None:
            for phase in phases:
                self.record_phase_missing(phase, str(reading.error), now)
            return False
        valid = {p: reading.values[p] for p in phases if p in reading.values}
        self.storage.add_phases(now, valid)
        for phase in phases:
            sample = valid.get(phase)
            if sample is None:
                self.record_phase_missing(
                    phase, f"{phase} missing from EM.GetStatus", now
                )
            else:
                self.accept_phase_sample(phase, sample, now, persisted=True)
        return bool(valid)

    def poll_cycle(self) -> bool:
        """Read the meter and handle the answer in one step.

        The running service does these two steps in different threads
        (see reader_loop and process_readings). This short form is for
        tests and one-off checks.
        """

        return self.apply_reading(self.read_meter())

    def reader_loop(self) -> None:
        """Read the meter on schedule, whatever the main loop is doing.

        A slow Telegram answer can hold the main loop for tens of seconds.
        Reading in a separate thread keeps the measurements coming during
        that time.
        """

        while not STOP.is_set():
            self.queue_reading(self.read_meter())
            STOP.wait(self.cfg.poll_interval)
        # Wake the main loop so that it notices the stop at once.
        self.reading_ready.set()

    def queue_reading(self, reading: MeterReading) -> None:
        """Hand one meter answer over to the main loop.

        The queue is full only when the main loop has been stuck for a
        long time. The new answer is then thrown away and counted.
        """

        try:
            self.readings.put_nowait(reading)
        except queue.Full:
            self.dropped_readings += 1
            logger.warning(
                "Main loop is stuck, meter reading thrown away ({} so far)",
                self.dropped_readings,
            )
        self.last_answer_tick = time.monotonic()
        self.reading_ready.set()

    def process_readings(self) -> None:
        """Handle every waiting meter answer in the order it was read."""

        self.reading_ready.clear()
        while True:
            try:
                reading = self.readings.get_nowait()
            except queue.Empty:
                return
            self.apply_reading(reading)

    def maybe_prune(self) -> None:
        """Prune old history at most once every six hours."""

        now = time.monotonic()
        if now < self.next_prune:
            return
        deleted = self.storage.prune(self.cfg.retention_days)
        self.next_prune = now + 21600
        if deleted:
            logger.info("Pruned {} old measurements", deleted)

    def maintenance_active(self) -> bool:
        """Return whether alert delivery is temporarily suppressed."""

        return time.time() < self.maintenance_until

    def set_maintenance(self, minutes: int) -> str:
        """Set or clear maintenance mode."""

        self.maintenance_until = (
            0.0 if minutes <= 0 else time.time() + minutes * 60
        )
        self.storage.set_meta("maintenance_until", str(self.maintenance_until))
        if minutes <= 0:
            return tr(self.language, "state_off")
        return tr(self.language, "minutes", value=minutes)

    def run(self) -> None:
        """Run monitoring until SIGINT/SIGTERM."""

        self.initialize()
        self.last_answer_tick = time.monotonic()
        workers = [(self.reader_loop, "meter-reader")]
        if self.telegram.enabled:
            workers.append((self.command_loop, "telegram-commands"))
        for target, name in workers:
            threading.Thread(target=target, name=name, daemon=True).start()
        # Wait for the first meter answer, so that the first status
        # already shows a fresh measurement.
        self.reading_ready.wait(self.cfg.poll_interval)
        while not STOP.is_set():
            self.last_loop_tick = time.monotonic()
            self.process_readings()
            self.check_reader_silence()
            self.maybe_finalize_voltage_episode()
            self.maybe_rotate_stable_recovery_status()
            self.update_status()
            self.run_periodic_tasks()
            # Sleep until the next answer comes, the status is due or the
            # service is stopped.
            self.reading_ready.wait(self.loop_wait())

    def run_periodic_tasks(self) -> None:
        """Run independent jobs despite one Telegram or SQLite failure."""

        jobs = (
            ("connection_notice", self.maybe_send_connection_notices),
            ("outage_notice", self.maybe_outage_notice),
            ("emergency_status", self.maybe_republish_for_emergency),
            ("schedule_history", self.maybe_save_schedule),
            ("daily_summary", self.maybe_daily_summary),
            ("weekly_private", self.maybe_weekly_private_reports),
            ("database", self.maybe_database_maintenance),
            ("disk_space", self.maybe_warn_disk_space),
            ("status_cleanup", self.maybe_cleanup_status),
            ("stuck_publish", self.maybe_alert_stuck_publish),
        )
        for name, task in jobs:
            self.periodic_failures.setdefault(name, 0)
            try:
                task()
            except Exception as exc:
                self.record_periodic_failure(name, exc)

    def record_periodic_failure(self, name: str, error: Exception) -> None:
        """Log and count a failed background job, then warn if it repeats.

        Jobs return quietly when they are not due, so a finished run
        cannot be seen from here. A row of failures therefore ends after
        PERIODIC_FAILURE_QUIET_SEC without a new failure.
        """

        reason = periodic_error_text(error)
        logger.warning("Periodic {} failed: {}", name, reason)
        self.periodic_failures[name] = self.periodic_failures.get(name, 0) + 1
        now = time.monotonic()
        streak, last = self.periodic_streaks.get(name, (0, now))
        if now - last > PERIODIC_FAILURE_QUIET_SEC:
            streak = 0
        streak += 1
        self.periodic_streaks[name] = (streak, now)
        if streak == PERIODIC_ALERT_FAILURES and self.telegram.enabled:
            alert = tr(
                self.language, "periodic_failure_alert", job=name, error=reason
            )
            self.send_admin_alert(alert, "Periodic failure")

    def send_admin_alert(self, text: str, label: str) -> None:
        """Send one private message to every administrator.

        A failed delivery is logged and does not stop the other messages.
        """

        for admin_id in self.cfg.telegram_admin_user_ids:
            try:
                self.telegram.send(text, notify=True, chat_id=str(admin_id))
            except Exception as exc:
                logger.warning(
                    "{} alert failed: {}", label, type(exc).__name__
                )

    def maybe_alert_stuck_publish(self) -> None:
        """Warn administrators once when a status send stays unconfirmed.

        While the marker exists the bot does not publish new status posts.
        It cannot safely decide alone whether the old send reached the
        channel, so after STUCK_PUBLISH_ALERT_SECONDS it asks a person to
        check the channel and run /status_reconcile.
        """

        pending = self.storage.get_meta(GRAPHIC_PUBLISH_PENDING_KEY)
        if pending is None:
            self.stuck_publish_seen_at = None
            self.stuck_publish_alerted = None
            return
        now = time.monotonic()
        if self.stuck_publish_seen_at is None:
            self.stuck_publish_seen_at = now
        waited = now - self.stuck_publish_seen_at
        if (
            self.stuck_publish_alerted == pending
            or waited < STUCK_PUBLISH_ALERT_SECONDS
        ):
            return
        self.stuck_publish_alerted = pending
        logger.warning("Status publish still unconfirmed: {}", pending)
        old_id = pending.rpartition(":")[2]
        text = tr(self.language, "status_pending_alert", old_id=old_id)
        self.send_admin_alert(text, "Stuck publish")

    def maybe_database_maintenance(self) -> None:
        """Run rollup/checkpoint/optimize no more than once per day."""

        now = time.time()
        if now - self.last_db_maintenance < 86400:
            return
        attempt = time.monotonic()
        if attempt - self.last_db_maintenance_attempt < 300.0:
            return
        self.last_db_maintenance_attempt = attempt
        self.storage.rollup_hourly(now - 3600, resume=True)
        result = self.storage.database_maintenance()
        self.last_db_maintenance = now
        logger.info("SQLite maintenance: {}", result)

    def command_loop(self) -> None:
        """Process commands and persist the Telegram update offset."""

        offset = self.telegram_offset()
        while not STOP.is_set():
            try:
                updates = self.telegram.updates(offset)
                for update in updates:
                    offset = int(update["update_id"]) + 1
                    if update.get("callback_query"):
                        self.handle_callback(update)
                    else:
                        self.handle_update(update)
                    self.remember_telegram_offset(offset)
                self.telegram_last_poll_success = time.monotonic()
                self.telegram_consecutive_failures = 0
            except Exception as exc:
                self.telegram_failures += 1
                self.telegram_consecutive_failures += 1
                logger.warning("Telegram command polling failed: {}", exc)
                STOP.wait(5)

    def telegram_offset(self) -> int | None:
        """Restore the last acknowledged Telegram update offset."""

        if not self.cfg.persist_update_offset:
            return None
        stored = self.storage.get_meta("telegram_update_offset")
        return int(stored) if stored else None

    def remember_telegram_offset(self, offset: int) -> None:
        """Persist an acknowledged Telegram update offset."""

        if self.cfg.persist_update_offset:
            self.storage.set_meta("telegram_update_offset", str(offset))


def install_signals() -> None:
    """Install graceful shutdown handlers."""

    def stop(_signum, _frame) -> None:
        """Ask the main loop to stop after a termination signal."""
        STOP.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)


def parser() -> argparse.ArgumentParser:
    """Build CLI parser."""

    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "command",
        nargs="?",
        default="run",
        choices=[
            "run",
            "probe",
            "doctor",
            "db-check",
            "version",
            "telegram-discover",
            "telegram-check",
            "telegram-channel-rights",
        ],
    )
    return cli


def main() -> int:
    """CLI entrypoint."""

    args = parser().parse_args()
    if args.command == "version":
        print(VERSION)
        return 0
    if args.command == "db-check":
        path = Path(os.getenv("DATABASE_PATH", "/data/voltage.sqlite3"))
        return db_check(path)
    cfg = load_config()
    logger.remove()
    logger.add(
        lambda msg: print(msg, end=""),
        level=os.getenv("LOG_LEVEL", "INFO"),
    )
    if args.command == "probe":
        return probe(cfg)
    if args.command == "doctor":
        return doctor(cfg)
    if args.command == "telegram-discover":
        return telegram_discover(cfg)
    if args.command == "telegram-check":
        return telegram_destinations_check(cfg)
    if args.command == "telegram-channel-rights":
        return telegram_channel_rights_check(cfg)
    install_signals()
    try:
        if not os.getenv("SVT_WRITER_FENCE_DIR"):
            raise WriterFenceError("SVT_FENCE_DIR_REQUIRED")
        with writer_lease(cfg.database_path):
            Monitor(cfg).run()
    except WriterFenceError as exc:
        logger.error("Monitoring writer fenced: {}", exc)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
