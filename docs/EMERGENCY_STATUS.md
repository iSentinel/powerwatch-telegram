# New status post when emergency shutdowns begin or end

When YASNO reports that emergency shutdowns began or ended for your group,
the bot sends a new status post to the channel and deletes the old one. The
new post comes without a sound, like the one after the power is back.

It works also while the power is off and the meter does not answer. The bot
itself, its internet connection and the YASNO update must keep working, for
example from a battery.

## When it works

There is nothing to turn on. It works when the channel shows the outage
schedule (on the picture card or in the text) and `YASNO_GROUP` is set.

The new post does not come at once. The YASNO answer is downloaded by a
separate timer, every 15 minutes in the example from `deploy/systemd`, and
the bot looks at the saved answer once a minute.

The post stays the same:

- when the saved answer is older than two hours, because the state is then
  not known;
- when YASNO has removed the emergency mark but has not published a schedule
  for today yet;
- at the first check after the update or after a change of the channel or
  of `YASNO_GROUP`: the bot only remembers the state;
- for a short time after the power is back, while the bot waits for the
  public power-on notice (`TELEGRAM_POWER_NOTICE_CHANNEL`). The new post
  comes later.

YASNO may leave the same notice unchanged for days. The mark stays on the
card as long as each new YASNO answer still names the emergency for today.

If Telegram refuses the picture card or does not answer, the bot tries again
a minute later.

## Notices for one address

YASNO reports emergency shutdowns for the whole group. DTEK also shows
emergency works for one address on its website. The website does not let
programs in, and the bot does not try to get around this.

If another bot already posts such notices to the same public channel, this
bot can follow them. Set the name of the channel without `@`:

```dotenv
TELEGRAM_POWER_NOTICE_CHANNEL=example_channel
```

It is the same setting as for the public power-on notice, and it works with
the picture card only. Once a minute the bot reads the public page of the
channel. When a post about an emergency outage is newer than the card, the
bot sends a new card below it and deletes the old one. The page shows only
the latest posts, so a notice that was deleted within a minute is missed.

A post counts when its first words are about an emergency outage, for
example:

```text
✅ Аварійне відключення скасовано
⚠️ ДТЕК повідомляє про аварійне або екстрене відключення
```

The card itself still shows what YASNO reports for the group.
