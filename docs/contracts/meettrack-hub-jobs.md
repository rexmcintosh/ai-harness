# MeetTrack hub jobs: announcements, folder finder, coverage check

> **Status 2026-12-02:** **Active.** Three cron lines. Times are Lisbon local time (the VM's clock is `Europe/Lisbon`; Debian cron ignores `CRON_TZ`). The crontab comments were corrected to Lisbon time on 2026-12-02; the log lines print UTC times (`+00:00`).

**Contract:** v1.0 · **Date:** 2026-12-02 · **Repo:** `~/projects/splash_poller` (GitHub `rexmcintosh/swimtrack-splash-poller`) · **Related:** [meettrack-supply-engine.md](meettrack-supply-engine.md) (discover, supervise, ingest)

| Job | Schedule | Entrypoint | Log |
|---|---|---|---|
| Meet announcements | 06:40, 12:40, 18:40 | `announcements.py` (under `flock`) | `splash_poller/logs/announcements.cron.log` |
| Folder finder | 06:20, 12:20, 18:20 | `folder_finder.py --apply` (under `flock`) | `splash_poller/logs/folder_finder.cron.log` |
| Coverage check | 07:00 daily | `coverage_check.py` (under `flock`) | `splash_poller/logs/coverage_check.cron.log` |

## Purpose and authority

- **Announcements** reads the meet pages and invitation files that two swimming
  associations publish (ANDL, `andl.pt`; ANALG, `analgarve.com`). It writes one
  `meet_announcements` row per meet page, so a meet page on swimtrack.ai can show
  dates, pool, entry deadline and sessions. A page and its file that disagree are
  stored as a conflict, never resolved by guessing. It never reads
  swimrankings.net or fpnatacao.pt (owner rule).
- **Folder finder** tries the predictable names of ANL results folders from a week
  before each calendar meet. It registers a meet in `meet_registry` only when the
  folder page fits the calendar meet (first session within a day, same town).
- **Coverage check** compares the meets announced for the next 14 days (season
  calendar file plus `meet_announcements`) with `meet_registry`. It sends one
  Telegram alert per untracked meet, and one reminder the day before. It never
  sends a third message for a meet. It also reports once when it cannot see
  (missing or stale calendar, an organiser not read for 2 days).

Announcements and the folder finder write to the MeetTrack Supabase database.
The coverage check only reads it (`db.select`) and writes its own state file,
`splash_poller/logs/coverage_alerts.json`. None of them deploys, merges or sends
anything except the coverage check's Telegram alerts.

**Secrets, names only:** `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` (database);
the MeetTrack bot token file named by `MEETTRACK_TG_ENV` /
`~/.config/meettrack/telegram.env` (coverage alerts through `ai-harness/bin/tg-send`).

## Success and evidence

- Announcements: each organiser run ends with one summary line
  (`[announcements] <ORG> listed=... written=... errors=0`).
- Folder finder: one line per run, `[finder] meets=N tried=N found=N errors=0`.
- Coverage check: one line per run, `[coverage] season=... sent=N failed=0`.
- Checked 2026-12-02: all three logs show runs today with `errors=0` / `failed=0`.

## Failure, escalation, and gaps

- The watchdog checks the coverage check's log (age limit 26 h, `RUN_END`
  parser in `watchdog/run.py`). `watchdog.fix_jobs` reruns it once when a run is
  missed and the log is clean.
- Announcements and the folder finder have no watchdog age check. A crash shows
  only in their logs and, indirectly, as a coverage alert.
- Design: `splash_poller/docs/superpowers/specs/2026-10-24-meet-coverage-design.md`.
