# Where the hours of the outage schedule come from

The bot shows the schedule of Kyiv. `scripts/yasno-refresh.py` downloads it,
usually every 15 minutes, and the bot reads the saved file.

| Order | Site | When it is used |
| --- | --- | --- |
| 1 | YASNO | Always asked first. It also reports emergency shutdowns, but then it gives no hours. |
| 2 | [outage-data-ua](https://github.com/uapowerguardkit/outage-data-ua) | A copy of the DTEK hours on GitHub. Shown when YASNO has no hours for today. |
| 3 | [SvitloPulse](https://svitlopulse.andrewboyko.name/api/) | Asked only when the copy on GitHub fails or has no hours for today. |

There is nothing to set up. Sites 2 and 3 are not official. They work
independently of each other, but both wait for DTEK: when DTEK has not
published today yet, no site has the hours.

## What the bot accepts from SvitloPulse

- The answer is for your group and not older than ten minutes, and the site
  does not mark its data as old.
- The schedule is in force. During emergency shutdowns without hours the
  answer is not used.
- An empty list of outages means that nothing is known, not that there will
  be no outages.

If both sites fail, the last known hours of today stay on the card with a
mark, see [Old schedule](TELEGRAM_GRAPHIC_V5.md#old-schedule).

## How to see which site was used

The text status names the site next to "DTEK Kyiv". The output of
`scripts/yasno-refresh.py --once` names it for each day:

```text
PASS UPDATED DTEK plan days=2026-12-30:SvitloPulse group=12.1
```

## What the sites learn

SvitloPulse gets the number of your outage group and, like any web site, the
address of your Internet connection. It gets no measurements, no home address
and nothing about Telegram. YASNO and GitHub get no group number, because the
bot downloads the whole list there.
