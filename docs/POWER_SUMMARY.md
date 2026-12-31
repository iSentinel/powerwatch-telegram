# Power summary for other devices

The bot can tell another device in your home network, for example a status
panel or a small display, what the voltage is now. The device reads one
address and gets a short answer. Nothing can be changed through it.

## Try it

On the server where the bot runs:

```bash
curl http://127.0.0.1:8080/api/v1/power/summary
```

The answer looks like this (the values are invented):

```json
{
  "api_version": 1,
  "generated_at": "2026-01-31T18:05:03Z",
  "phases": [
    {
      "phase": "L1",
      "connection": "online",
      "fresh": true,
      "voltage_v": 229.8,
      "frequency_hz": 50.0,
      "sample_at": "2026-01-31T18:05:00Z",
      "sample_age_s": 3.0
    },
    {
      "phase": "L2",
      "connection": "offline",
      "fresh": false,
      "voltage_v": null,
      "frequency_hz": null,
      "sample_at": "2026-01-31T17:40:12Z",
      "sample_age_s": 1491.0
    },
    {
      "phase": "L3",
      "connection": "not_configured",
      "fresh": false,
      "voltage_v": null,
      "frequency_hz": null,
      "sample_at": null,
      "sample_age_s": null
    }
  ]
}
```

## What the fields mean

| Field | Meaning |
|---|---|
| `api_version` | Version of this format, now 1. |
| `generated_at` | When the bot made the answer, in UTC. |
| `phase` | `L1`, `L2` or `L3`. All three are always listed. |
| `connection` | Connection to the meter: `starting`, `online`, `recovering`, `offline` or `not_configured`. |
| `fresh` | `true` when the last reading is recent enough to show. |
| `voltage_v` | Voltage now, in volts. |
| `frequency_hz` | Frequency now, in hertz. |
| `sample_at` | When the meter last answered, in UTC. |
| `sample_age_s` | How many seconds ago that was. |

## Rules for the device that reads it

- `null` means "not known". Do not show it as zero.
- `0.0` is a real reading: the meter answered and measured no voltage.
- `offline` means that the meter does not answer. The reason may be a power
  cut, but also the router or the meter itself.
- Ignore fields you do not know. New ones may appear in version 1. If an
  existing field has to change, the new format gets a new address with `v2`.
- If the bot does not answer, treat every value as unknown. Asking once in
  ten seconds is enough.

The outage schedule is not in this answer.

## Reading it from another device

After a normal installation the address works only on the server itself. The
line `"127.0.0.1:8080:8080"` in `compose.yaml` sets this. To open it for the
home network, replace `127.0.0.1` with the address of the server in that
network, for example `192.168.1.10`, and start the container again.
An update may bring the original line back, so check it after each update.

There is no password. Everyone in that network will also see the other pages
of the bot, such as `/dashboard` and `/status.json`. Never open this port to
the internet.
