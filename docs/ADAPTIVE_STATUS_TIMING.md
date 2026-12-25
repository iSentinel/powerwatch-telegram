# Status updates that follow the change

Normally the status in the channel is updated once a minute, and sooner only
when L1 changes. With this mode the bot tries to update it 10 seconds after
the last update when any phase changed a lot, and after 15 seconds when the
change is smaller.

## How to turn it on

Set these lines in `.env` and restart the bot:

```dotenv
TELEGRAM_ADAPTIVE_STATUS_ENABLED=true
TELEGRAM_MIN_EDIT_INTERVAL_SEC=10
```

The second line matters: the bot never updates the status more often than
`TELEGRAM_MIN_EDIT_INTERVAL_SEC`, and its usual value is 15.

## How soon the status is updated

The bot compares every phase with the last status that reached Telegram.
The phase with the biggest change decides.

| What changed on a phase | Time between updates |
| --- | --- |
| It was lost or came back | 10 seconds |
| Its voltage level changed, for example from normal to low | 10 seconds |
| Its voltage moved by 5 V or more | 10 seconds |
| Its voltage moved by 2 V or more | 15 seconds |
| Nothing of this | `TELEGRAM_UPDATE_INTERVAL_SEC`, usually 60 seconds |

These are the shortest times, not a promise of delivery. A new measurement comes only every
`POLL_INTERVAL_SEC` (usually 10 seconds), and drawing and sending the picture
takes a few seconds more. If Telegram asks to slow down, the bot waits as
before. Messages about power outages do not depend on this setting.

## How to turn it off

Set `TELEGRAM_ADAPTIVE_STATUS_ENABLED=false`, or remove the line, and restart
the bot.
