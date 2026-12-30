# 0.5.37-hw

- The emergency mark stays on the card during long emergency shutdowns.
- The DTEK schedule of today stays on the card and in the text status when
  it cannot be checked. It is then marked as old.
- The DTEK schedule is downloaded from the new address of its project.
- The bot checks that Telegram answers before it sends a new status post.
- The updater accepts the optional start guard `10-update-guard.conf`.

No settings have to be changed. See `CHANGELOG.md` for details.

Use the `signed-forward-cutover.py` from this release if your bot has the
start guard. The one from 0.5.36 refuses such a bot.
