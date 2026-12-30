# Warning before a planned outage

The bot writes to the channel up to 30 minutes before an outage starts by
the schedule, for example:

```text
🪫 Planned outage from 14:00 to 17:30
ℹ️ Group 12.1. This is a forecast, the time may change.
```

The time comes from the same saved schedule as the picture card.

## When it works

It is on by default, but only when the channel already shows the outage
schedule (on the picture card or in the text) and `YASNO_GROUP` is set.

During emergency shutdowns the message also says that the schedule may not
apply.

The bot stays silent:

- when the saved schedule was last checked more than two hours ago, even
  if the card still shows it as old;
- when the meter does not answer, because the power may already be off;
- for possible outages, only planned ones are announced.

Each outage is announced once, also after a restart. If the start moves to
another time, the new time is announced too. After a change of the channel
or of `YASNO_GROUP` the new channel or group gets its own message. A
cancelled outage gets no separate message. At night the message follows the quiet hours and comes
without sound.

An outage right after midnight is announced only when the schedule for the
next day is already published.

## How to turn it off

Open `/settings`, then the schedule section, and press the outage warning
button. The choice is kept after a restart and wins over the line in `.env`.

To start with the warning off, set this line in `.env` and restart the bot:

```dotenv
TELEGRAM_OUTAGE_NOTICE_ENABLED=false
```
