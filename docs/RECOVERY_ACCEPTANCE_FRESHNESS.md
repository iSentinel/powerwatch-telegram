# Natural recovery: fresh same-phase evidence gate

An open Shelly connectivity-loss incident does not prove that mains
electricity switched off. Its closure also does not prove that the
power grid has recovered. Natural voltage samples are required.

Previously the full recovery-acceptance script could return PASS
when the global SQLite measurement counter increased, Telegram's
status message ID had changed, and /health and /ready were positive.
The counter was not phase-specific: a measurement from L2, a
stale L1 sample or an invalid frequency could still pass.

The verifier now obtains a consistent read-only SQLite snapshot
and requires a physically plausible sample (0 < V < 500 and
40 <= Hz <= 70) from the **same phase** as the captured outage.
Its timestamp must be within 45 seconds of observation, not in
the future, and at most 15 seconds before the recorded connection
recovery. Importantly, the **newest stored reading of that phase**
must itself be valid: an invalid newer 900 V, 5 Hz or null reading
cannot be hidden by falling back to a previous good sample. A valid
reading from another phase does not replace the required phase.
This parallels recovery-preflight and does not alter its PENDING
decision while the captured incident remains open.

The guard does not infer supply from group 12.1 schedules, never
creates sample rows and never sends Telegram messages. A PASS
from the local verifier does not prove Telegram delivery to a
subscriber or completion of the separate 15-minute stable status
acceptance. Physical acceptance is still required before release.
