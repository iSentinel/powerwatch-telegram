# Connection loss is not proof of mains failure

The monitor records Shelly polling availability transitions in its
historic SQLite outages table for backward compatibility. The table
name is internal; its events represent **connectivity gaps**, not
verified loss of electricity.

A lost connection does **not** prove loss of mains. A device may be unreachable because
of LAN, router, Wi-Fi, ISP, network routing or device trouble.

This PR corrects misleading historical Telegram UI terminology
in RU/UK/EN: headings, empty history, daily connection-loss totals
and the Russian multi-phase sensor recovery text. It preserves
existing SQLite schema, alert thresholds, channel routing,
Telegram message IDs, data retention and device polling behavior.

Actual voltage warnings continue to require valid Shelly voltage
measurements. Never infer present voltage from cached readings while
offline. All changes are presentation-only; production deployment
requires QA and operator acceptance.


## Telegram transport uncertainty

The bot saves every notice about a lost or restored connection in its
database before it sends it. If the notice does not get through, the bot
tries again, also after a restart:

- **Telegram does not answer.** Before each attempt the bot checks that
  Telegram is there. If it is not, nothing is sent and the bot checks again
  every minute.
- **Telegram refuses the message**, for example because the bot has no
  right to write to the channel. Nothing was posted. The bot tries again
  every ten minutes.
- **The answer is lost.** The message may already be in the channel. The bot
  sends it at most three times in total, so in rare cases the same short
  notice appears two or three times.

A notice that is more than five minutes late says when the event happened.
A notice older than 24 hours is thrown away, and so is a notice that waits
while the notices are turned off in `/settings`.

Only the newest notice of each phase waits. If the connection comes back
before the bot could report its loss, the channel gets one message about
the return. After a reported loss of L1, the return is announced by the new
status post, as before.

The status post works separately. The bot does not repeat a new status post
after a lost answer, because a second one would stay in the channel.

Offline tests use injected ReadTimeout/ConnectionError failures,
no real network and no subscriber messages. A human recipient check
is still required to accept the Telegram-visible result.
