# Scripts

Every script prints its full help with `--help` (or `-h`), for example:

```sh
python3 scripts/restore-drill.py --help
./scripts/quality.sh --help
```

Read the help before running a script on a live system. Many scripts
are read-only checks; the ones that change a system say so in their
help and refuse to run without explicit options.

## Why scripts do not share a helper module

Each script is a single self-contained file on purpose. Some of them
run alone, outside the source tree: for example the update checker is
loaded by systemd as one file (`LoadCredential=checker.py:...`), and the
rollback and rescue tools must keep working when the rest of the tree
is missing or belongs to another version. A shared helper module would
add one more file that has to be present and of the right version at
the worst possible moment. For this reason a few small helpers (such as
`sync_directory`) are repeated in several scripts. Exact copies of a
whole function are still rejected by `scripts/check-quality.py`.

This index is checked by `tests/test_scripts_readme.py`: add a line
here when you add a script.

## EM-50 field audits

| Script | What it does |
|---|---|
| `em50-active-outage-audit.py` | Read-only consistency audit for an active Shelly EM-50 outage. |
| `em50-backup-families-audit.py` | Inventory restorable SQLite backup families without authorizing releases. |
| `em50-natural-recovery-audit.py` | Audit natural Shelly recovery without fabricating Telegram delivery. |
| `em50-owner-risk-audit.py` | Audit sole-owner NVMe risk acceptance without authorizing a release. |
| `em50-posthoc-recovery-audit.py` | Audit a closed Shelly incident's real 15-minute telemetry, read-only. |
| `em50-predeploy-backup-guard.py` | Read-only predeployment SQLite backup parity gate for the EM-50 bot. |
| `em50-predeploy-snapshot.py` | Prepare a private EM-50 SQLite snapshot, without stopping production. |
| `em50-recovery-stability.py` | Audit fifteen minutes of stable physical Shelly recovery. |
| `em50-release-preflight.py` | Read-only EM-50 release gate: distinguish QA PASS from rollout approval. |
| `em50-release-scope-audit.py` | Report source-change scope without authorizing an EM-50 release. |
| `em50-runtime-release-drift-audit.py` | Compare running Shelly OCI source, Compose pin, and updater metadata. |
| `em50-telegram-send-intent-triage.py` | Triage unresolved Telegram status intents with SQLite read-only access. |
| `em50-ui-only-readiness.py` | Read-only design-only diagnostics; never authorize an EM-50 release. |

## Telegram graphics rollout

| Script | What it does |
|---|---|
| `graphic-confirm-legacy-text.py` | Confirm an existing Telegram text status once, under full rollout gates. |
| `graphic-cutover-snapshot.py` | Capture full stopped-writer source+SQLite checkpoints A and B. |
| `graphic-disposable-restore-drill.py` | Exercise a disposable systemd restore timer without touching production. |
| `graphic-emergency-restore.py` | Independent timed restoration for an owner-approved graphic cutover. |
| `graphic-migration-preflight.py` | Read-only approval preflight for a dedicated Telegram graphic status. |
| `graphic-offline-acceptance.py` | Produce an offline PNG acceptance result from local, read-only fixtures. |
| `graphic-online-acceptance.py` | Verify a fresh online Shelly Telegram card without network calls. |
| `graphic-pinned-media-audit.py` | Read-only audit of the exact Telegram channel status media type. |
| `graphic-public-post-audit.py` | Read-only public Telegram post inspection bound to existing SQLite ID. |
| `graphic-rollback-media-guard.py` | Reject legacy source/SQLite rollback after an uncertain Telegram edit. |
| `graphic-rollout-readiness.py` | Audit status identity and rollback archives without live modifications. |
| `graphic-unrelated-pin-continuity.py` | Audit continuity of a different pinned post without changing Telegram. |
| `reconcile-status-photo.py` | Reconcile a confirmed current Telegram photo after settled recovery. |
| `telegram-private-acceptance.py` | Explicitly guarded private Telegram send/edit acceptance. |
| `telegram-status-identity-audit.py` | Audit saved Telegram status identity without network or database writes. |

## QA release evidence

| Script | What it does |
|---|---|
| `qa-cutover-readiness-preflight.py` | Join QA old/new release identity and newest WAL/PHOTO pending evidence. |
| `qa-image-runtime-mount-audit.py` | Audit a Docker mount inventory for forbidden host application code. |
| `qa-old-image-trust-preflight.py` | Audit an old immutable OCI image without authorizing a rollback. |
| `qa-owner-release-review.py` | Prepare a non-authorizing owner review packet from exact QA evidence. |
| `qa-paired-rescue-preflight.py` | Cross-check an offline signed-pair fixture and newest WAL rescue for QA. |
| `qa-postsign-release-acceptance.py` | Join independently verified signed source/OCI and public asset inventory. |
| `qa-public-oci-tag-index.py` | Resolve a public OCI release tag to its immutable content digest. |
| `qa-release-asset-inventory.py` | Check public source release asset completeness without trusting it. |
| `qa-release-publication-manifest.py` | Reproduce a candidate source tar from exact Git SHA; never publish it. |
| `qa-release-tag-protection.py` | Audit GitHub tag and release environment guards without changing them. |
| `qa-signed-forward-repair-preflight.py` | Audit a newly signed forward-only repair without authorizing deployment. |
| `qa-stage-verified-pair-receipt.py` | Stage an immutable signed source/OCI receipt on disposable QA only. |

## Backups and restore

| Script | What it does |
|---|---|
| `backup.sh` | Hard links publish completed private files exclusively, without clobbering. |
| `fenced-newest-rescue.py` | Capture newest committed SQLite and WAL history under an updater fence. |
| `restore-drill.py` | Rehearse offline Shelly SQLite recovery in disposable sandboxes. |
| `validate-sqlite-archive.py` | Check an archived SQLite database without affecting production. |
| `verify-backups.py` | Validate archived Shelly SQLite backups without touching live storage. |

## Single writer and boot ownership

| Script | What it does |
|---|---|
| `boot-fenced-writer-disposable-qa.py` | Private synthetic Pro3EM writer and updater lock experiment only. |
| `boot-ownership-audit.py` | Read-only audit of systemd recovery and Docker restart ownership. |
| `deployment-state-audit.py` | Audit signed-image deployment parity without modifying production. |
| `meter-cutover-runtime-guard.py` | Refuse a Shelly cutover if a saved meter choice overrides the new env. |
| `prepare-writer-fence.py` | Create the root-owned shared lock directory for the nonroot monitor. |
| `source-reconcile-recovery-preflight.py` | Read-only guard for signed-source roll-forward recovery. |
| `supervised-container.py` | Supervise one already-approved Docker container without an update bypass. |
| `writer-fence-marker.py` | Atomically publish or clear the SQLite writer's shared update marker. |

## Signed releases and images

| Script | What it does |
|---|---|
| `image_release_policy.py` | Validate CI image tags before any image is published or signed. |
| `installer-signed-image-guard.py` | Prevent replacing an immutable signed image during source upgrades. |
| `rollback_trial.py` | Used by `signed-forward-cutover.py`: start an older release on a copy of the database. |
| `rollback-signed-image-guard.py` | Prevent source rollback from replacing an immutable signed GHCR image. |
| `signed-forward-cutover.py` | Check and switch signed source and OCI while retaining current SQLite. |
| `signed-rollback-disposable-rehearsal.py` | Rehearse a signed rollback failure using only generated SQLite fixtures. |
| `signed-rollback-pair-preflight.py` | Read-only matching of source and signed-updater rollback snapshots. |
| `validate-source-archive.py` | Verify that a source snapshot is a complete safe rollback archive. |
| `verify-published-image.py` | Check OCI bytes, revision and metadata; not a signature verifier. |
| `verify-signed-release-pair.py` | Match signed source and OCI bytes to one exact Git commit, read-only. |
| `verify-source-release-bundle.py` | Verify a keyless-signed source tarball before any release installation. |

## Install, update and rollback

| Script | What it does |
|---|---|
| `apply-update.sh` | Legacy root-only QA updater; production SQLite rewinds are blocked. Production updates require a signed sole-writer WAL/PHOTO-safe cutover. Requires cosign, docker compose, Python 3 and flock. Exit 4 after activation means the new image is active but its version status could not be confirmed. Retry only the version status with --sync-public-version. EOF } |
| `bootstrap.sh` | Download the project from GitHub and run its installer. Environment: |
| `configure.sh` | Safely configure Shelly and optional Telegram settings. Interactive Telegram token input is hidden and never passed as a command-line argument. Non-interactive values may be supplied with: EOF } |
| `github_update.py` | Check published releases and enforce safe update prerequisites. |
| `install-release.sh` | Download a pinned project release, verify its SHA256 checksum, validate the archive layout, then run the bundled installer. |
| `install.sh` | Install or update Shelly Voltage Telegram on Debian 13. Existing .env, secret files, SQLite data and backups are preserved. Existing deployments also get a versioned pre-upgrade source + SQLite snapshot. |
| `promotion-check.py` | Run read-only checks before promoting the current software candidate. |
| `release.sh` | Build a reproducible source release archive and SHA256 checksums. Deployment .env, secrets, pycache, local databases and generated dist files are excluded. |
| `rollback.sh` | Legacy QA restore of source and SQLite from a pre-upgrade snapshot. Production paths are blocked; use a signed single-owner newest-history rollback. |
| `source-tar.sh` | Validate all included files before emitting any archive bytes. |
| `stage-guarded-update.py` | Stage a fenced SQLite rescue in disposable QA, without activation. |
| `start-compose.sh` | Preserve approved YASNO read-only opt-in across start/update modes. |

## Shelly checks

| Script | What it does |
|---|---|
| `connection-recovery-window.py` | Verify a natural 15-minute Shelly connection recovery read-only. |
| `incident-evidence-review.py` | Review operator-confirmed mains loss separately from Shelly availability. |
| `pro3em-acceptance.py` | Run read-only physical acceptance checks for Shelly Pro 3EM/3CT63. |
| `recovery-acceptance.py` | Capture and verify a read-only mains-recovery acceptance checkpoint. |
| `recovery-preflight.py` | Check Shelly recovery readiness without network or database writes. |
| `shelly-error-privacy-audit.py` | Audit local Shelly health error fields without displaying their contents. |
| `shelly-hardware-preflight.py` | Safely verify Shelly meter RPCs without changing the device or database. |
| `shelly-network-preflight.py` | Diagnose Shelly DNS and TCP reachability with no write operations. |
| `shelly-storage-preflight.py` | Check Shelly storage headroom and backup age without changing files. |
| `soak-report.py` | Summarize measured voltage and Shelly connectivity-loss intervals. |
| `warning-replay.py` | Replay optional low-voltage advisory rules against read-only SQLite. |

## Schedules (YASNO, DTEK)

| Script | What it does |
|---|---|
| `dtek-collect.py` | Collect public DTEK outage schedules as isolated, validated JSON cache. |
| `manual-forecast-check.py` | Compare a manual forecast with recent Shelly voltage, without writes. |
| `yasno-docker-reader-preflight.py` | Read-only Docker acceptance gate for the isolated YASNO Telegram reader. |
| `yasno-meter-transition-audit.py` | Audit physical Shelly continuity across a verified YASNO forecast edge. |
| `yasno-refresh.py` | Safely refresh a YASNO QA cache once; no Telegram or Shelly writes. |
| `yasno-systemd-account-preflight.py` | Fail-closed YASNO systemd service-account and cache directory QA. |

## Development tools

| Script | What it does |
|---|---|
| `check-quality.py` | Check simple project rules that are not covered by Ruff alone. |
| `import_apartments.py` | Validate or import apartment assignments from a CSV file. |
| `quality.sh` | Run the exact Python quality gate used by local checks and GitHub CI. |
| `support-bundle.sh` | Create a redacted diagnostics bundle under /var/tmp for support. |
