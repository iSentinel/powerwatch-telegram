# Local web page

The bot has a small web page that shows the voltage at home. It works without
the internet, as long as your phone or computer can reach the computer with
the bot.

## How to open it

On the computer where the bot runs, open:

```text
http://127.0.0.1:8080/dashboard
```

By default the page is open only on that computer. To see it from another
device, use an SSH tunnel. Replace `user@server` with your own values:

```bash
ssh -L 8080:127.0.0.1:8080 user@server
```

While this command runs, open the same address on your device.

The page has no password. Never open this port to the internet.

## What it shows

There is one card for each phase:

| Part | Meaning |
| --- | --- |
| State | Whether Shelly answers right now. |
| Large number | The voltage now. A dash means that there is no fresh value. |
| Chart | The last 24 hours. The line is the average of 10 minutes, the light band goes from the lowest to the highest value. |
| Gap in the chart | There were no measurements at that time. |
| Dashed line | The limit of a voltage warning. You see it only when the voltage came close to it. |
| Voltage by hour | The same data as numbers. Press it to open the table. |
| Latest connection losses | The last five times when Shelly did not answer, and for how long. |

A connection loss is not always a power cut. The cause may also be the router,
Wi-Fi or the meter itself.

The language is the language of the bot. Light or dark colours follow your
device. The page refreshes itself once a minute.

Nothing can be changed on the page. Settings stay in Telegram.

## If something is wrong

- **The page does not open.** Check that the bot runs, and that the port is
  the one from your settings (`HEALTH_PORT`).
- **"The history cannot be read right now."** The database is busy or damaged.
  Wait a minute. If the message stays, run the `doctor` check from the README.
