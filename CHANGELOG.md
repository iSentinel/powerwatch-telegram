## 0.5.39-hw - local web page with a chart, meter and disk warnings

- The local web page `/dashboard` now speaks the language of the bot and shows
  a chart of the last 24 hours, the voltage by hour and the latest connection
  losses of each phase. It has a dark theme and fits a phone. See
  `docs/WEB_PAGE.md`.
- New read-only address `/api/v1/power/summary` with the current voltage of
  each phase, for a status panel or a display. See `docs/POWER_SUMMARY.md`.
- When the clock of the server is set back, a reading with a time in the
  future is no longer shown as current on the local pages of the bot.
- The bot notices when a read of the meter hangs. If the answer of Shelly
  came in tiny pieces, the bot could wait for it without end and keep showing
  "online". Now this counts as a failed read, and an answer that took too long
  is not used.
- Administrators get a private message when less than 300 MB are free on the
  disk with the database, at most once a day. On a full disk the bot stops.

## 0.5.38-hw - second schedule source and repeated connection notices

- Repeat a notice about a lost or restored connection to Shelly when Telegram
  does not take it. The notice used to be lost. It now also survives a restart
  and, when it is late, says when the event happened. See
  `docs/CONNECTIVITY_SEMANTICS.md`.
- A Telegram error during such a notice for phase L2 or L3 no longer stops
  the bot.
- Take the DTEK schedule from SvitloPulse when the copy on GitHub does not
  answer or has no hours for today. The number of your outage group is then
  sent to that site. See `docs/OUTAGE_SCHEDULE_SOURCES.md`.

## 0.5.37-hw - schedule and emergency mark stay on the card

- Keep the DTEK schedule of today on the card and in the text status when it
  cannot be checked for more than two hours, or when the source removes its
  hours. The bot used to hide it. It is now marked as old, with the time of
  the last check, and sends no outage warnings. See
  `docs/TELEGRAM_GRAPHIC_V5.md`.
- Download the DTEK schedule from the new address of the project
  `uapowerguardkit/outage-data-ua`.
- Keep the emergency mark on the card during long emergency shutdowns. The
  bot used to drop the YASNO answer 36 hours after its last change, even
  when YASNO still reported the shutdowns for today.
- Check that Telegram answers before sending a new status post. If it does
  not, the bot waits and sends nothing. This makes it less likely that a
  post is left unconfirmed and new posts stop until `/status_reconcile`.
- `signed-forward-cutover.py` now updates a bot that has the optional start
  guard `10-update-guard.conf`. Until now it refused every addition to the
  service. A changed guard and any other addition are still refused. See
  `docs/UPDATES.md`.

## 0.5.36-hw - safer update and return to the previous version

- The project has a new name, `powerwatch-telegram`. Release archives and
  container images have it too.
- Set `YASNO_GROUP` to your own outage group. The value used when it is
  missing has changed and is only an example.
- `signed-forward-cutover.py` can now return to a release with other bot
  code. It first starts the older release for 30 seconds on a copy of the
  database, without network and passwords, and refuses the return if this
  fails or changes the saved history. Until now it always refused. See
  `docs/SIGNED_ROLLBACK_PREFLIGHT.md`.
- The bot starts by itself when the power fails in the middle of an update
  with `signed-forward-cutover.py`. It used to stay off until someone ran
  `recover`. Depending on the moment, the previous or the new release
  starts. See `docs/UPDATES.md`.
- `signed-forward-cutover.py` now finds two problems before it stops the
  bot, and not after the switch: the status photo is in another channel
  than `TELEGRAM_STATUS_CHAT_ID`, or the folder with the public version is
  a link left by an old systemd setup. See `docs/UPDATES.md`.
- Send a new status post when YASNO reports that emergency shutdowns began
  or ended, and delete the old one. It works also while the power is off
  and the meter does not answer. See `docs/EMERGENCY_STATUS.md`.
- Send a new picture card also after a notice about an emergency outage from
  another bot in the channel `TELEGRAM_POWER_NOTICE_CHANNEL`.

## 0.5.35-hw - warning before a planned outage, schedule and facts in the weekly report

- Warn the channel up to 30 minutes before an outage starts by the
  schedule. It is on when the channel shows the schedule, and can be
  turned off in `/settings` or with `TELEGRAM_OUTAGE_NOTICE_ENABLED=false`.
  During emergency shutdowns the message says that the schedule may not
  apply. Nothing is sent with an old schedule or while the meter does not
  answer. See `docs/OUTAGE_NOTICE.md`.
- Compare the outage schedule with the lost connection in the `/week`
  report: how long the meter did not answer while an outage was planned
  and while power was planned. The bot now saves the schedule of the last
  eight days in its database, so the first report after the update covers
  only the days since then.
- Add `TELEGRAM_ADAPTIVE_STATUS_ENABLED` (off by default). When it is on,
  the bot tries to update the status 10 seconds after the last update if
  a phase was lost, came back, changed its voltage level or moved by 5 V,
  after 15 seconds if it moved by 2 V, and otherwise every
  `TELEGRAM_UPDATE_INTERVAL_SEC`.
  Every phase counts, not only L1. `TELEGRAM_MIN_EDIT_INTERVAL_SEC` stays
  the shortest gap, so set it to 10 to get the 10 seconds.
- Send the first status without a delay when the bot starts within seconds
  after the computer. It used to wait until the computer had been running
  for `TELEGRAM_MIN_EDIT_INTERVAL_SEC`.
- Move the local web pages (`/health`, `/ready`, `/metrics` and
  `/dashboard`) into `health_server.py`, the settings menu into
  `settings_menu.py` and the check commands (`probe`, `doctor` and the
  others) into `self_checks.py`. The message texts are now in
  `message_text.py`, the data for the picture card in
  `schedule_preview.py` and the state of a phase in `runtime_state.py`.
  The reports are now in `reports.py`, the answers to commands in
  `telegram_commands.py`, the status post in `status_publisher.py` and
  the voltage warnings in `voltage_events.py`.
  The code is moved without changes, and nothing changes for the user.

## 0.5.34-hw - meter read in its own thread, schedule grid readable without color

- Wait for the public power-on notice of another bot before replacing the
  card after an outage, when `TELEGRAM_POWER_NOTICE_CHANNEL` names its
  channel. When every phase is online and
  `TELEGRAM_POWER_NOTICE_MAX_WAIT_MIN` minutes (15 by default) have
  passed since the recovery, the bot tries to publish the card without
  that notice. Without a channel name nothing changes.
- Read the outage schedule settings (`YASNO_*`, `COMMUNITY_OUTAGE_*`,
  `DTEK_REGION`, `DTEK_GROUP`) and the picture card switches
  (`TELEGRAM_YASNO_STATUS_ENABLED`, `TELEGRAM_GRAPHIC_CHANNEL_ENABLED`,
  `TELEGRAM_GRAPHIC_OWNER_APPROVED`) and the wait for the public power-on
  notice (`TELEGRAM_POWER_NOTICE_*`) into `Config` at start, like every
  other setting. The names, defaults and meaning of the variables are
  unchanged.
- Read the meter in a separate thread. A slow Telegram answer used to
  hold the whole loop for up to 30 seconds per request, and no
  measurement was taken during that time. Now the meter is read on
  schedule, the answers wait in a queue, and each one is stored with the
  time it was read. A slow Telegram no longer leaves gaps in the history,
  and an outage starts and ends at the right time.
- The queue holds 360 answers, one hour at the default poll interval. If
  the main loop is stuck longer than that, new answers are thrown away,
  so the history then does get a gap. Such answers are logged and counted
  in `/metrics` as `shelly_meter_readings_dropped_total`.
- Move the settings (`Config`, `load_config` and the checks of the
  values) into `app_config.py` and the Shelly clients into
  `shelly_client.py`. The code is moved without changes, `app.py` is
  650 lines shorter, and nothing changes for the user.
- Move the database code into `storage.py` and the Telegram requests with
  their errors into `telegram_client.py`, again without changes to the
  code itself.
- Refuse a signed source archive of 0.5.34 or newer that lacks
  `app_config.py`, `shelly_client.py`, `storage.py`,
  `telegram_client.py` or `telegram_power_notice.py`, because the bot
  cannot start without them. Archives of older releases
  do not have these files and are still accepted for a rollback.
- Mark outages in the hourly grid of the picture card with slanted lines,
  not only with color. The legend and the list of periods show the same
  signs instead of a circle, a square and a ring.
- Show where the state changes in the middle of an hour: the hour label
  no longer covers the lower part of its tile.
- Draw the grid in quiet colors during emergency shutdowns, when the
  schedule may not apply.
- Replace technical names on the card with plain words: "Voltage sensor"
  instead of "SHELLY · L1 / L2 / L3" and "unofficial copy" instead of
  "outage-data-ua".

## 0.5.33-hw - daily database maintenance on large histories, readable card

- Summarize measurements by hour in six-hour steps and continue from the
  newest stored summary. The old single query sorted the whole table in
  the container's 16 MB `/tmp` and failed with "database or disk is full"
  once the history passed about 600 000 rows, so daily maintenance never
  finished.
- Write the SQLite error text of a failed background job to the log, not
  only the error type. Other errors still log the type alone.
- Count failed background jobs in `/metrics` as
  `shelly_periodic_job_failures_total{job="..."}`.
- Send administrators one private message when a background job fails
  three times in a row. An hour without a failure ends the row.
- Draw every text of the picture card at 24 px or larger, so it stays
  readable when Telegram shrinks the card on a phone. The list of periods
  now has two columns, and each state has its own sign: a circle for
  power, a square for an outage, a ring for a possible outage.
- Show the emergency warning as one amber line above the footer instead
  of small text at the bottom edge.
- Use the right word form in "N more periods" in Ukrainian, Russian and
  English.
- Phase tiles of a three-phase card use short labels such as "В нормі".
- Show on the card since when the meter is connected or disconnected,
  for example "НА ЗВ'ЯЗКУ з 11:32". The date is added when the state
  began on an earlier day. After a restart the time comes from the last
  recorded outage; after a pause longer than 10 minutes it stays unknown
  until the next outage ends.
- Sign Shelly requests with one Digest object per client, so a request
  no longer gets a 401 reply first and is not sent twice.
- Listen on `127.0.0.1` when `HEALTH_HOST` is not set (it was `0.0.0.0`),
  because `/dashboard` and `/metrics` have no login. `compose.yaml` keeps
  `0.0.0.0` inside the container. An installation without Docker that is
  read from another machine must set `HEALTH_HOST=0.0.0.0`.

## 0.5.32-hw - stop endless status publish blocking

- Treat a clear Telegram 4xx answer to a status send as "nothing was
  posted": drop the send marker at once so the next cycle can retry.
- Keep the marker after a timeout or 5xx answer, log the reason, and send
  administrators one private warning after 30 minutes.
- Add the private admin command `/status_reconcile <post>` that removes
  only that marker after a person has checked the channel; a pending
  replacement after power returns is kept and published next cycle.

## 0.5.31-hw - keep the schedule visible during emergency shutdowns

- YASNO sends an empty schedule while it reports emergency shutdowns. The
  refresh job now also saves DTEK hours from the outage-data-ua mirror, and
  the channel picture and text show them instead of an empty panel.
- Show the emergency as a separate mark next to the schedule.
- Keep showing DTEK hours when YASNO itself does not answer.

## 0.5.30-hw - honor Telegram photo edit delays

- Wait for the full Telegram retry interval before another photo edit or
  caption update when Telegram rejects a media edit with HTTP 429.
- Keep a confirmed text post eligible for conversion when the media edit
  is deferred. Continue using the same message ID.

## 0.5.29-hw - keep confirmed status current during uncertain publication

- Refresh an existing confirmed photo when its exact pending-send binding
  matches, without clearing the intent or creating a duplicate message.
- Keep recovery status current while the unresolved rotation remains pending.
- Expose publication reconciliation flags and last acknowledged status age
  separately from Telegram polling and meter liveness.
- Retain the signed supervisor, SQLite writer fence and update/rollback
  policies from 0.5.28-hw.

## 0.5.28-hw - supervised updates and release checks

- Upgrade an already supervised monitor with a signed source archive
  and pinned container image. Keep the same SQLite and writer lock.
- Restore the previous supervised release if an update stops before
  the new monitor can run. Resume the candidate after it can write.
- Run the scheduled release check with a dedicated systemd identity.
- Preserve current SQLite writes during legacy recovery and reconcile
  the public version receipt with the installed release.
- Retry transient CI font downloads within a fixed time limit.

## 0.5.27-hw - guarded Docker startup

- Keep Docker from restarting the voltage monitor before systemd checks
  recovery state. On Docker 26.1.5 a test container with on-failure
  started at guest boot even when systemd rejected a corrupt archive.
- Hold the updater lock across the pending-state check and legacy service
  startup or reload. Leave the journal and current SQLite available for
  signed recovery when an update is pending.
- Preserve the signed source and image publication workflow and the
  supervised single-writer deployment path from 0.5.26-hw.
