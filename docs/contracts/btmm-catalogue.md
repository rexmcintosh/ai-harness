# Books That Made Me monthly catalogue

> **Status 2026-12-02:** **Enabled; fix installed, full build untested until 2026-12-05.** The 2026-11-05 run failed ("Production upload requires a clean checkout of main") because the primary checkout was on a feature branch. Since 2026-12-02 the job runs from its own clone (`setup/btmm-catalogue/`), and the watchdog checks each run. `btmm-catalogue-run --check` passed under systemd on 2026-12-02. Next run: 2026-12-05 04:00 UTC.

**Contract:** v1.0 · **Date:** 2026-12-02 · **Trigger:** user timer `btmm-catalogue.timer`, `OnCalendar=*-*-05 04:00:00 UTC`, `Persistent=true` · **Service:** `btmm-catalogue.service` (oneshot, 12 h limit) · **Entrypoint:** `~/.local/bin/btmm-catalogue-run --upload` (source `setup/btmm-catalogue/run.sh`) → `scripts/monthly-catalogue.py --upload` in the clone `~/.local/state/btmm-catalogue/repo` · **State:** `~/.local/state/btmm-catalogue/last-run.json` and `last-run.log`; the script's build log under `~/btmm-work/logs/`

## Purpose and authority

Once a month, export the production book data, then validate, build and upload
the Books That Made Me catalogue to the Cloudflare D1 database `btmm` and the R2
bucket `btmm-search`. This is a production write.

The script guards itself: it runs only from a clean checkout of `main` whose
`HEAD` matches a freshly fetched `origin/main`. It never builds from a feature
branch or a dirty tree.

**Secrets, names only:** `CLOUDFLARE_BTMM_TOKEN` (from the environment or the
env file the script names). The token is checked with Cloudflare's
`user/tokens/verify` before any work.

## Success and evidence

`Catalogue build completed; log: <path>` and service result `success`.

## Failure, escalation, and gaps

- The watchdog reads `last-run.json` (`check_btmm_catalogue`): a failed or
  killed run is crit, a run still marked running after 14 h is crit, a missed
  first run is warn 14 h after it was due, no good run for 33 days is warn, a
  missing file is warn. Full rules: `setup/btmm-catalogue/README.md`. Before
  2026-12-02 nothing alerted: the 2026-11-05 failure was found four weeks later.
- The guard now reads the job's own clone, which the wrapper resets to
  `origin/main` before each run. Branch work in `~/projects/my-9-books` no longer
  blocks it.
- The build re-downloads its data dumps (about 17 GB in October) into
  `~/btmm-work`. It checks for 25 GiB free at the start; on 2026-12-02 the disk
  had 28 GB free, so the run may still run short of space.
- The other Books That Made Me schedules (Worker `btmm-jobs` crons) run on
  Cloudflare; see the index.
