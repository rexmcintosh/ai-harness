# alert-watch

> **Status 2026-12-02:** **Active.** The dispatcher cron line (every 2 min) went live on 2026-11-15; act mode since 2026-11-27 (`alertwatch/config.toml` `mode = "act"`; Rex's dated rule in `~/.claude/CLAUDE.md`); Rex's Telegram replies to @meettrack_bot start runs since 2026-11-29 (`alertwatch.telegram_in`, every minute). The header's "not installed yet" is out of date.

**Contract:** v1.0 · **Date:** 2026-11-15 · **Entrypoint:** `python3 -m alertwatch.dispatch` (cron every 2 min, not installed yet) · **Capture:** `bin/tg-send`

## Purpose and authority

Every `tg-send` message is copied to `~/.local/state/alert-watch/inbox/` before it is sent. The dispatcher sorts new messages with `alertwatch/rules.toml` and starts one `claude -p` run for the ones worth a look. The run's authority is `alertwatch/POLICY.md`, approved by Rex on 2026-11-14 and 2026-11-15:

- alone: restart a stuck or crashed meet writer (the restart helper sends SIGTERM; the supervisor relaunches), rerun a listed job once, clear a stale lock, fix code in `splash_poller` or `ai-harness` and merge and push it after tests and the council review, revert an alert-watch merge whose check failed;
- shared with the no-AI fixer `watchdog.fix_jobs`: the rerun list and its once-per-6-hours mark (`reruns.json`). fix_jobs calls `alertwatch.rerun.rerun()` directly, in any mode, only for a listed job whose last run is too old while its log is clean (a missed run, such as one due while the server was off). A failing job stays for the alert-watch run and Rex. The CLI `python3 -m alertwatch.rerun` keeps its `mode = act` gate;
- never alone: database writes, crontab, units, config or `.env` changes, messages to anyone, merges outside the procedure or on denied paths.

Merges, reverts and restarts go only through checked helpers (`alertwatch/merge.py`, `alertwatch/restart.py`), which apply the rules at the moment of the action and append to `~/.local/state/alert-watch/actions.jsonl`; the run's deny rules block doing them directly. In `mode = "diagnose"` the run only reads and explains, with an allowlist of read-only tools. `mode = "act"` is live since 2026-11-27: Rex gave the go, the dated section is in `~/.claude/CLAUDE.md`, and he accepted both open gates (the run holds the normal database key behind `MEETTRACK_DB_READ_ONLY`, and there is no OS sandbox). The retirement test below starts on that date: review on 2026-12-25.

It owns `~/.local/state/alert-watch/`. **Secrets, names only:** none in its own code; its notes go out through the MeetTrack bot token file `~/.config/meettrack/telegram.env` (config `tg_env`), read by `tg-send`. The run inherits the cron environment; `venice-delegate` and `splash_poller/config.py` load their own keys.

## Success and evidence

Success for a message: its run record in `runs/<run-id>.json` has `status: ok` and a parsed result whose entry verdicts cover it, and Rex got the note (`note_status: accepted`) when the run found something real. For a merge: its `actions.jsonl` line names SHAs that are on `origin/main`, and any `pending_checks` item later produced a check run. Inspect `runs/`, `done/`, `failed/` and `dispatch.log`.

## Failure, escalation, and gaps

A failed run (crash, time limit, unreadable result) sends a failure note from the dispatcher itself. Three failed runs in a row write `PAUSED` and send one note. A usage limit backs off until the reset and does not count as a failure. An expired Claude login (added 2026-11-27, after the 21-27 Nov pause) is not a failure either: one note says so, this applies only when the run's JSON proves no model call answered (any other login error is an ordinary failed run), the reports wait in the inbox, a run is tried again every `login_retry_s` (15 minutes), and the watchdog check warns by name until a run works. The watchdog `alertwatch` check (on once `ENABLED` exists) warns when the oldest inbox message is over 20 minutes old, the newest run failed or hit an expired login. A run that may have acted is never replayed.

Gaps: the database rule is enforced by policy plus `MEETTRACK_DB_READ_ONLY` in `db.py`, which a Bash command could unset. Jobs that call the Telegram API directly (`diem/report.py`, Romance Empire `tiktok_replies.py`) are not captured. Rex replies from Telegram (since 2026-11-28, `alertwatch/telegram_in.py`): his text message to @meettrack_bot, from his own user id in his private chat, becomes a run on its own, first and past the run caps, with his words as the instruction (POLICY.md, "Messages from Rex"). Only a message that starts with "do it: <step>", in act mode and under 6 hours old, runs without `MEETTRACK_DB_READ_ONLY`; any other message keeps the database read-only. The daily merge cap and the denied paths still hold. Trust rests on Telegram's sender id: anyone who can send as Rex's Telegram account can instruct a run. Since 2026-11-29 "yes A7" approves the stored ask A7 (`alertwatch/asks.py`): the run gets exactly the stored step, as his "do it: <step>". Since 2026-11-30 the note shows a plain line for each ask, with a tag for each kind of change, and the step itself only on "more A7"; the run writes both, so the plain line is only as true as that run.

## Retirement test

After four weeks of `act` mode: if most runs end in "needs you", or a merge had to be reverted twice for the same cause, turn it off and review.
