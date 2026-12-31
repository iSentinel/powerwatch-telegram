<p align="center">
  <a href="README.md"><img src="https://img.shields.io/badge/🇬🇧_English-0A84FF?style=for-the-badge" alt="English"></a>
  <a href="README_RU.md"><img src="https://img.shields.io/badge/🇷🇺_Русский-3B82F6?style=for-the-badge" alt="Русский"></a>
  <a href="README_UA.md"><img src="https://img.shields.io/badge/🇺🇦_Українська-FFD700?style=for-the-badge" alt="Українська"></a>
</p>

<h1 align="center">⚡ Shelly Voltage Telegram</h1>
<p align="center"><strong>Local-first voltage, outage and power-quality monitoring for Shelly devices with Telegram status and alerts.</strong></p>

<p align="center">
  <a href="https://github.com/iSentinel/powerwatch-telegram/releases/latest"><img src="https://img.shields.io/github/v/release/iSentinel/powerwatch-telegram?style=for-the-badge&color=7C3AED" alt="Latest release"></a>
  <a href="https://github.com/iSentinel/powerwatch-telegram/actions/workflows/image.yml"><img src="https://img.shields.io/github/actions/workflow/status/iSentinel/powerwatch-telegram/image.yml?branch=main&style=for-the-badge&label=CI" alt="CI"></a>
  <img src="https://img.shields.io/badge/GHCR-amd64%20%7C%20arm64-2496ED?style=for-the-badge&logo=docker&logoColor=white" alt="GHCR multi-arch">
  <img src="https://img.shields.io/badge/Python-3.11--3.13-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python">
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
Current release: see [GitHub Releases](https://github.com/iSentinel/powerwatch-telegram/releases) and [CHANGELOG](CHANGELOG.md). Publishing a release does not install it anywhere.

## What it does

**Shelly Voltage Telegram** continuously reads voltage and frequency from supported Shelly meters, stores valid measurements in SQLite, detects confirmed outages, and keeps a Telegram status message up to date.

The service is designed as a **monitor only**. It does not switch relays, change Shelly configuration, or control electrical loads.

| | |
| --- | --- |
| 🔒 **Read-only** | Uses Shelly status RPC calls only. No control RPC is sent. |
| ⚡ **Voltage monitoring** | Voltage, frequency, min/max/average, history and quality statistics. |
| 🔌 **Outage tracking** | Hysteresis, outage journal, recovery duration and stable Telegram state. |
| 📱 **Telegram** | Stable status post, alerts, charts, CSV export and admin settings. |
| 📊 **Observability** | `/health`, `/ready`, `/status.json`, `/metrics`, local dashboard. |
| 🗄️ **SQLite WAL** | Durable history, settings, audit log and outage records. |
| 🐳 **Docker** | Hardened non-root container, Compose, systemd integration and backups. |
| 3️⃣ **Three-phase ready** | Native Pro 3EM/3CT63: L1/L2/L3; single-phase models: L. |

## Project status

- **Current release: `0.5.38-hw`** ([release notes](docs/release-notes-0.5.38-hw.md), [CHANGELOG](CHANGELOG.md)). Verify the signed assets at [GitHub Releases](https://github.com/iSentinel/powerwatch-telegram/releases).
- **Hardware-accepted live checkpoint: `0.5.6-hw`**. The last version whose real outage and recovery transitions were accepted on the physical Shelly Pro EM-50 (file `LIVE_VERSION`). A newer release may already run in production before it becomes the new checkpoint.
- Mini App support is planned after HTTPS is available.
- Native Shelly Pro 3EM / Pro 3EM-3CT63 support is software-tested; physical three-phase validation follows after device installation.

## Supported Shelly models

The model can be selected from the administrator `/settings` menu. Network addresses and credentials stay outside Telegram in `.env` and secret files.

| Shelly model | Phases | Read-only RPC |
| --- | ---: | --- |
| Pro EM-50 | 1 | `EM1.GetStatus` |
| EM Gen3 | 1 | `EM1.GetStatus` |
| PM Mini Gen3 | 1 | `PM1.GetStatus` |
| Plus PM Mini | 1 | `PM1.GetStatus` |
| Plus 1PM | 1 | `Switch.GetStatus` |
| 1PM Gen3 | 1 | `Switch.GetStatus` |
| 1PM Gen4 | 1 | `Switch.GetStatus` |
| 1PM Mini Gen3 | 1 | `Switch.GetStatus` |
| 1PM Mini Gen4 | 1 | `Switch.GetStatus` |
| Pro 3EM / Pro 3EM-3CT63 | 3 | `EM.GetStatus` |

> **Important:** PM Mini and 1PM devices are inline devices and must only be used within their electrical ratings. For whole-home or three-phase measurement, a CT-based Shelly meter is usually the better choice.

## Architecture

```mermaid
flowchart LR
    S1[Shelly meter / L1] -->|read-only RPC| BOT["Shelly Voltage Telegram"]
    P3[Pro 3EM / 3CT63] -->|A/B/C in one EM.GetStatus| BOT
    BOT --> DB[("SQLite WAL")]
    BOT --> TG["Telegram Bot API"]
    BOT --> HTTP["health / ready / metrics / dashboard"]
    BOT --> BK["Backups + support bundle"]
```

For a Pro 3EM in `triphase` mode, one polling cycle maps phase **A → L1**, **B → L2**, **C → L3** with the same local timestamp.

## Voltage alert status notifications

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

## Quick install

### One-line install

```bash
curl -fsSL https://raw.githubusercontent.com/iSentinel/powerwatch-telegram/main/scripts/bootstrap.sh | sudo bash
```

### Safe dry run

```bash
curl -fsSL https://raw.githubusercontent.com/iSentinel/powerwatch-telegram/main/scripts/bootstrap.sh \
  | sudo bash -s -- --dry-run --non-interactive
```

### Manual install

```bash
git clone https://github.com/iSentinel/powerwatch-telegram.git
cd powerwatch-telegram
sudo ./scripts/install.sh
```

The installer preserves existing `.env`, secret files, SQLite data and backups during updates.

## First configuration

Use the secure configurator:

```bash
sudo ./scripts/configure.sh
```

It configures the Shelly host/model, Telegram control chat, optional status channel and administrator IDs. Passwords and the bot token are stored in dedicated secret files.

Example configuration:

```text
SHELLY_METER_TYPE=pro_em50
SHELLY_HOST=<shelly-address>
TELEGRAM_CHAT_ID=<private-control-chat>
TELEGRAM_STATUS_CHAT_ID=<status-channel>
TELEGRAM_ADMIN_USER_IDS=<telegram-user-id>
```

For Pro 3EM / 3CT63:

```text
SHELLY_METER_TYPE=pro3em
SHELLY_HOST=<pro-3em-address>
```

## Telegram experience

The bot separates the **private control chat** from the optional **status channel**. Commands and administrator settings stay private; the stable voltage status can live in a channel.

When a confirmed outage recovers, the old outage-era status post is deleted and a fresh online status post is created. Its new `message_id` is persisted for future edits.

Available commands include:

```text
/start       /help         /voltage      /status
/today       /minmax       /history      /outages
/quality     /chart        /export       /summary
/device      /health       /settings     /audit
/maintenance
```

Useful examples:

```text
/chart L1 24
/export L1 24
/quality L1 24
/maintenance 60
/maintenance off
```

## Monitoring rules

- Default polling interval: **10 seconds**.
- Default offline confirmation: **3 failed polls**.
- Default recovery confirmation: **2 successful polls**.
- Invalid/unavailable readings are **not stored as fake `0 V` samples**.
- Raw history retention is configurable; hourly aggregates are created before pruning.
- Low-voltage thresholds are configurable; L1/L2/L3 low/recovery events are shown in the stable status header instead of separate private messages.
- Warning/critical thresholds are user settings, not claimed electrical-code limits.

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

## HTTP endpoints

The local HTTP service is read-only:

```bash
curl http://127.0.0.1:8080/health
curl http://127.0.0.1:8080/ready
curl http://127.0.0.1:8080/status.json
curl http://127.0.0.1:8080/metrics
```

When a phase is `starting` or `offline`, current Prometheus voltage and
frequency metrics are exported as `NaN` instead of repeating the last good
sample. During `recovering` and `online`, the newest valid sample is exported.

Dashboard:

```text
http://127.0.0.1:8080/dashboard
```

The page shows the voltage now, a chart of the last 24 hours and the latest connection losses, see [the web page guide](docs/WEB_PAGE.md).

The local dashboard follows the same rule: offline/starting phase cards show no current voltage; recovering/online cards show the newest valid sample.
Telegram stable status also hides last-good V/Hz while the phase is offline; the diagnostic `/health` endpoint still retains the last valid sample together with explicit connectivity state.

## Diagnostics and backups

For local network and stale Telegram status issues, see [Shelly connectivity troubleshooting](docs/SHELLY_CONNECTIVITY.md).

```bash
# Shelly + SQLite + Telegram diagnostic check
docker exec shelly-voltage-bot python /app/app.py doctor

# 24-hour report
./scripts/soak-report.py --hours 24 --json

# Capture the current outage before power returns
./scripts/recovery-acceptance.py \
  --db /var/lib/shelly-voltage/voltage.sqlite3 \
  baseline --output recovery-baseline.json

# Verify the same outage after power returns
./scripts/recovery-acceptance.py \
  --db /var/lib/shelly-voltage/voltage.sqlite3 \
  verify --baseline recovery-baseline.json

# Run the single read-only pre-promotion gate
./scripts/promotion-check.py --baseline recovery-baseline.json

# Online SQLite backup
./scripts/backup.sh

# Offline backup restoration rehearsal (candidate source only)
python scripts/restore-drill.py --help
python scripts/restore-drill.py --backup-dir /var/backups/shelly-voltage --count 3 --jsonl

# Redacted support bundle
./scripts/support-bundle.sh

# Validate rollback
sudo ./scripts/rollback.sh --dry-run
```

Recovery verification and promotion JSON keep deployment-specific connection errors and raw Telegram status message IDs out of operator reports.
New recovery baselines store a SHA-256 fingerprint of the Telegram status message ID instead of the raw ID. Existing legacy baselines remain supported.

All user-facing scripts provide `-h` / `--help`.

## Security

- Runs as non-root UID `10001`.
- Read-only container root filesystem.
- Linux capabilities dropped.
- `no-new-privileges` enabled.
- PID and memory limits in Compose.
- HTTP port bound to localhost by default.
- Secret files use restrictive permissions.
- `.env`, `secrets/`, SQLite data and validation evidence are excluded from public release archives.
- Support bundles redact secret-like fields.
- Shelly HTTP Digest authentication is supported.
- The project never needs Shelly Cloud, MQTT, Home Assistant, Zigbee or an ESP32.

> Do not expose Shelly RPC directly to the public Internet.

## Container image

Release image:

```bash
docker pull ghcr.io/isentinel/powerwatch-telegram:v0.5.38-hw
```

The release image is multi-architecture (`linux/amd64`, `linux/arm64`) and is published with SBOM/provenance metadata. Versioned GHCR images remain keylessly signed with Sigstore Cosign.


## Roadmap

- physical validation with **Shelly Pro 3EM-3CT63**;
- continued installer and upgrade-path hardening;
- maintainability audit and modularization without changing monitor behavior.

See [`HARDWARE_VALIDATION.md`](HARDWARE_VALIDATION.md) for detailed engineering status.

## License

See [`LICENSE`](LICENSE).

---

<p align="center">
  <strong>Monitor power. Keep history. Get notified. Never control the load.</strong>
</p>

## Development quality gate

Run the same pinned quality checks used by GitHub CI:

```bash
./scripts/quality.sh
```

The command requires Ruff 0.14.2 and fails closed if Ruff is missing or a different version is installed.

### Telegram status message

The edit window is configured in administrator `/settings`: 3, 5 or 10 minutes, with 10 minutes as the default (`VOLTAGE_STATUS_EDIT_WINDOW_MIN`). Its deadline starts with the first published voltage event. Low voltage, high voltage, recovery and repeated transitions within that deadline edit the same message, including after recovery. Edits do not extend the deadline. After expiry, the next transition publishes a new post, then unpins and deletes the previous post.

The audible notification cooldown is a separate setting. Editing a message is silent and does not change the last audible notification time. Quiet hours still apply to new posts. SQLite metadata preserves the setting, message ID and original deadline across restarts. Older databases use the configured default and reuse a recent stored voltage event when available; existing history is retained.

## 0.5.8 candidate features

The candidate adds a finalized voltage-event summary, persistent RU/UA/EN Telegram UI selection, explicit loud/silent/edit notification tests, and a restart-persistent unstable-grid indicator triggered by four confirmed state transitions in 15 minutes. Test notifications never advance the real voltage-alert sound cooldown.

