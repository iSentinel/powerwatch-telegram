# Signed rollback preflight

Use `check-rollback` to review an older published source archive and
container image against a running, verified supervisor. Supply the older
release version, commit SHA, image digest, archive SHA-256, archive,
Sigstore bundle, checksum file, and confirmed Telegram photo ID.

```bash
python3 scripts/signed-forward-cutover.py check-rollback --help
```

The preflight verifies both signatures, the installed release receipt,
the startup owner, the SQLite mount and integrity, and the recorded photo
identity. It compares the Python monitor files, Dockerfile, build context
rules and dependency declarations in both signed archives. When they are
the same, both releases have the same bot, and nothing more is needed.

When they differ, the command downloads the older image and starts it for
30 seconds on a copy of the current database:

- The container has the settings of the running bot, but no network, no
  passwords and no Telegram token. It cannot reach the meter or Telegram.
- The older bot must run for the whole time, answer on `/health` and stop
  without an error.
- Afterwards the copy must pass the SQLite check. All measurements of the
  last `RETENTION_DAYS` days, the hourly values, outages, saved settings
  and the list of their changes must be the same as before. Only the
  newest hourly value may be calculated again.

The rollback is refused when one of these checks fails, for example when
the current release has changed the format of the database. The copy and
the container are deleted in both cases. The trial needs free space for two
copies of the database in `/opt/.shelly-signed-forward`. It does not check
the connection to the meter and to Telegram.

`PASS_ROLLBACK_PAIR_PREFLIGHT_ONLY` confirms those checks. In the report
`monitor_inputs_match` tells whether both releases have the same bot, and
`older_release_started_on_copy` whether the trial was needed and passed.
The command opens the live database read-only and leaves the current
release running.

## Execute an approved rollback

Use the reviewed operator checkout for both rollback and recovery.
The `rollback` action accepts the same signed target inputs as
`check-rollback` and requires `--from-digest` for the approved running
image. The command checks the running pair again before stopping it. When
the releases differ, it also repeats the start on a copy.

```bash
python3 scripts/signed-forward-cutover.py rollback --help
python3 scripts/signed-forward-cutover.py recover --transaction <id>
```

After stopping the writer, the command saves the latest SQLite history
in a standalone rescue with a SHA-256 checksum. The older image opens
the existing database. If an interruption occurs before it may start,
recovery returns to the original supervisor. Once the older image may
have written, recovery resumes that same image with the current data.
Repeating recovery after completion verifies the running pair again.
An incompatible scheduled release checker stays paused after a completed
rollback. Recovery restores its prior timer state when it returns to
the original release.
