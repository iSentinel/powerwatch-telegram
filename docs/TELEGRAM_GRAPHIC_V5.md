# Graphical status card

Use `/graphic_preview` in the administrator's private chat to review the
same card used for channel status. It shows connection, fresh voltage
and voltage severity separately. Pro EM-50 shows `L`. Pro 3EM shows
`L1/L2/L3` with an independent status for each phase. The active Telegram
language and warning and critical thresholds apply to the card.

The schedule shows the current YASNO forecast or the DTEK hours for today
(see [Old schedule](#old-schedule)). It does not determine the measured
electrical state. A stale or unavailable reading shows a state label in
place of a live voltage.

Before enabling channel graphics, validate the exact signed release,
review the private preview and run the status migration and rollback
checks with a fresh backup. The existing text marker must match the
configured channel and message ID, with no pending publication. A verified
text status can then be converted in place during the cutover. Verify the
photo and message ID in Telegram after activation.

The public status card normally has no caption. If a card cannot be
created or its upload is explicitly rejected, the bot can publish the
status as text. If a known photo cannot be updated, its caption carries
the fallback until the next successful photo edit. An unconfirmed new
upload blocks further posts until the result is reconciled.

Disabling graphics on a verified photo switches to caption updates.
Returning the channel to a text post requires a separate publication with
a verified destination and cleanup of the photo.

### Schedule grid

Each hour is one tile made of two halves, 30 minutes each. The hour label
stands at the top edge of the tile, so the colored strip below it shows
where the state changes in the middle of an hour.

The state is shown by color and by dark slanted lines, so it can be read
without telling red from green:

- power: green, no lines;
- outage: red, close lines;
- possible outage: amber, sparse lines.

The legend and the list of periods use small samples of the same tiles.
While YASNO reports emergency shutdowns, the whole grid is drawn in the
quiet colors of the past, because the schedule may not apply.

### Old schedule

The hours of DTEK come from two independent sites, see
[Where the hours come from](OUTAGE_SCHEDULE_SOURCES.md). When the bot
cannot check them for more than two hours, or the sites no longer have the
hours of today, the card keeps the last known schedule of the same day. The
line below it turns amber and says when the schedule was last checked, for
example `Old schedule · checked 30.12 09:15`. The text status says the same.

A schedule of another day is never shown. An old schedule sends no warnings
before an outage and is not used in the weekly report.

### Elapsed half-hour marks

Every completed 30-minute slot retains its dimmed forecast color and gains
one upward diagonal stroke on the exposed side of the hour label. The current
slot keeps its white outline and has no strike; future slots are unmarked.
Kyiv local time determines the boundary. The marks indicate elapsed forecast
time, not measured power availability. At midnight no slot is elapsed.
