"""Write the reports that people ask for in Telegram.

`Reports` is a part of the `Monitor` class of `app.py`, kept in its own
file. It reads the saved measurements and turns them into texts: voltage
quality, lost connections, daily and weekly summary, recent events, state
of the meter and of the backup. It also sends the reports that are due at
a set time.
"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from loguru import logger

from advanced_features import (
    backup_health,
    format_stamp,
    outage_history,
    quality_stats,
)
from dtek_schedule import format_schedule
from message_text import (
    connectivity_timeline_events,
    daily_phase_report_line,
    format_time,
    localized_clock_skew,
    phase_line,
    report_period_line,
    voltage_timeline_events,
    weekly_phase_lines,
)
from telegram_i18n import duration_text, tr


def private_weekly_due_key(local_time: datetime) -> str | None:
    """Return the ISO week only on Sunday at or after 20:00 local."""

    if local_time.weekday() != 6 or (local_time.hour, local_time.minute) < (
        20,
        0,
    ):
        return None
    week = local_time.isocalendar()
    return f"{week.year}-W{week.week:02d}"


class Reports:
    """The reports part of `Monitor`: texts and reports sent on time."""

    def quality_text(self, phase: str = "L1", hours: int = 24) -> str:
        """Render localized voltage-quality statistics."""

        q = quality_stats(
            self.cfg.database_path,
            phase,
            time.time() - hours * 3600,
            self.cfg.warning_low,
            self.cfg.critical_low,
            self.cfg.warning_high,
        )
        lang = self.language
        label = self.phase_label(phase)
        return "\n".join(
            [
                tr(lang, "quality_title", phase=label, hours=hours),
                tr(lang, "quality_samples", value=q["samples"]),
                tr(
                    lang,
                    "quality_below",
                    voltage=self.cfg.warning_low,
                    value=q["below_warning"],
                ),
                tr(
                    lang,
                    "quality_below",
                    voltage=self.cfg.critical_low,
                    value=q["below_critical"],
                ),
                tr(
                    lang,
                    "quality_above",
                    voltage=self.cfg.warning_high,
                    value=q["above_warning"],
                ),
                tr(lang, "quality_bad", value=q["bad_pct"]),
            ]
        )

    def outage_history_text(self, phase: str = "L1") -> str:
        """Render Shelly connectivity gaps, not proven power outages."""

        try:
            rows = outage_history(self.cfg.database_path, phase, 10)
        except sqlite3.Error:
            return self.outage_fallback_text(phase)
        if not rows:
            return tr(
                self.language, "no_outages", phase=self.phase_label(phase)
            )
        lines = [
            tr(self.language, "outages_title", phase=self.phase_label(phase))
        ]
        now = time.time()
        for start, end in rows:
            duration = (end or now) - start
            state = (
                tr(self.language, "outage_now")
                if end is None
                else duration_text(duration, self.language)
            )
            lines.append(f"{format_stamp(start, self.cfg.timezone)} — {state}")
        lines.append(tr(self.language, "outage_interpretation"))
        return "\n".join(lines)

    def outage_fallback_text(self, phase: str) -> str:
        """Render daily outage totals if detailed history is unavailable."""

        stats = self.storage.outage_stats(time.time(), phase)
        lang = self.language
        return "\n".join(
            [
                tr(lang, "outage_count_today", count=stats["count"]),
                tr(
                    lang,
                    "outage_unavailable",
                    duration=duration_text(float(stats["duration"]), lang),
                ),
                tr(
                    lang,
                    "outage_boundaries",
                    failures=self.cfg.offline_after_failures,
                    successes=self.cfg.recovery_after_successes,
                ),
                tr(lang, "outage_interpretation"),
            ]
        )

    def daily_summary_text(self) -> str:
        """Render localized three-phase daily operational summary."""

        now = time.time()
        local = datetime.fromtimestamp(now, ZoneInfo(self.cfg.timezone))
        since = local.replace(
            hour=0, minute=0, second=0, microsecond=0
        ).timestamp()
        lines = [
            tr(self.language, "summary_title"),
            report_period_line(
                self.language, "summary_period", since, now, self.cfg.timezone
            ),
        ]
        has_loss = False
        for phase in self.active_phases():
            if not self.phase_configured(phase):
                lines.append(
                    tr(self.language, "summary_unconfigured", phase=phase)
                )
                continue
            phase_line, phase_loss = daily_phase_report_line(
                self, phase, since, now
            )
            lines.append(phase_line)
            has_loss = has_loss or phase_loss
        key = (
            "outage_interpretation"
            if has_loss
            else "summary_connection_notice"
        )
        lines.append(tr(self.language, key))
        lines.append(tr(self.language, "summary_observation_notice"))
        return "\n".join(lines)

    def weekly_summary_text(self) -> str:
        """Render a read-only quality digest for the previous seven days."""

        now = time.time()
        since = now - 7 * 86400
        lines = [tr(self.language, "weekly_title")]
        lines.append(
            report_period_line(
                self.language, "weekly_period", since, now, self.cfg.timezone
            )
        )
        for phase in self.active_phases():
            if not self.phase_configured(phase):
                lines.append(
                    tr(self.language, "summary_unconfigured", phase=phase)
                )
                continue
            lines.extend(weekly_phase_lines(self, phase, since, now))
        lines.extend(self.schedule_comparison_lines(since, now))
        lines.append(tr(self.language, "weekly_notice"))
        return "\n".join(lines)

    def event_timeline_text(self) -> str:
        """Display bounded recent events with an explicit history limit."""

        with self.config_lock:
            now = time.time()
            since = now - 86400
            rows = voltage_timeline_events(self, since, now)
            rows.extend(connectivity_timeline_events(self, since, now))
            rows.sort(key=lambda row: row[0], reverse=True)
            lines = [tr(self.language, "events_title")]
            if not rows:
                lines.append(tr(self.language, "events_empty"))
            else:
                lines.extend(text for _, text in rows[:20])
            lines.append(tr(self.language, "events_notice"))
            return "\n".join(lines)

    def maybe_daily_summary(self) -> None:
        """Post one daily summary after the configured local time."""

        if not self.daily_summary_enabled or not self.telegram.enabled:
            return
        now = datetime.now(ZoneInfo(self.cfg.timezone))
        day = now.date().isoformat()
        due = (now.hour, now.minute) >= (
            self.daily_summary_hour,
            self.daily_summary_minute,
        )
        if not due or day == self.last_summary_day:
            return
        attempt = time.monotonic()
        if attempt - self.last_summary_attempt < 300.0:
            return
        self.last_summary_attempt = attempt
        self.telegram.send(
            self.daily_summary_text(), chat_id=self.telegram.status_chat_id
        )
        self.last_summary_day = day
        self.storage.set_meta("daily_summary_day", day)

    def maybe_weekly_private_reports(
        self, local_time: datetime | None = None
    ) -> None:
        """Send due opt-in reports only to authorized private chats."""

        if not self.telegram.enabled:
            return
        local = local_time or datetime.now(ZoneInfo(self.cfg.timezone))
        week_key = private_weekly_due_key(local)
        if week_key is None:
            return
        for admin_id in self.cfg.telegram_admin_user_ids:
            user_id = str(admin_id)
            try:
                self.send_due_private_weekly(user_id, week_key)
            except Exception as exc:
                logger.warning(
                    "Private weekly report failed: {}", type(exc).__name__
                )

    def send_due_private_weekly(self, user_id: str, week_key: str) -> None:
        """Send at most one successful weekly digest per administrator."""

        enabled = f"telegram_weekly_private_enabled_{user_id}"
        delivered = f"telegram_weekly_private_sent_{user_id}"
        if self.storage.get_meta(enabled) != "1":
            return
        if self.storage.get_meta(delivered) == week_key:
            return
        now = time.monotonic()
        if now - self.weekly_digest_attempts.get(user_id, -3600) < 3600:
            return
        self.weekly_digest_attempts[user_id] = now
        self.telegram.send(
            self.weekly_summary_text(), notify=False, chat_id=user_id
        )
        self.storage.set_meta(delivered, week_key)

    def device_health_text(self) -> str:
        """Render read-only device health for configured phases."""

        lines = [tr(self.language, "device_title")]
        for phase in self.active_phases():
            if not self.phase_configured(phase):
                lines.append(
                    tr(self.language, "device_unconfigured", phase=phase)
                )
                continue
            try:
                info = self.phase_clients[phase].device_health()
                skew = info.get("time_skew_sec")
                skew_text = localized_clock_skew(self.language, skew)
                lines.append(
                    tr(
                        self.language,
                        "device_details",
                        phase=self.phase_label(phase),
                        model=info.get("model"),
                        firmware=info.get("firmware"),
                        uptime=info.get("uptime"),
                        skew=skew_text,
                    )
                )
            except Exception as exc:
                lines.append(
                    tr(
                        self.language,
                        "device_offline",
                        phase=self.phase_label(phase),
                        error=type(exc).__name__,
                    )
                )
        return "\n".join(lines)

    def backup_health_text(self) -> str:
        """Render backup and SQLite health for diagnostics."""

        info = backup_health(self.cfg.backup_dir)
        if info["status"] != "ok":
            return tr(self.language, "backup_missing")
        stamp = format_stamp(float(info["mtime"]), self.cfg.timezone)
        size = int(info["size"]) // 1024
        return tr(
            self.language,
            "backup_ok",
            stamp=stamp,
            size=size,
            integrity=self.storage.integrity(),
        )

    def audit_text(self) -> str:
        """Render recent admin changes without exposing secrets."""

        lines = [tr(self.language, "audit_title")]
        for ts, user, setting, old, new in self.storage.audit_recent(10):
            stamp = format_stamp(float(ts), self.cfg.timezone)
            lines.append(f"{stamp} · {user} · {setting}: {old} → {new}")
        return "\n".join(lines)

    def schedule_text(self) -> str:
        """Render an optional, read-only DTEK forecast."""

        return format_schedule(
            self.language,
            self.cfg.dtek_region,
            self.cfg.dtek_group,
        )

    def health_text(self) -> str:
        """Render health for active voltage lines and the latest backup."""

        with self.config_lock:
            phases = "; ".join(
                phase_line(self, phase) for phase in self.active_phases()
            )
            return tr(
                self.language,
                "service_ok",
                phases=phases,
                backup=self.backup_health_text(),
            )

    def history_text(self, phase: str = "L1") -> str:
        """Render localized recent measurements for one phase."""

        lines = [
            tr(self.language, "history_title", phase=self.phase_label(phase))
        ]
        for ts, voltage, frequency in self.storage.recent(12, phase):
            stamp = format_time(ts, self.cfg).split()[1]
            unit_v = tr(self.language, "unit_voltage")
            unit_f = tr(self.language, "unit_frequency")
            lines.append(
                f"{stamp} — {voltage:.1f} {unit_v} / {frequency:.2f} {unit_f}"
            )
        return "\n".join(lines)
