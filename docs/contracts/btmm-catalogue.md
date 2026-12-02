# Books That Made Me monthly catalogue

> **Status 2026-12-02:** **Enabled and failing.** The last run, 2026-11-05 04:00 UTC, failed with "Production upload requires a clean checkout of main". On 2026-12-02 the checkout `~/projects/my-9-books` is still on branch `codex/audit-followups` with an untracked `work/` folder, so the next run (2026-12-05 04:00 UTC) will fail the same way unless that changes.

**Contract:** v1.0 · **Date:** 2026-12-02 · **Trigger:** user timer `btmm-catalogue.timer`, `OnCalendar=*-*-05 04:00:00 UTC`, `Persistent=true` · **Service:** `btmm-catalogue.service` (oneshot, 12 h limit) · **Entrypoint:** `my-9-books/scripts/monthly-catalogue.py --upload` · **Log:** the user journal (`journalctl --user -u btmm-catalogue.service`) and the script's own build log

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

- A failed run alerts nobody. The watchdog does not check this timer. The
  2026-11-05 failure was found only on 2026-12-02.
- The guard reads the primary checkout, which other sessions use for branch
  work. Any open branch there blocks the monthly run.
- The other Books That Made Me schedules (Worker `btmm-jobs` crons) run on
  Cloudflare; see the index.
