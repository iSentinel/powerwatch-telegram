# 0.5.36-hw

The first release published in `iSentinel/powerwatch-telegram`.

- Safer update and return to the previous version.
- A new status post when emergency shutdowns begin or end.
- Set `YASNO_GROUP` in `.env` to your own outage group. The value used when
  the variable is missing has changed and is only an example.

See `CHANGELOG.md` for details.

An installation of an older release cannot update itself to this one,
because its updater looks for releases in another place. It has to be
switched by hand once, after a backup.
