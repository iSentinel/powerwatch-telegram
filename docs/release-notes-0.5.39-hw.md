# 0.5.39-hw

- The local web page `/dashboard` shows a chart of the last 24 hours, the
  voltage by hour and the latest connection losses of each phase, in the
  language of the bot. See `docs/WEB_PAGE.md`.
- A status panel or a display can read the current voltage of each phase from
  `/api/v1/power/summary`. See `docs/POWER_SUMMARY.md`.
- The bot notices when a read of the meter hangs and no longer keeps showing
  "online".
- Administrators get a private message when less than 300 MB are free on the
  disk with the database.
- A reading with a time in the future is no longer shown as current.

No settings have to be changed. See `CHANGELOG.md` for details.
