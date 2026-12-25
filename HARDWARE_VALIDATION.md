# Hardware validation

Checkpoint: `0.5.6-hw`

| Meter | State |
| --- | --- |
| Shelly Pro EM-50 | A real outage and recovery were accepted on `0.5.6-hw`. |
| Shelly Pro 3EM / Pro 3EM-3CT63 | Tested in software only. |

How to check a new release on a real meter:

1. Wait for a real outage. Do not switch the power off for a test.
2. Follow `docs/AUTOMATIC_BASELINES.md` to save the state during the outage.
3. After the power returns, run `scripts/recovery-acceptance.py`.
4. Look at the status message in Telegram yourself.

Do not add dates, times or measurements of your own home to this file.
