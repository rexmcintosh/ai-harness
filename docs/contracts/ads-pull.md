# Romance Empire daily Amazon Ads pull

> **Status 2026-12-02:** **Active**, 15:15 Lisbon time, one cron line under `flock`.

**Contract:** v1.0 · **Date:** 2026-12-02 · **Entrypoint:** `~/.local/bin/ads-pull-daily` (source `setup/job-scripts/ads-pull-daily` since 2026-12-02) → `romance-empire/src/social/ads_pull.py --dry-run` · **Log:** `~/.local/state/ads-pull.log` · **Worktree:** `~/.local/state/ads-pull/worktree` (detached, owned by this job)

## Purpose and authority

Rex, 2026-10-16: pull the Amazon Ads numbers daily, report only. The script
resets its own worktree to `origin/main`, runs the pull with `--dry-run` (it
changes nothing on Amazon), and commits only the ads data files
(`series/*/ads/ads-metrics.yaml`, `series/*/ads/daily/`). It refuses to commit
when anything else changed. It then pushes that one commit to
`rexmcintosh/romance-empire` `main`, with up to 3 tries and a rebase between tries.

This is a standing approval for a data-only push to `main`. It never touches the
primary checkout and never changes code.

**Secrets, names only:** `AMAZON_ADS_CLIENT_ID`, `AMAZON_ADS_CLIENT_SECRET`,
`AMAZON_ADS_REFRESH_TOKEN` and the profile ids, read from the environment or
`~/.env` by `ads_pull.py`. GitHub push uses the host's git credentials.

## Success and evidence

A log line `pushed <sha>` (new data) or `no data changes`. Checked 2026-12-02:
the last run on 2026-12-01 (pull 15:15 to 15:56) logged `pushed 2c90679e` after
one rejected push (non-fast-forward) and a rebase. Older runs in the log also show
a GitHub `Internal Server Error` on push.

## Failure, escalation, and gaps

- Exit codes: 2 for an unexpected change outside the data paths, 3 for a failed
  rebase, 4 for a push that failed 3 times.
- Since 2026-12-02 the watchdog reads the log (`check_ads_pull`): a failure line
  or a run with no end line after 2 h is crit; no good run for 27 h is warn.
- The commit e-mail comes from `git config user.email` (the repo copy is public),
  checked only when there is something to commit.
- The script takes its own lock (`~/.local/state/ads-pull/run.lock`). A second
  copy logs `skipped: another ads pull is running` and exits 0. "pull start" is
  logged before the fetch, so a failed setup counts as a failed run.
