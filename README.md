<p align="center">
  <a href="README_EN.md"><img src="https://img.shields.io/badge/🇬🇧_English-0A84FF?style=for-the-badge" alt="English"></a>
  <a href="README_RU.md"><img src="https://img.shields.io/badge/🇷🇺_Русский-3B82F6?style=for-the-badge" alt="Русский"></a>
  <a href="README_UA.md"><img src="https://img.shields.io/badge/🇺🇦_Українська-FFD700?style=for-the-badge" alt="Українська"></a>
</p>

<h1 align="center">⚡ Shelly Voltage Telegram</h1>
<p align="center"><strong>Local-first voltage, outage and power-quality monitoring for Shelly → Telegram.</strong></p>
<p align="center">Read-only by design · SQLite history · Prometheus metrics · Docker · Single-phase and three-phase ready</p>

<p align="center">
  <a href="https://github.com/iSentinel/powerwatch-telegram/releases/latest"><img src="https://img.shields.io/github/v/release/iSentinel/powerwatch-telegram?style=for-the-badge&color=7C3AED" alt="Latest release"></a>
  <a href="https://github.com/iSentinel/powerwatch-telegram/actions/workflows/image.yml"><img src="https://img.shields.io/github/actions/workflow/status/iSentinel/powerwatch-telegram/image.yml?branch=main&style=for-the-badge&label=CI" alt="CI"></a>
  <img src="https://img.shields.io/badge/GHCR-amd64%20%7C%20arm64-2496ED?style=for-the-badge&logo=docker&logoColor=white" alt="GHCR multi-arch">
  <a href="LICENSE"><img src="https://img.shields.io/github/license/iSentinel/powerwatch-telegram?style=for-the-badge&color=22C55E" alt="License"></a>
</p>

<p align="center">📦 <strong>Latest published GitHub Release:</strong> <a href="https://github.com/iSentinel/powerwatch-telegram/releases/latest">Open latest release and download</a> · <a href="https://github.com/iSentinel/powerwatch-telegram/releases">All releases</a></p>

<p align="center">
  <img src="docs/assets/status-card.png" alt="Status card of the bot. All values are invented." width="640">
</p>
<p align="center"><em>Status card of the bot. All values are invented.</em></p>

---

## Telegram menu / Меню Telegram

`/start` opens the bot menu. Status includes voltage and active settings.
Pro EM-50 and other single-phase models show `L`; Pro 3EM shows `L1/L2/L3`.
See [usage and compatibility / справка](docs/TELEGRAM_MENU.md).
The private administrator **Updates** menu checks GitHub Releases without
installing automatically; see [safe updates](docs/UPDATES.md).
Current release: see [GitHub Releases](https://github.com/iSentinel/powerwatch-telegram/releases) and [CHANGELOG](CHANGELOG.md). Publishing a release does not install it anywhere.

## Overview

**Shelly Voltage Telegram** reads voltage and frequency from supported Shelly devices, stores valid measurements, detects confirmed outages and keeps a Telegram status message current.

The project is intentionally **monitor-only**: it does not switch relays, change Shelly configuration or control electrical loads.

<table>
<tr><td>🔒 <b>Read-only Shelly RPC</b></td><td>⚡ Voltage + frequency + quality</td></tr>
<tr><td>🔌 <b>Outage / recovery journal</b></td><td>📱 Telegram status, alerts, charts, CSV</td></tr>
<tr><td>🗄️ <b>SQLite WAL history</b></td><td>📊 Health, readiness, metrics, dashboard</td></tr>
<tr><td>🐳 <b>Hardened Docker runtime</b></td><td>3️⃣ Pro 3EM / 3CT63 ready</td></tr>
</table>

## Status

- Current release: **0.5.39-hw** ([release notes](docs/release-notes-0.5.39-hw.md), [CHANGELOG](CHANGELOG.md)). Verify the signed assets at [GitHub Releases](https://github.com/iSentinel/powerwatch-telegram/releases).
- Hardware-accepted live checkpoint: **0.5.6-hw**. This is the last version whose real outage and recovery transitions were accepted on the physical Shelly Pro EM-50. It is stored in `LIVE_VERSION`. A newer release may already run in production before it becomes the new checkpoint.
- A Telegram Mini App is planned as an optional settings frontend after a public HTTPS endpoint is available; the compact inline menu remains the no-extra-infrastructure fallback.
- Shelly Pro 3EM / Pro 3EM-3CT63 support is implemented and software-tested; physical three-phase validation follows after device installation.

## Supported devices

`Pro EM-50` · `EM Gen3` · `PM Mini Gen3` · `Plus PM Mini` · `Plus 1PM` · `1PM Gen3` · `1PM Gen4` · `1PM Mini Gen3` · `1PM Mini Gen4` · `Pro 3EM / Pro 3EM-3CT63`

The Shelly model is selected from the administrator `/settings` menu. Network addresses and credentials stay in deployment configuration and secret files.

## Architecture

```mermaid
flowchart LR
    S["Shelly meter"] -->|read-only RPC| B["Shelly Voltage Telegram"]
    P["Pro 3EM A/B/C"] -->|one EM.GetStatus| B
    B --> D[("SQLite WAL")]
    B --> T["Telegram"]
    B --> H["health / ready / metrics / dashboard"]
    B --> R["Backups + support bundle"]
```

## Voltage alert status notifications

If a separate bot posts Ukrainian power notices in the same public channel,
set `TELEGRAM_POWER_NOTICE_CHANNEL` to its public username (without `@`)
in the deployment configuration. The graphics mode waits for that cycle's
«Світло з’явилося» post before replacing the voltage card. While the notice
is pending, readings continue to update on the existing card. A later card
that was already confirmed is reused after a restart. Leave the setting
empty for channels that do not publish these notices.

Only a notice for the current recovery counts. It must be the newest power
post in the channel and must be published no more than 5 minutes before
this bot confirmed the recovery (the other bot is often faster while the
Shelly boots). An older «Світло з’явилося» post from an earlier short
recovery is ignored. Notice times up to 1 minute in the future are
accepted, in case the clocks differ a little.

Waiting for the notice is best effort, not a hard rule. This is the policy:
once every phase is online, the bot waits at most
`TELEGRAM_POWER_NOTICE_MAX_WAIT_MIN` minutes (default 15, allowed 1 to 120)
for the notice. If it does not appear, for example because it was never
posted or was deleted from the public page, the bot publishes the new card
without it and logs a warning. A new outage during the wait pauses this
fallback: no "power is back" card is published while any phase is
offline. While it waits,
`/status.json` shows `telegram_status_delivery.recovery_rotation_pending:
true` and `/metrics` shows
`shelly_telegram_status_recovery_rotation_pending 1`.

Low- and high-voltage transitions replace the shared Telegram status message
instead of creating separate alert messages. The new status is published first;
the previous status is deleted only after the replacement succeeds.

The first abnormal status may notify normally. Further abnormal replacements
inside the notification cooldown are silent. Recovery is always silent, and
quiet hours still force every message to be silent. The cooldown is counted
from the last loud voltage status and is not extended by silent replacements.

Default cooldown is 5 minutes. Administrators can select `Off`, `3`, `5`, or
`10` minutes from `/settings`. The value is persisted in SQLite and applies
without a restart. Set `VOLTAGE_NOTIFICATION_COOLDOWN_MIN` to change the
deployment default.

## Faster status updates after a big change

With `TELEGRAM_ADAPTIVE_STATUS_ENABLED=true` the bot updates the status more
often while the voltage of any phase changes: at best every 10 seconds. It is
off by default. See [how to turn it on](docs/ADAPTIVE_STATUS_TIMING.md).

## Warning before a planned outage

Up to 30 minutes before an outage by the schedule the bot writes to the
channel when it starts and ends. It works when the channel shows the schedule,
and can be turned off in `/settings`. See [the details](docs/OUTAGE_NOTICE.md).

## New post when emergency shutdowns begin or end

When YASNO reports that emergency shutdowns began or ended for the group, the
bot sends a new status post and deletes the old one. It works also while the
power is off and Shelly does not answer.
See [the details](docs/EMERGENCY_STATUS.md).

## Schedule and facts in the weekly report

The `/week` report also shows how long the meter did not answer while the
outage schedule planned an outage, and while it promised power. The bot
saves the schedule every day, so the first full week comes seven days after
the update. See [how to read it](docs/TELEGRAM_ADMIN_GUIDE.md#schedule-and-facts).

## 0.5.8 candidate features

- Final voltage-event summary after the fixed edit window: start/end, duration,
  min/max/average voltage from SQLite, transition count, and time outside normal.
- Telegram UI language can be switched at runtime between **RU / UA / EN** and
  is persisted in SQLite.
- `/settings` includes explicit **Test loud**, **Test silent**, and **Test edit**
  checks that do not alter real voltage-alert cooldown state.
- An optional instability indicator appears after four confirmed low/high/normal
  transitions within 15 minutes; transition history survives a restart.

## Install in one command

```bash
curl -fsSL https://raw.githubusercontent.com/iSentinel/powerwatch-telegram/main/scripts/bootstrap.sh | sudo bash
```

Safe dry run:

```bash
curl -fsSL https://raw.githubusercontent.com/iSentinel/powerwatch-telegram/main/scripts/bootstrap.sh \
  | sudo bash -s -- --dry-run --non-interactive
```

Then configure the deployment:

```bash
sudo ./scripts/configure.sh
```

## Telegram commands

The following commands are in the current source. Check the
[CHANGELOG](CHANGELOG.md) to see which release added a command.

```text
/start       /help         /voltage      /status
/today       /minmax       /history      /outages
/quality     /chart        /export       /summary
/events      /week         /device       /health
/settings    /audit        /maintenance
```

The administrator's **private chat** also supports `/preview`,
`/view compact`, `/view detailed`, `/week subscribe`, and
`/week unsubscribe`. These candidate-only controls do not modify
the public channel, are opt-in where applicable, and require a
validated production release before use.

## Container image

```bash
docker pull ghcr.io/isentinel/powerwatch-telegram:v0.5.39-hw
```

Published for `linux/amd64` and `linux/arm64` with SBOM/provenance metadata.

## Documentation

Troubleshooting: [Shelly online in the app, but offline in Telegram](docs/SHELLY_CONNECTIVITY.md).

- 🇬🇧 [English documentation](README_EN.md)
- 🇷🇺 [Русская документация](README_RU.md)
- 🇺🇦 [Українська документація](README_UA.md)
- 🔐 [Telegram administrator guide](docs/TELEGRAM_ADMIN_GUIDE.md)
- 🖥️ [Local web page with a chart](docs/WEB_PAGE.md)
- 📟 [Power summary for a status panel or a display](docs/POWER_SUMMARY.md)
- 💾 [Read-only backup validation](docs/BACKUP_VALIDATION.md)
- 🧪 [Offline backup restoration rehearsal (staged source)](docs/BACKUP_VALIDATION.md#offline-restoration-rehearsal-candidate-source-only)
- 🛠️ [Scripts index: what each script does](scripts/README.md)
- 🧪 [Acceptance guides](docs/qa/README.md)
- 🧪 [Hardware validation](HARDWARE_VALIDATION.md)
- 📝 [Changelog](CHANGELOG.md)


---

<p align="center"><strong>Monitor power. Keep history. Get notified. Never control the load.</strong></p>

### Telegram status message

The edit window is configured in administrator `/settings`: 3, 5 or 10 minutes, with 10 minutes as the default (`VOLTAGE_STATUS_EDIT_WINDOW_MIN`). Its deadline starts with the first published voltage event. Low voltage, high voltage, recovery and repeated transitions within that deadline edit the same message, including after recovery. Edits do not extend the deadline. After expiry, the next transition publishes a new post, then unpins and deletes the previous post.

The audible notification cooldown is a separate setting. Editing a message is silent and does not change the last audible notification time. Quiet hours still apply to new posts. SQLite metadata preserves the setting, message ID and original deadline across restarts. Older databases use the configured default and reuse a recent stored voltage event when available; existing history is retained.


### Telegram status Design Polish v5 (source-only candidate)

The proposed Docker image installs Debian's Inter and Noto Sans font
packages and Pillow 11.3.x. It enables TELEGRAM_GRAPHIC_STYLE=v5, a
FreeType anti-aliased renderer with double-resolution Lanczos downsampling
to 960x800. No font installation is needed on the production host.
Design Polish v5.1 restores the detailed YASNO schedule: 24 labelled hours
in a 6-by-4 grid, independently colored half-hour segments, a clear
current-interval outline, and up to six chronological text rows showing
outage/supply start, end and duration (plus overflow count when needed).
This schedule is a forecast, not a measurement of mains availability.
The dependency-free v4 bitmap renderer remains available through
TELEGRAM_GRAPHIC_STYLE=v4. Unknown values fail closed.

For offline QA outside Docker, install Pillow into an isolated virtual
environment and use TELEGRAM_V5_FONT_ROOT to point at a separately
extracted copy of these licensed fonts. A generated preview is not proof
of Telegram recipient-visible acceptance and does not authorize public
status photo conversion or production deployment.
