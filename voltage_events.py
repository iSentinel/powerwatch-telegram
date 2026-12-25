"""Follow voltage warnings from the first low reading to the recovery.

`VoltageEvents` is a part of the `Monitor` class of `app.py`, kept in its
own file. It decides when the voltage of a phase is too low or too high
for long enough, saves the event so that a restart does not lose it,
counts repeated voltage jumps and asks for a new status post when needed.
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing, suppress
from datetime import datetime
from zoneinfo import ZoneInfo

from loguru import logger

from app_config import Config
from message_text import fmt, multiphase_status_text
from notification_features import (
    abnormal_seconds,
    instability_count,
    load_history,
    load_json_object,
    new_episode,
    update_episode,
    update_history,
)
from storage import RECOVERY_ROTATION_PENDING_KEY
from telegram_client import message_not_modified
from telegram_i18n import duration_text

VOLTAGE_ALERT_STATES = {
    "normal",
    "warning_low",
    "warning_high",
    "critical_low",
    "critical_high",
}
RECOVERY_STATUS_STABLE_SECONDS = 15 * 60
RECOVERY_STATUS_STABLE_KEY = "voltage_recovery_stable_since"


def voltage_level(voltage: float, cfg: Config) -> str:
    """Classify a voltage sample for optional alerts."""

    if voltage <= cfg.critical_low or voltage >= cfg.critical_high:
        return "critical"
    if voltage <= cfg.warning_low or voltage >= cfg.warning_high:
        return "warning"
    return "normal"


class VoltageEvents:
    """The voltage warning part of `Monitor`: detect, save and report."""

    def maybe_secondary_alerts(
        self, phase: str, voltage: float, frequency: float
    ) -> None:
        """Apply low-voltage and level alerts to L2/L3 independently."""

        if not self.telegram.enabled or self.maintenance_active():
            return
        now = time.monotonic()
        self.maybe_secondary_low(phase, voltage, frequency, now)
        self.maybe_secondary_level(phase, voltage, frequency, now)

    def maybe_secondary_low(
        self, phase: str, voltage: float, frequency: float, now: float
    ) -> None:
        """Handle loud low-voltage alert dwell for one optional phase."""

        if not self.low_voltage_alert_enabled:
            return
        if (
            voltage < self.low_voltage_alert_v
            and not self.phase_low_active[phase]
        ):
            self.phase_low_candidates.setdefault(phase, now)
            if now - self.phase_low_candidates[phase] < self.alert_dwell:
                return
            self.phase_low_active[phase] = True
            self.record_voltage_event("low", voltage, frequency, phase)
        elif voltage >= self.low_voltage_recovery_v:
            self.phase_low_candidates.pop(phase, None)
            if self.phase_low_active[phase]:
                self.phase_low_active[phase] = False
                self.record_voltage_event(
                    "recovered", voltage, frequency, phase
                )

    def maybe_secondary_level(
        self, phase: str, voltage: float, frequency: float, now: float
    ) -> None:
        """Handle warning/critical transition dwell for one optional phase."""

        if not self.alerts_enabled:
            return
        level = self.runtime_voltage_state(voltage)
        if level == self.phase_alert_levels[phase]:
            self.phase_alert_candidates.pop(phase, None)
            return
        candidate = self.phase_alert_candidates.get(phase)
        if candidate is None or candidate[0] != level:
            self.phase_alert_candidates[phase] = (level, now)
            return
        dwell = self.level_dwell(level)
        if now - candidate[1] < dwell:
            return
        self.phase_alert_levels[phase] = level
        self.phase_alert_candidates.pop(phase, None)
        kind = "recovered" if level == "normal" else level
        self.record_voltage_event(kind, voltage, frequency, phase)

    def clear_voltage_event(self, phase: str | None = None) -> None:
        """Remove stale voltage transition state after a confirmed outage."""

        event = self.last_voltage_event
        if phase is not None and event is not None and event[4] != phase:
            return
        self.last_voltage_event = None
        self.storage.delete_meta("last_voltage_event")
        self.storage.delete_meta("voltage_episode")
        self.storage.delete_meta("voltage_status_edit_window_started_at")
        self.storage.delete_meta(RECOVERY_STATUS_STABLE_KEY)
        self.storage.delete_meta(RECOVERY_ROTATION_PENDING_KEY)

    def restore_voltage_event(self) -> None:
        """Restore the latest voltage transition from SQLite metadata."""

        raw = self.storage.get_meta("last_voltage_event")
        if not raw:
            return
        try:
            payload = json.loads(raw)
            self.last_voltage_event = (
                str(payload["kind"]),
                float(payload["voltage"]),
                float(payload["frequency"]),
                float(payload["timestamp"]),
                str(payload.get("phase", "L1")),
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            logger.warning("Ignoring invalid stored voltage event metadata")

    def restore_alert_detectors(self) -> None:
        """Restore confirmed states and restart dwell on fresh samples."""

        for phase in self.active_phases():
            key = f"voltage_detector_{phase}"
            saved = load_json_object(self.storage.get_meta(key))
            event = self.last_voltage_event
            kind = event[0] if event and event[4] == phase else "normal"
            if saved is None:
                # Older databases only remember the last published event.
                level, low = kind, kind == "low"
            else:
                level = saved.get("level")
                low = saved.get("low") is True
            if not isinstance(level, str) or level not in VOLTAGE_ALERT_STATES:
                level = "normal"
            if phase == "L1":
                self.alert_level = level
                self.low_voltage_active = low
            else:
                self.phase_alert_levels[phase] = level
                self.phase_low_active[phase] = low

    def persist_voltage_event(self, payload: dict, phase: str) -> None:
        """Save event text and its confirmed detector state together."""

        if phase == "L1":
            level, low = self.alert_level, self.low_voltage_active
        else:
            level = self.phase_alert_levels[phase]
            low = self.phase_low_active[phase]
        detector = json.dumps({"level": level, "low": low})
        with closing(self.storage.connect()) as db, db:
            self.storage.set_meta(
                "last_voltage_event", json.dumps(payload), db
            )
            self.storage.set_meta(f"voltage_detector_{phase}", detector, db)

    def restore_recovery_stability_timer(self) -> None:
        """Restore the timer for a recovered event from an older version."""

        if self.storage.get_meta(RECOVERY_STATUS_STABLE_KEY):
            return
        event = self.last_voltage_event
        if not event or event[0] != "recovered":
            return
        if not self.storage.get_meta(self.status_message_key()):
            return
        self.storage.set_meta(RECOVERY_STATUS_STABLE_KEY, str(event[3]))

    def restore_voltage_episode(self) -> None:
        """Create episode metadata when upgrading an active older event."""

        if (
            self.storage.get_meta("voltage_episode")
            or not self.last_voltage_event
        ):
            return
        kind, voltage, _, happened_at, phase = self.last_voltage_event
        episode = new_episode(kind, voltage, happened_at, phase)
        raw_start = self.storage.get_meta(
            "voltage_status_edit_window_started_at"
        )
        if raw_start:
            with suppress(ValueError):
                episode["start_at"] = float(raw_start)
        self.storage.set_meta("voltage_episode", json.dumps(episode))

    def update_voltage_episode(
        self, kind: str, voltage: float, happened_at: float, phase: str
    ) -> None:
        """Persist episode detail and compact instability history."""

        raw = self.storage.get_meta("voltage_episode")
        episode = load_json_object(raw)
        episode = update_episode(
            episode,
            kind,
            voltage,
            happened_at,
            phase,
            self.status_edit_window_min * 60,
        )
        self.storage.set_meta("voltage_episode", json.dumps(episode))
        history = load_history(
            self.storage.get_meta("voltage_transition_history")
        )
        history = update_history(history, kind, phase, happened_at)
        self.storage.set_meta(
            "voltage_transition_history", json.dumps(history)
        )

    def instability_transition_count(self, now: float | None = None) -> int:
        """Return recent transitions, or zero before storage is initialized."""

        try:
            raw = self.storage.get_meta("voltage_transition_history")
        except sqlite3.Error:
            return 0
        history = load_history(raw)
        return instability_count(history, now or time.time())

    def voltage_episode_summary(self) -> dict[str, object] | None:
        """Return finalized episode statistics when metadata is available."""

        try:
            raw = self.storage.get_meta("voltage_episode")
        except sqlite3.Error:
            return None
        episode = load_json_object(raw)
        if not episode or not episode.get("finalized_at"):
            return None
        start = float(episode["start_at"])
        end = float(episode["finalized_at"])
        transitions = episode.get("transitions") or []
        stats = self.storage.range_stats(
            start, end, str(episode.get("phase", "L1"))
        )
        zone = ZoneInfo(self.cfg.timezone)
        start_text = datetime.fromtimestamp(start, zone).strftime("%H:%M")
        end_text = datetime.fromtimestamp(end, zone).strftime("%H:%M")
        return {
            "start": start_text,
            "end": end_text,
            "duration": duration_text(end - start, self.language),
            "minimum": fmt(stats["min"]),
            "maximum": fmt(stats["max"]),
            "average": fmt(stats["avg"]),
            "transitions": len(transitions),
            "starts_on_recovery": bool(
                transitions and transitions[0].get("kind") == "recovered"
            ),
            "abnormal": duration_text(
                abnormal_seconds(episode, end), self.language
            ),
        }

    def maybe_finalize_voltage_episode(self) -> None:
        """Finalize the episode and edit the shared status at expiry."""

        episode = load_json_object(self.storage.get_meta("voltage_episode"))
        if not episode or episode.get("finalized_at"):
            return
        deadline = (
            float(episode["start_at"]) + self.status_edit_window_min * 60
        )
        if time.time() < deadline:
            return
        episode["finalized_at"] = deadline
        self.storage.set_meta("voltage_episode", json.dumps(episode))
        current = self.storage.get_meta(self.status_message_key())
        if not self.telegram.enabled or not current:
            return
        text = multiphase_status_text(self)
        if self.graphic_channel_opted_in():
            if not self.update_graphic_status(text):
                logger.warning("Graphic episode summary edit failed")
            return
        if self.legacy_media_guard(text) is not None:
            return
        try:
            self.telegram.edit(
                int(current),
                multiphase_status_text(self),
                chat_id=self.telegram.status_chat_id,
            )
        except Exception as exc:
            if not message_not_modified(exc):
                logger.warning("Telegram episode summary edit failed: {}", exc)

    def track_recovery_stability(self, kind: str, happened_at: float) -> None:
        """Start or cancel the stable-recovery replacement timer."""

        if kind == "recovered":
            self.storage.set_meta(RECOVERY_STATUS_STABLE_KEY, str(happened_at))
            return
        self.storage.delete_meta(RECOVERY_STATUS_STABLE_KEY)

    def all_voltage_phases_normal(self) -> bool:
        """Return true when every configured phase is online and normal."""

        for state in self.phase_states.values():
            snap = state.snapshot()
            if str(snap["connectivity"]) != "online":
                return False
            if snap["voltage"] is None:
                return False
            voltage = float(snap["voltage"])
            if voltage < self.low_voltage_recovery_v:
                return False
            if self.runtime_voltage_level(voltage) != "normal":
                return False
        return True

    def stable_recovery_status_due(self, now: float) -> bool:
        """Return true after 15 unchanged minutes in recovered state."""

        raw = self.storage.get_meta(RECOVERY_STATUS_STABLE_KEY)
        if not raw or not self.last_voltage_event:
            return False
        if self.last_voltage_event[0] != "recovered":
            return False
        try:
            started_at = float(raw)
        except ValueError:
            self.storage.delete_meta(RECOVERY_STATUS_STABLE_KEY)
            return False
        if now - started_at < RECOVERY_STATUS_STABLE_SECONDS:
            return False
        return self.all_voltage_phases_normal()

    def clear_stable_recovery_context(self) -> None:
        """Clear transient recovery text after stable status replacement."""

        self.last_voltage_event = None
        self.storage.delete_meta("last_voltage_event")
        self.storage.delete_meta("voltage_episode")
        self.storage.delete_meta("voltage_status_edit_window_started_at")
        self.storage.delete_meta(RECOVERY_STATUS_STABLE_KEY)

    def maybe_rotate_stable_recovery_status(self) -> None:
        """Replace an unchanged recovery post with a silent current status."""

        if not self.telegram.enabled or not self.stable_recovery_status_due(
            time.time()
        ):
            return
        key = self.status_message_key()
        old_id = self.storage.get_meta(key)
        text = multiphase_status_text(self, include_event_context=False)
        if self.graphic_channel_opted_in():
            if self.publish_graphic_status(text, notify=False):
                self.clear_stable_recovery_context()
                self.finish_voltage_status_update()
            return
        fallback = self.legacy_media_guard(text)
        if fallback is not None:
            if fallback:
                self.clear_stable_recovery_context()
                self.finish_voltage_status_update()
            return
        try:
            new_id = self.send_confirmed_text_post(
                text, key, self.telegram.status_chat_id, notify=False
            )
        except Exception as exc:
            logger.warning(
                "Telegram stable recovery replacement failed: {}", exc
            )
            return
        self.clear_stable_recovery_context()
        self.delete_previous_voltage_status(old_id, new_id)
        self.ensure_status_pinned(new_id)
        self.finish_voltage_status_update()

    def voltage_event_notify_allowed(self, kind: str, now: float) -> bool:
        """Return whether an abnormal status replacement may make sound."""

        if kind == "recovered" or self.telegram.quiet_now():
            return False
        if self.notification_cooldown_min <= 0:
            return True
        raw = self.storage.get_meta("last_voltage_notification_at")
        if not raw:
            return True
        try:
            previous = float(raw)
        except ValueError:
            return True
        return now - previous >= self.notification_cooldown_min * 60

    def restore_voltage_status_window(self) -> None:
        """Reuse recent persisted events when upgrading older installations."""

        key = "voltage_status_edit_window_started_at"
        if self.storage.get_meta(key) is not None:
            return
        if not self.last_voltage_event:
            return
        if not self.storage.get_meta(self.status_message_key()):
            return
        # Older versions already stored the latest event and message ID.
        started_at = self.last_voltage_event[3]
        if 0 <= time.time() - started_at <= self.status_edit_window_min * 60:
            self.storage.set_meta(key, str(started_at))

    def record_voltage_event(
        self,
        kind: str,
        voltage: float,
        frequency: float,
        phase: str = "L1",
    ) -> None:
        """Store a voltage event and replace the shared Telegram status."""

        happened_at = time.time()
        self.last_voltage_event = (
            kind,
            voltage,
            frequency,
            happened_at,
            phase,
        )
        payload = {
            "kind": kind,
            "voltage": voltage,
            "frequency": frequency,
            "timestamp": happened_at,
            "phase": phase,
        }
        self.persist_voltage_event(payload, phase)
        self.track_recovery_stability(kind, happened_at)
        self.update_voltage_episode(kind, voltage, happened_at, phase)
        if not self.telegram.enabled:
            return
        notify = self.voltage_event_notify_allowed(kind, happened_at)
        self.replace_voltage_status(notify, happened_at)

    def maybe_low_voltage_alert(
        self, voltage: float, frequency: float
    ) -> None:
        """Show low-voltage and recovery transitions in the status header."""

        if not self.low_voltage_alert_enabled or not self.telegram.enabled:
            return
        if self.maintenance_active():
            return
        now = time.monotonic()
        if voltage < self.low_voltage_alert_v and not self.low_voltage_active:
            self.low_voltage_candidate_since = (
                self.low_voltage_candidate_since or now
            )
            if now - self.low_voltage_candidate_since < self.alert_dwell:
                return
            self.low_voltage_active = True
            self.record_voltage_event("low", voltage, frequency)
            return
        if voltage >= self.low_voltage_recovery_v:
            self.low_voltage_candidate_since = None
            if self.low_voltage_active:
                self.low_voltage_active = False
                self.record_voltage_event("recovered", voltage, frequency)

    def level_dwell(self, level: str) -> float:
        """Choose warning, critical, or normal-state confirmation time."""

        if level.startswith("warning"):
            return self.warning_dwell
        return self.recovery_dwell if level == "normal" else self.alert_dwell

    def runtime_voltage_level(self, voltage: float) -> str:
        """Classify voltage using live-adjustable alert thresholds."""

        return self.runtime_voltage_state(voltage).split("_", 1)[0]

    def runtime_voltage_state(self, voltage: float) -> str:
        """Classify severity and direction using the active thresholds."""

        if voltage <= self.critical_low:
            return "critical_low"
        if voltage >= self.critical_high:
            return "critical_high"
        if voltage <= self.warning_low:
            return "warning_low"
        if voltage >= self.warning_high:
            return "warning_high"
        return "normal"

    def maybe_alert(self, voltage: float, frequency: float) -> None:
        """Send quiet warning/critical transitions after dwell hysteresis."""

        if (
            not self.alerts_enabled
            or not self.telegram.enabled
            or self.maintenance_active()
        ):
            return
        level = self.runtime_voltage_state(voltage)
        if level == self.alert_level:
            self.alert_candidate = None
            return
        now = time.monotonic()
        if not self.alert_candidate or self.alert_candidate[0] != level:
            self.alert_candidate = (level, now)
            return
        dwell = self.level_dwell(level)
        if now - self.alert_candidate[1] < dwell:
            return
        self.alert_level = level
        self.alert_candidate = None
        kind = "recovered" if level == "normal" else level
        self.record_voltage_event(kind, voltage, frequency)
