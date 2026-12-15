# Scheduled-job index

**Checked live on 2026-12-02** on `lima-vps` (bebop-vm) as `dev`, from `crontab -l`,
`systemctl --user list-timers --all`, the user unit files and T3's scheduled tasks.
The crontab counts were re-checked on 2026-12-05.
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
- The crontab comments that still said "UTC" were fixed on 2026-12-02 (comments
  only; backup `~/.local/state/crontab.bak-20261202-comments`). The crontab now
  starts with a pointer to this index. Comments inside stopped blocks (Loom,
  backlog runner, engage scanner) were left as they were.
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
| 06:40, 12:40, 18:40; 06:20, 12:20, 18:20; 07:00 | `splash_poller/announcements.py`; `splash_poller/folder_finder.py --apply`; `splash_poller/coverage_check.py` | MeetTrack announcements, folder finder, coverage check | [meettrack-hub-jobs.md](meettrack-hub-jobs.md) |
| every 5 min | `ai-harness/watchdog/run-expect.sh` | MeetTrack expect monitor (expected meet missing: one Telegram line on @meettrack_bot) | [watchdog/README.md](../../watchdog/README.md) |
| every 30 min | `ai-harness/watchdog/run-watchdog.sh` (`WATCHDOG_JEV_SHADOW=0`) | Automation watchdog | [watchdog.md](watchdog.md) |
| Monday 09:00; every 5 min | `python3 -m watchdog.weekly`; `python3 -m watchdog.heal` | Watchdog weekly all-well line; restart of a hung service | [watchdog/README.md](../../watchdog/README.md) |
| every 15 min; every 15 min; hourly at :23; :10 and :40 | `watchdog.fix_backup`; `watchdog.fix_jobs`; `watchdog.cleanup`; `watchdog.fix_orphans` | No-AI fixers (added 2026-11-27; pause file `~/.local/state/heal/pause`) | [watchdog/README.md](../../watchdog/README.md), "Automatic fixers" |
| OFF since 2026-12-15 (Rex); was 08:00, 21:00, 23:00, 23:40 UTC | `~/.local/bin/diem drain --checkpoint` | DIEM checkpoint drain (commented out) | [diem-drain.md](diem-drain.md) |
| every 10 min; Monday 08:00 | `~/.local/bin/session-gc snapshot --quiet`; `~/.local/bin/session-gc sweep` | Session worktree hygiene | [session-gc.md](session-gc.md) |
| Monday 07:30; Monday 07:35 | `ai-harness/setup/superpowers-slim-preamble/reapply.sh`; `~/.local/bin/delegate-hook-off` | Superpowers preamble reapply; keep the delegate nudge hook off | [superpowers-preamble.md](superpowers-preamble.md); [delegate-hook-off.md](delegate-hook-off.md) |
| hourly at :47 | `ai-harness/setup/claude-codex-mirror/mirror_files.py --apply --quiet` | Claude to Codex file mirror | [setup/claude-codex-mirror/README.md](../../setup/claude-codex-mirror/README.md) |
| every 2 min; every minute | `python3 -m alertwatch.dispatch`; `python3 -m alertwatch.telegram_in` (both in `ai-harness`, under `flock`) | alert-watch runs and Rex's Telegram replies to @meettrack_bot | [alert-watch.md](alert-watch.md), [alertwatch/README.md](../../alertwatch/README.md) |
| 04:00 | `~/.local/bin/idle-chats --apply` | Stop Claude desktop chat programs idle for 24 h | [setup/idle-chats/README.md](../../setup/idle-chats/README.md) |
| every 5 min | `~/.local/bin/bebop-uptime-ping` | Ping to the outside alarm (Cloudflare Worker `bebop-uptime`) | [setup/uptime-worker/README.md](../../setup/uptime-worker/README.md) |
| every minute; every 5 min | `~/.local/bin/bebop-alerts-pull` (under `flock`; source `setup/alerts-worker/pull.py`); `~/.local/bin/bebop-alerts-supabase` (source `setup/alerts-worker/supabase_check.py`) | Infra alerts: pull queued alerts from the `bebop-alerts` Worker and post them to the T3 Chief of Staff task (T3 is tailnet-only); Supabase health and row growth, read-only, posted to the Worker (added 2026-12-03) | [setup/alerts-worker/README.md](../../setup/alerts-worker/README.md) |
| Tuesday 07:15 | `ultimate-portugal/scripts/verify-rents.mjs` | Ultimate Portugal rent verification | [ultimate-portugal-rent-verification.md](ultimate-portugal-rent-verification.md) |
| weekdays 05:30; every 15 min 06:00 to 21:45; Monday 09:00; weekdays 10:00 | `ultimate-portugal/engine/morning-run.sh`; `poller-cron.sh`; `seo-run.sh`; `refresh-run.sh next` | Ultimate Portugal writing engine | [ultimate-portugal-writing-engine.md](ultimate-portugal-writing-engine.md) |
| every 15 min | `cd sat-prep && npm run --silent feedback:market` | Attain Prep feedback sync | [attainprep-feedback-sync.md](attainprep-feedback-sync.md) |
| Monday 13:00 | `cd sat-prep && npm run --silent digest:market -- --send` (sources `~/.env`) | Attain Prep parent digest | [attainprep-parent-digest.md](attainprep-parent-digest.md) |
| every 10 min | `cd sat-prep && npm run --silent bento:market` | Attain Prep Bento sync | [attainprep-bento-sync.md](attainprep-bento-sync.md) |
| Sunday 05:00 | `cd finance-tracker && python3 scripts/backup/backup_data.py` | Finance tracker encrypted data backup to the Mac mini | `finance-tracker/scripts/backup/README.md` |
| 09:05, 15:05 | `hq/watch/usna-summer-seminar.py` | HQ watch: USNA Summer Seminar 2027 application opens (stops itself after the alert) | [usna-watch.md](usna-watch.md) |
| 15:15 | `~/.local/bin/ads-pull-daily` (under `flock`; source `setup/job-scripts/`) | Romance Empire Amazon Ads pull, report only; pushes one data-only commit to `romance-empire` `main` | [ads-pull.md](ads-pull.md) |

Paths are under `/home/dev/projects/` unless they start with `~`.

### systemd user timers

| State | Trigger | Unit and entrypoint | Job | Contract or README |
|---|---|---|---|---|
| active | daily 03:30 `Europe/Lisbon`, up to 10 min random delay, `Persistent=true` | `restic-offsite.timer` → `restic-offsite.service` | Off-site backup to Backblaze B2, with a test restore | [offsite-backup/README.md](../../offsite-backup/README.md) |
| active | monthly on the 5th, 04:00 `UTC`, `Persistent=true` | `btmm-catalogue.timer` → `btmm-catalogue.service` → `~/.local/bin/btmm-catalogue-run --upload` (own clone of `main`; source `setup/btmm-catalogue/`) | Books That Made Me monthly catalogue build and upload. Failed 2026-11-05 from the primary checkout; fixed 2026-12-02. | [btmm-catalogue.md](btmm-catalogue.md) |
| external | daily | `launchpadlib-cache-clean.timer` (OS-owned) | Deletes `~/.launchpadlib` cache files older than 30 days | not a project job |
| disabled | every 2 min after the prior run when enabled | `attain-work-queue.timer` → `~/.local/share/attain-work-queue/current/bin/notion-work-queue tick` | Attain Prep Notion work queue | [notion-work-queue.md](notion-work-queue.md). Active on 2026-10-02; disabled since, date not recorded. Unit files and release still on disk. |

### T3 scheduled tasks

| State | Schedule | Task | Contract or README |
|---|---|---|---|
| active | daily 08:00 and 18:00 Lisbon, fresh session, posts in the pinned thread | "Chief of Staff: morning" and "Chief of Staff: evening" (project "Bebop HQ") | `~/projects/hq/chief-of-staff/BRIEF.md`; [SETUP.md](../SETUP.md) |
| disabled | daily 00:10 | "Undertow build: continue after the Venice DIEM reset" (project "Romance Empire"; ran once) | none |

### System level on the VM

No root crontab. `/etc/cron.d`, `/etc/cron.daily|weekly|monthly` and the system
timers hold only OS-owned jobs (apt, logrotate, man-db, sysstat, e2scrub, fstrim,
fwupd, snapd, motd, apport). None is a project job.

## Scheduled jobs on other machines and services

These run outside the VM, so the VM's crontab does not show them.

| Where | Schedule | Job | Contract or README |
|---|---|---|---|
| Mac mini, LaunchAgent `io.bebop.mini-guard` | every 120 s and at login | `mini-guard tick`: the mini's guard over the VM, with pings to `bebop-uptime` | [setup/mini-guard/README.md](../../setup/mini-guard/README.md) |
| Mac mini, LaunchAgent `io.lima-vm.autostart.vps` | at login | `limactl` starts the VM | [SETUP.md](../SETUP.md) |
| Cloudflare Worker `bebop-uptime` | every 5 min (UTC) | Outside alarm: messages Rex when a VM or mini ping is late | [setup/uptime-worker/README.md](../../setup/uptime-worker/README.md) |
| Cloudflare Worker `swimtrack-website` | every 10 min (UTC) | Season webhook retry sweep and daily Stripe reconciliation (`src/worker.ts`) | `swimtrack-website` repo |
| Cloudflare Worker `btmm-jobs` | hourly at :07; 03:20 and 03:50 (UTC) | Books That Made Me trends, charts, daily search files | `my-9-books/workers/jobs/README.md` |
| GitHub Actions, `rexmcintosh/swimtrack` "Editorial Scan" | daily 06:00 UTC (GitHub often starts it late) | Editorial engine scan; **spends Venice credit every day**; opens a review issue; publishes nothing | `swimtrack/.github/workflows/editorial-scan.yml` |
| GitHub Actions, `rexmcintosh/swimtrack-website` "Season watch" | daily 06:17 UTC | Reads the season database so the free Supabase project does not pause; a failed run emails the workflow's creator | `swimtrack-website/.github/workflows/season-watch.yml` |

The deployed Worker schedules match each repo's `wrangler.jsonc`. All 17 Workers
in the Cloudflare account were checked on 2026-12-02 through the API
(`workers/scripts/<name>/schedules`); only these three have crons. Both
GitHub workflows are `active` and their last scheduled runs succeeded (checked
2026-12-02 with `gh run list`). The VM watchdog checks the `bebop-uptime`
Worker's `/status` (`watchdog/triage.py`), so the outside alarm is watched too.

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
(`~/.local/bin/telegram-orphan-reaper.sh`) no longer exist on this host, and its
contract was removed on 2026-12-02 (git history keeps it).
[jev.md](jev.md) is a contract for a shared client, not a scheduled job.

## Totals (crontab 2026-12-05, the rest 2026-12-02)

- 40 active cron lines: MeetTrack 6, expect monitor 1, watchdog 1, watchdog weekly
  and heal 2, fixers 4, DIEM 4, session-gc 2, preamble and delegate hook 2, mirror 1,
  alert-watch 2, idle-chats 1, uptime ping 1, bebop-alerts 2, rent verification 1,
  Ultimate Portugal engine 4, Attain Prep 3, finance backup 1, USNA watch 1, ads pull 1.
  The sum is 40.
- 14 commented job lines with a stop marker (HQ-RETIRED 3, AUDIT-OFF 5, LOOM-OFF 1,
  ROMANCE-OFF 5).
- 3 enabled user timers (2 project, 1 OS-owned) and 1 disabled project timer.
- 2 enabled T3 scheduled tasks and 1 disabled.
- Elsewhere: 2 Mac mini LaunchAgents, 3 Cloudflare Workers with crons, 2 scheduled
  GitHub workflows.

## Re-checking this index

Run on `lima-vps` as `dev`:

```
crontab -l | grep -vE '^\s*#|^\s*$|^[A-Za-z_]+=' | wc -l                        # expect 40
crontab -l | grep -cE '^# *(HQ-RETIRED|AUDIT-OFF|ROMANCE-OFF|LOOM-OFF)'          # expect 14
crontab -l | grep -vE '^\s*#|^\s*$|^[A-Za-z_]+=' | awk '{for(i=6;i<=NF;i++) printf "%s ", $i; print ""}' | sort
systemctl --user list-timers --all --no-pager                                   # expect restic-offsite, btmm-catalogue, launchpadlib-cache-clean
```

For T3 scheduled tasks, use `list_scheduled_tasks` per project in a T3 session.
For the other machines: `ssh bebop_admin@mini 'ls ~/Library/LaunchAgents'`,
`grep -l crons` over the repos' `wrangler.jsonc` files, and `grep -l 'schedule:'`
over the repos' GitHub workflow folders.
Any line or task not in a table above is a new or changed job and needs a row here.

## Who notices a failure (checked 2026-12-02)

- **The watchdog checks it** (`watchdog/run.py`, `watchdog/triage.py`): MeetTrack
  supervise, ingest, discover and coverage logs (discover and coverage also by
  age), the off-site backup, disk (since 2026-12-07 mini-guard also sends a backup
  alarm at 99% or more, when a full disk may stop the watchdog), services, the Mac mini guard, the `bebop-uptime`
  Worker, alert-watch, leftover processes, and since 2026-12-02 the btmm catalogue
  (`last-run.json`) and the ads pull (its log). The weekly Monday line repeats these.
- **The job alerts by itself:** alert-watch (failure note; pauses after 3 failures),
  the expect monitor, the coverage check, the Ultimate Portugal refresh slot (mail
  on every non-idle exit), the DIEM drain (Telegram, but a failed send is ignored),
  the finance backup (`FINANCE_BACKUP_TG_CHAT_ID` is set), heal and the four fixers
  (Telegram through `watchdog/fixkit.py`), the USNA watch (fetch failures after 3
  days only), the two GitHub workflows (GitHub's failed-run email).
- **Nobody is told; the log or journal only:** the Attain Prep feedback sync, parent digest and Bento sync, the Ultimate
  Portugal morning, poller and SEO slots, rent verification, the MeetTrack
  announcements and folder finder, session-gc, the preamble reapply,
  `delegate-hook-off`, the Claude to Codex mirror, idle-chats.

## Not checked

This index does not cover: the MacBook, claude.ai cloud scheduled tasks, Supabase
`pg_cron` jobs, Home Assistant automations, and GitHub repos that are not cloned
on the VM.

## Open gaps

| Gap | Evidence | What would close it |
|---|---|---|
| Closed 2026-12-02: the Books That Made Me monthly catalogue failed, and nobody was told. | Failed 2026-11-05 because the primary checkout was on a feature branch. | Done (Rex chose option A): the job runs from its own clone and the watchdog checks it. Since 2026-12-03 it streams its input data instead of keeping 17 GB on disk (see its contract). |
| Jobs that send to people or push fail silently. | See "Who notices a failure" above: the Attain Prep feedback sync (push to the backlog repo), parent digest and Bento sync (email to families), and the Ultimate Portugal morning, poller and SEO slots log only. The btmm catalogue and the ads pull got watchdog checks on 2026-12-02. | Add a watchdog check per job (last good run and its age). |
| Most other jobs fail silently too. | Same list below. A job under `flock -n` also skips without a word while the previous run holds the lock; only the MeetTrack discover and coverage jobs have an age check that catches repeated skips. | Add age checks, or accept the risk per job. |
| Closed 2026-12-02: two active job scripts were not in any repo. | `~/.local/bin/delegate-hook-off` and `~/.local/bin/ads-pull-daily`. (The other `~/.local/bin` entrypoints are copies of repo files or pipx installs from this repo: `bebop-uptime-ping` = `setup/uptime-worker/vm-ping.sh`, `idle-chats` = `setup/idle-chats/idle_chats.py`, `diem` and `session-gc` from pipx.) The off-site backup keeps a copy. | Done: source in `setup/job-scripts/`, installed by `setup/job-scripts/install.sh`. |
| Closed 2026-12-02: the watchdog's Jev shadow read logs of stopped jobs. | `watchdog/monitors.toml` `[[jev_shadow.logs]]` lists the security sweep, backlog runner, Romance ops tick and compose, engage scanner and both Swimtrack engine logs. All seven jobs are stopped. | Done: the seven entries were removed from `monitors.toml`. |
| The parent digest hour may not be what Rex wants. | Until 2026-12-02 the crontab comment said "9am ET". The job runs at 13:00 Lisbon, which is 08:00 ET most of the year (09:00 for about three weeks). The comment now states the real time. | Rex confirms the hour. |
| A disabled timer stays on disk. | `attain-work-queue.timer` and its service unit in `~/.config/systemd/user/`, and the release under `~/.local/share/attain-work-queue/`. | Rex decides whether to remove the units and the release. |
| A GitHub workflow spends Venice credit daily. | `swimtrack` "Editorial Scan" runs every day and calls Venice. | Rex confirms it should keep running. |
| Cron entries do not point to these contracts. | Crontab commands call the entrypoints directly. | Add pointers only in an approved crontab edit. |
| Several jobs load all of `~/.env` when they need few keys. | The Attain Prep digest line sources `~/.env`; `ads_pull.py` falls back to `~/.env`; see the September version for the older list. | Narrow each entrypoint to the keys it needs. |
| New jobs appear without a row here. | Since September: the fixers, heal, weekly, alert-watch, idle-chats, uptime ping, USNA watch, ads pull, btmm timer, Chief of Staff. | The Chief of Staff compares the snapshot's crontab counts with the totals above on each run and reports a difference (`hq/chief-of-staff/BRIEF.md`). |
