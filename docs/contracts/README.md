# Scheduled-job index

**Checked live on 2026-12-02** on `lima-vps` (bebop-vm) as `dev`, from `crontab -l`,
`systemctl --user list-timers --all`, the user unit files and T3's scheduled tasks.
This index lists every job that runs on a clock, what it is for, and where its
contract or README lives. It records what is installed. It does not change,
validate or enforce any job.

The September version of this file (with the loop-retirement review against the
July assessment) is in git history: `git show 735ae766:docs/contracts/README.md`.

## How the clocks work on this host

- The VM's clock is `Europe/Lisbon` (`timedatectl`). The old VPS ran on UTC.
- Cron is `cron 3.0pl1-184ubuntu2` (Debian). It ignores `CRON_TZ`, so **every cron
  time below is Lisbon local time**. In winter that equals UTC. From 2027-03-28 to
  2027-10-31 each cron job fires one hour earlier in UTC.
- Several crontab comments still say "UTC" (the MeetTrack block, the coverage
  check, the Attain Prep digest, the Ultimate Portugal engine). Those comments
  date from the UTC host. The schedules follow Lisbon time.
- The four DIEM drain lines are DST-proof: each fires at both possible local
  hours and a `date -u` guard lets only the right UTC hour through.
- systemd timers name their own zone: `restic-offsite.timer` uses
  `Europe/Lisbon`, `btmm-catalogue.timer` uses `UTC`.
- T3 scheduled tasks (`fixed_time`) use the T3 server's local zone, which is
  `Europe/Lisbon`. T3 shows `nextRunAt` in UTC, but a task set to 08:00 runs at
  08:00 Lisbon all year. Checked in the T3 0.1.11 code: the scheduler takes
  "now" with `withCurrentZoneLocal(nowInCurrentZone)` and sets the hour on that
  zoned time.

## Active jobs

Times are Lisbon local time.

| Schedule | Entrypoint(s) | Job | Contract or README |
|---|---|---|---|
| every 5 min; hourly at :17; every 5 min | `splash_poller/supervise_meets.py`; `splash_poller/discover_meets.py`; `splash_poller/ingest_entries.py` (each under `flock`) | MeetTrack v2 supervise, discover, ingest (resumed 2026-09-18 to 2026-09-28) | [meettrack-supply-engine.md](meettrack-supply-engine.md) |
| 06:40, 12:40, 18:40; 06:20, 12:20, 18:20; 07:00 | `splash_poller/announcements.py`; `splash_poller/folder_finder.py --apply`; `splash_poller/coverage_check.py` | MeetTrack announcements, folder finder, coverage check | none (splash_poller repo docs only) |
| every 5 min | `ai-harness/watchdog/run-expect.sh` | MeetTrack expect monitor (expected meet missing: one Telegram line on @meettrack_bot) | [watchdog/README.md](../../watchdog/README.md) |
| every 30 min | `ai-harness/watchdog/run-watchdog.sh` (`WATCHDOG_JEV_SHADOW=0`) | Automation watchdog | [watchdog.md](watchdog.md) |
| Monday 09:00; every 5 min | `python3 -m watchdog.weekly`; `python3 -m watchdog.heal` | Watchdog weekly all-well line; restart of a hung service | [watchdog/README.md](../../watchdog/README.md) |
| every 15 min; every 15 min; hourly at :23; :10 and :40 | `watchdog.fix_backup`; `watchdog.fix_jobs`; `watchdog.cleanup`; `watchdog.fix_orphans` | No-AI fixers (added 2026-11-27; pause file `~/.local/state/heal/pause`) | [watchdog/README.md](../../watchdog/README.md), "Automatic fixers" |
| 08:00, 21:00, 23:00, 23:40 UTC (guarded, see above) | `~/.local/bin/diem drain --checkpoint` | DIEM checkpoint drain | [diem-drain.md](diem-drain.md) |
| every 10 min; Monday 08:00 | `~/.local/bin/session-gc snapshot --quiet`; `~/.local/bin/session-gc sweep` | Session worktree hygiene | [session-gc.md](session-gc.md) |
| Monday 07:30; Monday 07:35 | `ai-harness/setup/superpowers-slim-preamble/reapply.sh`; `~/.local/bin/delegate-hook-off` | Superpowers preamble reapply; keep the delegate nudge hook off | [superpowers-preamble.md](superpowers-preamble.md); delegate-hook-off: none |
| hourly at :47 | `ai-harness/setup/claude-codex-mirror/mirror_files.py --apply --quiet` | Claude to Codex file mirror | [setup/claude-codex-mirror/README.md](../../setup/claude-codex-mirror/README.md) |
| every 2 min; every minute | `python3 -m alertwatch.dispatch`; `python3 -m alertwatch.telegram_in` (both in `ai-harness`, under `flock`) | alert-watch runs and Rex's Telegram replies to @meettrack_bot | [alert-watch.md](alert-watch.md), [alertwatch/README.md](../../alertwatch/README.md) |
| 04:00 | `~/.local/bin/idle-chats --apply` | Stop Claude desktop chat programs idle for 24 h | [setup/idle-chats/README.md](../../setup/idle-chats/README.md) |
| every 5 min | `~/.local/bin/bebop-uptime-ping` | Ping to the outside alarm (Cloudflare Worker `bebop-uptime`) | [setup/uptime-worker/README.md](../../setup/uptime-worker/README.md) |
| Tuesday 07:15 | `ultimate-portugal/scripts/verify-rents.mjs` | Ultimate Portugal rent verification | [ultimate-portugal-rent-verification.md](ultimate-portugal-rent-verification.md) |
| weekdays 05:30; every 15 min 06:00 to 21:45; Monday 09:00; weekdays 10:00 | `ultimate-portugal/engine/morning-run.sh`; `poller-cron.sh`; `seo-run.sh`; `refresh-run.sh next` | Ultimate Portugal writing engine | [ultimate-portugal-writing-engine.md](ultimate-portugal-writing-engine.md) |
| every 15 min | `cd sat-prep && npm run --silent feedback:market` | Attain Prep feedback sync | [attainprep-feedback-sync.md](attainprep-feedback-sync.md) |
| Monday 13:00 | `cd sat-prep && npm run --silent digest:market -- --send` (sources `~/.env`) | Attain Prep parent digest | [attainprep-parent-digest.md](attainprep-parent-digest.md) |
| every 10 min | `cd sat-prep && npm run --silent bento:market` | Attain Prep Bento sync | [attainprep-bento-sync.md](attainprep-bento-sync.md) |
| Sunday 05:00 | `cd finance-tracker && python3 scripts/backup/backup_data.py` | Finance tracker encrypted data backup to the Mac mini | `finance-tracker/scripts/backup/README.md` |
| 09:05, 15:05 | `hq/watch/usna-summer-seminar.py` | HQ watch: USNA Summer Seminar 2027 application opens (stops itself after the alert) | none (HQ `now.md`) |
| 15:15 | `~/.local/bin/ads-pull-daily` (under `flock`) | Romance Empire Amazon Ads pull, report only | none |

Paths are under `/home/dev/projects/` unless they start with `~`.

### systemd user timers

| State | Trigger | Unit and entrypoint | Job | Contract or README |
|---|---|---|---|---|
| active | daily 03:30 `Europe/Lisbon`, up to 10 min random delay, `Persistent=true` | `restic-offsite.timer` → `restic-offsite.service` | Off-site backup to Backblaze B2, with a test restore | [offsite-backup/README.md](../../offsite-backup/README.md) |
| active | monthly on the 5th, 04:00 `UTC`, `Persistent=true` | `btmm-catalogue.timer` → `btmm-catalogue.service` → `my-9-books/scripts/monthly-catalogue.py --upload` | Books That Made Me monthly catalogue build and upload | none |
| external | daily | `launchpadlib-cache-clean.timer` (OS-owned) | Deletes `~/.launchpadlib` cache files older than 30 days | not a project job |
| disabled | every 2 min after the prior run when enabled | `attain-work-queue.timer` → `~/.local/share/attain-work-queue/current/bin/notion-work-queue tick` | Attain Prep Notion work queue | [notion-work-queue.md](notion-work-queue.md). Active on 2026-10-02; disabled since, date not recorded. Unit files and release still on disk. |

### T3 scheduled tasks

| State | Schedule | Task | Contract or README |
|---|---|---|---|
| active | daily 08:00 and 18:00 Lisbon, fresh session, posts in the pinned thread | "Chief of Staff: morning" and "Chief of Staff: evening" (project "Bebop HQ") | `~/projects/hq/chief-of-staff/BRIEF.md`; [SETUP.md](../SETUP.md) |
| disabled | daily 00:10 | "Undertow build: continue after the Venice DIEM reset" (project "Romance Empire"; ran once) | none |

## Stopped jobs still in the crontab

These lines are commented out with a marker. Never turn one back on without
Rex's words.

| Marker | Job (lines) | Contract |
|---|---|---|
| `# HQ-RETIRED 2026-10-23` | Bebop Telegram briefings (2). Replaced on 2026-12-01 by the T3 Chief of Staff thread. | [bebop-briefings.md](bebop-briefings.md) |
| `# HQ-RETIRED 2026-10-23` | `agents once` attention nudge (1) | [agents-nudge.md](agents-nudge.md) |
| `# AUDIT-OFF 2026-10-10` | Council weekly security sweep (1) | [council-security-sweep.md](council-security-sweep.md) |
| `# AUDIT-OFF 2026-10-10` | Nightly backlog runner `backlog-run work` (2) | [backlog-run.md](backlog-run.md) |
| `# AUDIT-OFF 2026-10-10` | Swimtrack website writing engine (2) | [swimtrack-writing-engine.md](swimtrack-writing-engine.md) |
| `# LOOM-OFF 2026-10-09` | Loom session-learning absorb (1). Loom is retired. | [loom-absorb.md](loom-absorb.md) |
| `# ROMANCE-OFF 2026-10-10` | Engage scanner (1), Romance ops tick and compose (2), BookTok trend tracker (1), TikTok reply drafts (1) | [engage-scanner.md](engage-scanner.md), [romance-ops-loop.md](romance-ops-loop.md); trend tracker and TikTok replies: none |

The Telegram MCP orphan reaper is gone: its timer unit and its script
(`~/.local/bin/telegram-orphan-reaper.sh`) no longer exist on this host.
[telegram-orphan-reaper.md](telegram-orphan-reaper.md) is history.
[jev.md](jev.md) is a contract for a shared client, not a scheduled job.

## Totals (2026-12-02)

- 38 active cron lines: MeetTrack 6, expect monitor 1, watchdog 1, watchdog weekly
  and heal 2, fixers 4, DIEM 4, session-gc 2, preamble and delegate hook 2, mirror 1,
  alert-watch 2, idle-chats 1, uptime ping 1, rent verification 1, Ultimate Portugal
  engine 4, Attain Prep 3, finance backup 1, USNA watch 1, ads pull 1. The sum is 38.
- 14 commented job lines with a stop marker (HQ-RETIRED 3, AUDIT-OFF 5, LOOM-OFF 1,
  ROMANCE-OFF 5).
- 3 enabled user timers (2 project, 1 OS-owned) and 1 disabled project timer.
- 2 enabled T3 scheduled tasks and 1 disabled.

## Re-checking this index

Run on `lima-vps` as `dev`:

```
crontab -l | grep -vE '^\s*#|^\s*$|^[A-Za-z_]+=' | wc -l                        # expect 38
crontab -l | grep -cE '^# *(HQ-RETIRED|AUDIT-OFF|ROMANCE-OFF|LOOM-OFF)'          # expect 14
crontab -l | grep -vE '^\s*#|^\s*$|^[A-Za-z_]+=' | awk '{for(i=6;i<=NF;i++) printf "%s ", $i; print ""}' | sort
systemctl --user list-timers --all --no-pager                                   # expect restic-offsite, btmm-catalogue, launchpadlib-cache-clean
```

For T3 scheduled tasks, use `list_scheduled_tasks` per project in a T3 session.
Any line or task not in a table above is a new or changed job and needs a row here.

## Open gaps

| Gap | Evidence | What would close it |
|---|---|---|
| Seven active jobs have no contract or README. | The MeetTrack announcements, folder finder and coverage check; `delegate-hook-off`; the USNA watch; the ads pull; the btmm timer. | A short README per job, or a decision that the job should go. |
| Crontab comments say UTC where the schedule is Lisbon time. | The host moved from the UTC VPS to the Lisbon VM in September and October 2026. Example: the Attain Prep digest comment says "13:00 UTC (9am ET)", but 13:00 Lisbon is 08:00 ET all year. | Fix the comments in a crontab edit Rex approves, and confirm the digest hour Rex wants. |
| The disabled work queue timer and the dead reaper contract stay on disk. | `attain-work-queue.timer` unit and release folder; `telegram-orphan-reaper.md`. | Rex decides whether to remove the unit, the release and the contract. |
| Cron entries do not point to these contracts. | Crontab commands call the entrypoints directly. | Add pointers only in an approved crontab edit. |
| Several jobs load all of `~/.env` when they need few keys. | The Attain Prep digest line sources `~/.env`; see the September version for the full list. | Narrow each entrypoint to the keys it needs. |
| New jobs appear without a row here. | Since September: the fixers, heal, weekly, alert-watch, idle-chats, uptime ping, USNA watch, ads pull, btmm timer, Chief of Staff. | The Chief of Staff snapshot reports the crontab count each run; a change in the count is the cue to update this file. |
