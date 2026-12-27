# watchdog — autonomous SRE for the mesh

Watches the automation system's *own* moving parts (bebop, MeetTrack, disk,
key services). When a signal is anomalous, a read-only agent investigates and posts
a **diagnosis + proposed fix** to Telegram. It never fixes production — it puts a fix
on a silver platter and lets Rex decide. (Maps to the "autonomous SRE" idea from
Naval's *AI Industrial Revolution* — minus the auto-remediation, by design.)

## Cheap-first

A pure-Python pre-check (`watchdog/run.py`) collects signals and triages them with
**flap suppression** — no tokens are spent on a healthy poll. Only when something
*fires* does the shell invoke the investigator agent.

## Run

```bash
./watchdog/run-watchdog.sh --dry-run   # collect + triage, print what WOULD escalate
./watchdog/run-watchdog.sh             # …and actually investigate + notify on escalation
```

## What it checks (v1)

| Check | Signal | Fires when |
|---|---|---|
| `bebop` | `bebop/logs/runs.log` | last run failed (crit), or no run in >14h (warn) |
| `disk` | `df -P /` | ≥95% crit, ≥85% warn. The owner of the server disk alert (cleanup only logs; mini-guard watches the Mac's own disk, and speaks about the server disk only as a backup alarm at 99% or more, when a full disk may stop this watchdog from sending). A disk alert carries alert-watch's newest note from a run that looked only at disk alerts in the last 12 h and any open alert-watch ask about the disk (`watchdog/alertwatch_read.py`, read-only, fails open) |
| `backup` | `~/.local/state/restic-offsite/` (`last-success.json`, `status.json`) and `systemctl --user is-active restic-offsite.service` (when installed) | the newest run failed, stopped without a result, or left its snapshot unverified (warn, at the next poll); no verified backup for 30 h (warn) or 54 h (crit). A run in progress is ok. Until 2026-12-27 only the age was checked, so a failed night stayed silent for about 6 hours |
| `svc:tailscaled` | `systemctl is-active` | not `active` (crit) |
| `cron:*` | MeetTrack logs: `ingest_entries`, `supervise`, `coverage_check` and `discover` cron logs | error markers in the last 50 lines (warn); for `discover` and `coverage_check`, any line after the last finished run instead (warn); also no finished run for too long: over 3h for `discover`, over 26h for `coverage_check` (warn). In `ingest_entries`, a 404 on a meet's PDF, the "pre-seed incomplete ... write errors 0; will retry" summary (only when every failed read it counts is one of those 404 lines) and a file rejected as another meet's are info before the meet's start date (registry read; counted on stderr, never paged); on the meet day, or with no known date, they page as before |
| `cron-logs:coverage` | which configured cron logs were readable | none of them is readable, so the log check is blind (warn) |
| `proc:orphans` | `ps -eo pid,ppid,etime,args` | a `codex` process has PPID 1 and ≥6h elapsed (warn) |
| `meets.freshness` | `meet_registry` (racing hours, Lisbon) | a meet `failed` in 24h (crit); a live writer's `last_ingest_at` ≥30/75 min old while a published event has no results (warn/crit); events missing results or tick errors (warn); a live meet unlaunched ≥30 min (warn) |
| `meets.liveness` | `meet_registry.coverage_at` (racing hours) | a live PDF writer's last tick ≥10/30 min ago (warn/crit); a tick stamp >5 min in the future, a clock or data fault (warn) |
| `meets.clock` | `zoneinfo` `Europe/Lisbon` | the zone cannot be resolved, so the meet rules read racing hours and dates as UTC (warn; also a line in `logs/runs.log.err`) |
| `alertwatch` | `~/.local/state/alert-watch/` (when installed) | the oldest inbox message is over 20 min old, the newest run is stuck past its time limit, the login expired, a note to Rex was lost, or a pause is over 6 h (warn). A single failed run is ok here: the dispatcher sends its own failure note (2026-12-06). Run records: `~/.local/state/alert-watch/runs/` |

Error-marker matching ignores `key=value` counters (e.g. `failed=0`), empty JSON counters
(`"failed": 0`, `"error": null`) and JSON per-item data lists (`"quarantined_items": [...]`,
`"articles": [...]`) so metric lines and standing item notes don't read as failures. A
missing log is skipped (the job may be paused); the coverage check names what was missing.

The hourly discovery log (`cron:meettrack-discover`) writes only 2 lines a good run, so a
crash would stay in a 50-line tail for about a day and repeat its alert every 6 hours.
For that log the watchdog judges only what comes after the last finished run
(`RUN_END` in `run.py`). A finished run is its `[<time>] [discover] scraped=...` line, then
its notes (`[twin]`, `[reuse]`, `[annp note]`, `[probe warn]`; a note's error text may span
lines), then its `[<time>] [discover] probed=N/M candidates` line. Between the two, only
another `[<time>] [discover]` line or a `Traceback (most recent call last):` line breaks
the run. So:

- One failed run alerts once; the next good run clears it.
- A failure that lasts alerts again every 6 hours while it lasts.
- The blind-index path prints `probed=` with no `scraped=` line, then its `[discover] ERROR`,
  so it never counts as finished and still alerts. That holds even if the step between
  those two lines crashes: cron sends stdout (buffered) and stderr (written at once) to one
  file, so that traceback lands before the `probed=` line, and it is still judged.
- A `[probe warn]` line inside a finished run never alerts. Blocked live meets alert from
  the supervisor's own `[probe ERROR]` line instead. A run with no `probed=` line yet is
  judged in full, so there a `[probe warn]` with an error word counts. A poll does not see
  a run half-written in practice: stdout reaches the file only when the run ends.
- A good run prints nothing after `probed=`, so any other line after the last finished run
  warns, even with no error word in it: a run that did not finish (for example a shell
  error such as `python3: not found`), or splash_poller changed those lines. Then update
  `RUN_END`. A log with lines but no finished run at all is judged the same way.
- A crashed run's buffered `scraped=` line can land after its traceback and pair with the
  next run's `probed=`. That next run is then a blind-index run (no `scraped=` of its own),
  which always prints its `ERROR` after `probed=` or, if it crashes first, a traceback
  before it that breaks the pair. So the false pairing cannot hide a failure today.
- Limit. A poll that lands while a run is writing to stderr could see a half-written run
  and alert once (runs start at :17 and take seconds; polls are at :00 and :30).
- A discovery cron that stops running, or a run that hangs and holds its `flock`, writes
  no line. So the same check also warns when the last finished run is more than 3 hours
  old (`RUN_MAX_AGE_H` in `run.py`). The time is the one on that run's `probed=` line. A
  good run every hour leaves it at most 43 minutes old at a poll, and two missed runs at
  most 2h43m, so the third missed run warns. It keeps the name `cron:meettrack-discover`:
  an outage that keeps crashing is one alert stream, and its error lines stay as the
  evidence. An unreadable time warns too. An empty log is not timed.
- A discovery cron paused on purpose now warns every 6 hours. To pause it quietly, also
  take `meettrack-discover` out of `RUN_MAX_AGE_H`.
- The regex verdict recorded by the Jev shadow uses this same rule (`cron_log_status`),
  without the age. Jev itself is still sent the last 50 lines, so after a recovered crash
  Jev's own answer can differ from the rule's. Both are only recorded; nothing reads them
  back.

The daily coverage check log (`cron:meettrack-coverage`) writes one line a good run, so a
crash would stay in a 50-line tail for weeks and repeat its alert every 6 hours. Its
`RUN_END` entry is a small line parser (`_CoverageRunEnd` in `run.py`). A good run prints
only its summary, `[<time>] [coverage] season=... sent=N failed=0`, last. Errors print
before it, in the same run, and there is no start line. So a run is the text since the
previous `[<time>] [coverage] season=` line of any shape (or the start of the log), and it
is finished when its summary has the known shape with `failed=0` and no `[coverage] ERROR`
line is in that text. Exit paths of `coverage_check.py`:

- Good run: the summary line only (all 25 real runs to 22 Nov 2026).
- Telegram refused a message: `[coverage] ERROR <key>: Telegram refused ...`, then a summary
  with `failed=1` or more. Not finished, so it warns. The job retries the next day.
- Calendar unreadable: `[coverage] ERROR calendar: ...`, then a summary with `failed=0`. Not
  finished, so it warns every 6 hours while the calendar stays broken. (The job itself says
  so on Telegram only once a season.)
- A crash (a traceback) or a shell error: no summary, so everything after the last finished
  run warns.
- Notes (`[coverage warn] ...`, `tg-send:` lines on stderr) inside a finished run never alert.
  A crashed run's traceback joins the next run's text and is allowed there, so the next good
  run clears it.

A failed run warns at the next poll and every 6 hours after, until the next morning's run
clears it. If splash_poller changes the summary line, every run after the change warns
until `_CoverageRunEnd` is updated, and a log left with no known summary at all (after a
rotation) warns too. Limits:

- A run that printed a `[coverage] ERROR` line but no summary (another check held its
  lock, or it crashed after the ERROR) keeps the warning one run longer, since the next
  run's text still holds that line.
- The job and the watchdog both start at 07:00. A poll that reads the log while the run is
  still writing (a `tg-send:` line on stderr comes before the summary) can alert once; the
  next poll clears it.

A coverage cron that stops running writes nothing. Neither does a run that hangs and holds
its `flock`, and the next day's run is then skipped without a line. So the same check also
warns when the last finished run is more than 26 hours old (`RUN_MAX_AGE_H` in `run.py`):

- The time is the one on the summary line, taken seconds before the run ends.
- The cron runs at 07:00 Lisbon time, which is 06:00 UTC in summer. The autumn clock change
  leaves one 25-hour gap between runs, and 26 hours covers it.
- A missed run warns at the first poll past 26 hours, about two and a half hours after it
  was due (one and a half on the autumn clock change day, three and a half on the spring
  one), then every 6 hours until a run finishes.
- A failed run is not a finished run, so it does not reset the age. The outage stays one
  alert stream under `cron:meettrack-coverage`, with the failed run's lines as evidence.
- An unreadable time warns too, and so does a time with no zone offset. An empty log is
  not timed, so a cron that stops just after its log is emptied (a rotation) is not seen.
- A coverage cron paused on purpose now warns every 6 hours. To pause it quietly, also take
  `meettrack-coverage` out of `RUN_MAX_AGE_H`.

## Jev shadow mode (shadow only)

`jev_shadow.py` asks Jev (TypeSafe's typed judge, pinned to `jev-1.13.0`) the question
the regex answers: does this log tail show a failure a person should look at? Each
answer is appended to `logs/jev-shadow.jsonl` beside the regex's verdict. **Nothing reads
that file back.** No status, alert or escalation depends on it, it runs after the poll's
result is emitted, it is skipped on `--dry-run`, and any failure in it is swallowed.

- Turn off: `enabled = false` under `[jev_shadow]` in `monitors.toml`, or
  `WATCHDOG_JEV_SHADOW=0`. With no `TYPESAFE_API_KEY` (environment or `~/.env`) it does nothing.
- What is sent: the last 50 lines, redacted (emails, customer rows, mail subjects, JSON
  item lists, URL queries, token-like strings, social handles). Only the redacted tail is stored.
- Which logs: the alerting `CRON_LOGS` plus the shadow-only list in `monitors.toml`.
  Data scope is public and operations data only. Do not add a log that carries
  customer, student, personal-email or financial detail.
- A tail is judged once, when it changes. One pass is capped at 20 seconds.
- Compare the two: `python3 -m watchdog.jev_shadow report`. Bands: under 0.3 ok, 0.7 and
  over alert, between them gray. Those lines came from one replay of 116 real tails
  (`docs/jev-assessment-2026-09-18.md`, Test 4) and are what the shadow data is for re-checking.

## Spike monitoring (rate/volume, not just failures)

The failure checks above answer *"did something error?"*. The spike monitor answers
*"is something doing far more than normal?"* — the gap that let a weekend splash_poller
restart-storm burn through Supabase writes while every poll still read "all ok".
Config lives in [`monitors.toml`](monitors.toml) (data, not code; no secrets):

| Layer | Watches | Fires when |
|---|---|---|
| **1 — log counters** | `relaunched`/`launched` (supervise), `ingested` (ingest), summed over the recent window | value ≥ budget |
| **1 — processes** | live `poller.py` count (`ps`) | count ≥ budget |
| **2 — Supabase** | row counts of hot tables (`results`,`splits`,`swimmers`) via read-only PostgREST | rows/hour ≥ budget. The count is the planner's estimate, which moves in steps: a step is divided by the time since the estimate last moved (`since` in metrics-history.json), not by the poll interval. Accepted limit: a burst after a long flat stretch is diluted on its first step and caught only if the estimate moves again (a writer that keeps writing moves it; a one-off burst that stops is not paged by this rule) |

Detection uses **hard budgets** (no cold-start, no tuning). Every metric value is logged
on **every poll** (`metrics:` lines in `logs/runs.log`) so you can calibrate the budgets
and add statistical thresholds later. Supabase needs `SUPABASE_SERVICE_ROLE_KEY` in the
environment — the runner sources it from `WATCHDOG_ENV_FILE` (default
`/home/dev/projects/splash_poller/.env`) **inside a subshell**, so the investigator agent
never inherits the secret.

### Layer 3 — Supabase spend cap (manual, do once)

The watchdog is the in-system tripwire; the provider-side cap is the seatbelt that stops
spend even if the VPS is down. In the Supabase dashboard for project
**`moaagxigxjyuuqygoqfg`**: *Organization → Billing → Cost Control* — set a **spend cap**,
and *Project → Settings → Billing* — add a **usage alert** email. This isn't code; it's a
two-minute config that backstops everything above.

## Flap suppression

`triage()` re-alerts a problem only when it's **new**, has **worsened**, or the
**cooldown** (6h) has elapsed since the last alert. Recovered checks drop from state.
Nothing is silently dropped — every poll appends to `logs/runs.log`.

## Delivery evidence

The pre-check stages `watchdog/delivery-pending.json` before alert delivery.
Only a valid `tg-send` provider receipt moves the proposed cooldown state into
`state.json`. A definite rejection remains retryable on the next 30-minute poll.
A timeout or other uncertain send remains visible and is not sent again
automatically. The last accepted provider receipt is retained in
`watchdog/delivery-last.json`. Provider acceptance is not human receipt.

## MeetTrack "expected but missing" monitor

`run-expect.sh` (cron, every 5 min) runs `expect_run.py`: it states what should
have happened on each live Portugal meet (start list by T-24h, writer ticking,
results flowing, every published event in MeetTrack within 20 min, the database
answering) and alerts directly on Telegram when it did not, with hourly
reminders, a RESOLVED line, and a deterministic investigation written to
`logs/investigations/`. `./watchdog/run-expect.sh --dry-run` prints today's
expectations without sending or saving state, but its investigations still read
the hosts' live pages. Design, alert policy and how to add an expectation:
[`docs/meettrack-expectations.md`](../docs/meettrack-expectations.md).

After the 7 Nov 2026 Leiria, Alapraia and Ponte da Barca alerts:

- `results:*` judges each published event on its own. An event is late when it
  has lacked most of its results for 20 min since a later event was published.
  The newest published event is being swum, so it never counts. The alert
  resolves when the late events catch up, not when the whole day is clean.
- Its reminders wait while things move: no reminder while late events gain
  results or the writer writes any result for the meet. Once nothing has moved
  for an hour, it reminds every hour ("nothing new for 1h05").
- Rows that share an event number count as one event (results added up, the
  larger start list), for `results:*`, `schedule:*`, the source note and the
  investigation's totals.
- A PDF writer whose counters are missing or older than 30 min makes
  `results:*` "not judged": never resolved, never paged until the counters are
  fresh. The clocks keep their start times, so an event can be overdue at once
  on recovery. A racing alert that is not judged at 22:00 closes
  then, like a missed one.
- `first:*` pages when the host lists result files and MeetTrack has none for
  60 min. When the writer sees the host has published nothing, it never pages
  without a known start time, and pages 180 min after a known start. Only when
  the writer cannot see the host (no tick counters, no meet row, old counters)
  does the old clock apply: 60 min after a known start, else 17:00.

While it runs, this watchdog's own meet rules stand down (`defer_to_expect`);
if it stops for 15 minutes they take over and `meets.expect-heartbeat` warns.
Meet alerts here repeat after 1 hour, not 6. An unreadable registry is a crit
(`meets.registry`), never a silent skip.

## Boundary

The investigator agent runs with `--allowedTools Read` only. The wrapper sends
its result through `bin/tg-send`; the agent has no send tool.

**MeetTrack alerts do not wait on the model.** When a `meets.*` check fires, or the
pre-check itself fails, the wrapper sends the plain report straight through
`bin/tg-send` and records that receipt as the delivery. The wrapper then releases
`logs/run.lock`, so the next watchdog run is never held up by the narrative. The
investigator runs under its own `logs/narrative.lock` (a second narrative is skipped
while one still runs), capped by `WATCHDOG_CLAUDE_TIMEOUT` (default 600 s) plus a
30 s kill grace, and its narrative follows as a second message, best effort:
`narrative=sent|send-failed|unavailable|skipped` in `logs/runs.log`.
Every other alert keeps the investigator-first path. (On 3-5 Oct 2026 every
investigator run hit the weekly usage limit, so no alert left the box all weekend.)

The investigator only runs under coreutils `timeout(1)` with `--kill-after`; the
wrapper test-runs exactly that invocation first. When `timeout` is missing or does not
support it, the investigator never runs: every alert, MeetTrack or not, goes out on
the direct path (`investigator=skipped no usable timeout(1)` in `logs/runs.log`), with
no narrative.

Every alert send is capped too: `bin/tg-send` keeps its own 30 s request budget, and
the wrapper wraps it in `timeout` (`WATCHDOG_SEND_TIMEOUT`, default 60 s). A capped
send may already have been accepted, so it is recorded `uncertain` and never replayed.

## Automatic fixers (no AI)

The watchdog itself only reports. Next to it, small fixers act on the cases where the
fix is known, safe and undone on its own. Each one acts at most once per cooldown,
honours the pause file `~/.local/state/heal/pause` (planned work; removed after 2
hours), keeps its own lock, state and outbox in `~/.local/state/heal/`, and sends one
line per action: a success word (FIXED, RESTARTED, STARTED, RERAN, CLEANED, STOPPED), which
alert-watch ignores, or PROBLEM, which alert-watch looks at. Each has `--dry-run`.

| Fixer | Cron | Acts when | Does |
| --- | --- | --- | --- |
| `watchdog.heal` | every 5 min | a service runs but gives no HTTP answer twice | restarts it once per 6 h (never T3) |
| `watchdog.fix_backup` | every 15 min | no verified off-site backup for 30 h (the age part of `check_backup`; a failed run alone does not start one) and none running | starts one backup run per 6 h; after a PROBLEM, nothing until a backup passes |
| `watchdog.fix_jobs` | every 15 min | a job in `fix_jobs.JOBS` has a run too old with a clean log (a missed run) | reruns it once through `alertwatch.rerun.rerun()`, sharing alert-watch's 6-hour mark |
| `watchdog.fix_orphans` | :10 and :40 | a `codex` process adopted by init or `systemd --user` has run 3 h, writes into a pipe nobody reads (hidden processes that could have inherited the pipe count as readers), and is not inside a systemd service | stops it (TERM, then KILL) through a pidfd, re-checking every rule before each signal; once per process; never anything not named `codex`/`codex-*`; output to a file or terminal is left to the watchdog report |
| `watchdog.cleanup` | hourly | server disk 80% full, Mac under 15 GB free | removes the explicit list in its docstring and logs what it freed (no Telegram: the watchdog owns the server disk alert, with mini-guard as the 99% backup alarm, and mini-guard owns the Mac's); still 85% after that: one log line a day naming what is left (idle `node_modules` too, never removed automatically); PROBLEM on Telegram only when the cleanup itself fails (the Mac step over ssh) |

The restic runner also clears stale repository locks before each backup
(`offsite-backup/backup.py`, `clear_stale_locks`).

Cron lines (add by editing the crontab as a file, never through a pipe):

```
*/5 * * * *  cd /home/dev/projects/ai-harness && /usr/bin/python3 -m watchdog.heal >> watchdog/logs/heal.cron.log 2>&1
*/15 * * * * cd /home/dev/projects/ai-harness && /usr/bin/python3 -m watchdog.fix_backup >> watchdog/logs/fix_backup.cron.log 2>&1
*/15 * * * * cd /home/dev/projects/ai-harness && /usr/bin/python3 -m watchdog.fix_jobs >> watchdog/logs/fix_jobs.cron.log 2>&1
23 * * * *   cd /home/dev/projects/ai-harness && /usr/bin/python3 -m watchdog.cleanup >> watchdog/logs/cleanup.cron.log 2>&1
10,40 * * * * cd /home/dev/projects/ai-harness && /usr/bin/python3 -m watchdog.fix_orphans >> watchdog/logs/fix_orphans.cron.log 2>&1
```

## Architecture

- `triage.py` — failure checks: pure functions over collected text → `CheckStatus`.
  Unit-tested (`tests/test_watchdog_triage.py`).
- `metrics.py` — spike checks: pure rate/budget functions → `CheckStatus`. Unit-tested
  (`tests/test_watchdog_metrics.py`).
- `monitors.toml` — spike-monitor config (log counters, processes, Supabase tables + budgets).
- `run.py` — collects real signals, loads/saves `state.json` + `metrics-history.json`,
  triages, emits the report + `WATCHDOG_JSON:`/`WATCHDOG_METRICS:` lines. Plumbing tested
  in `tests/test_watchdog_run.py`.
- `run-watchdog.sh` — cron entry; parses the pre-check, escalates to the agent.
- `prompts/investigate.md` — the read-only investigator prompt.

## Activate after review

No runtime was changed by this repair. After the reviewed commit reaches the
main checkout, run `pytest -q tests/test_watchdog_delivery.py tests/test_watchdog_retry.py tests/test_watchdog_wrapper.py`
and `watchdog/run-watchdog.sh --dry-run`. The existing 30-minute cron entry then
uses the repaired wrapper automatically. The dry run does not send or commit
notification suppression.

The wrapper owns one file lock across precheck, investigation and delivery. It persists an `attempting` delivery before calling Telegram; interruption requires inspection, not automatic replay. An accepted receipt is saved before cooldown state, and a later interrupted local commit resumes from that receipt without sending again. `--dry-run` passes through to the precheck and does not stage pending delivery, cooldown or metric state. The wrapper may still append its diagnostic run log. State writes sync the file and directory.
