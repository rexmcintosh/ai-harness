# alert-watch: Telegram reports become fixes

Every message sent through `bin/tg-send` is also written to a local inbox. A
dispatcher picks up new messages every 2 minutes and starts one Claude run. The run
decides which messages are real failures and handles them inside Rex's approved
authority: live steps (writer restarts, one rerun of a job, stale locks) and code
fixes that it tests, reviews with the council, merges and pushes. Rex gets one
Telegram note per run.

Design: [`docs/superpowers/specs/2026-11-15-alert-watch-design.md`](../docs/superpowers/specs/2026-11-15-alert-watch-design.md).
The run's rules: [`POLICY.md`](POLICY.md). Settings: [`config.toml`](config.toml).
What reaches a run: [`rules.toml`](rules.toml). Contract:
[`docs/contracts/alert-watch.md`](../docs/contracts/alert-watch.md).

## Where things are

All state is under `~/.local/state/alert-watch/` (mode 700; override `ALERT_WATCH_STATE`).

| Path | What |
|---|---|
| `inbox/` | captured messages waiting for the dispatcher (one JSON file each) |
| `batch/<run-id>/` | the messages a run is working on |
| `done/<run-id>/`, `failed/<run-id>/` | handled messages (pruned after 30 days) |
| `runs/<run-id>.json` | one record per run: messages, status, Claude session id, result |
| `state.json` | usage-limit backoff, cap notes, enqueued checks |
| `reruns.json` | when each job was last rerun |
| `actions.jsonl` | every merge, revert and restart a helper made (the merge cap counts these) |
| `worktrees/` | the runs' fix worktrees (never inside a main checkout) |
| `ENABLED` | present = the dispatcher is installed; turns on the watchdog check |
| `PAUSED` | present = no new runs |
| `dispatch.log` | the dispatcher's own log (from cron) |

Open a run: `cd ~/projects && claude --resume <session id>`. Every note ends with
that line.

## Commands

```
python3 -m alertwatch.dispatch --dry-run   # list the inbox and how each message is sorted
python3 -m alertwatch.dispatch             # one dispatcher pass (cron does this)
python3 -m alertwatch.rerun <job>          # rerun a listed job once (the run uses this)
python3 -m alertwatch.restart restart <key> # stop a meet writer; the supervisor relaunches it
python3 -m alertwatch.restart history       # restarts in the last 24 hours
python3 -m alertwatch.merge merge <repo> <worktree>   # checked fast-forward merge and push
python3 -m alertwatch.merge revert <repo> <sha>       # revert an alert-watch merge
python3 -m alertwatch.dbread <table> [filters]        # read-only database rows
python3 -m alertwatch.gitinfo <repo>                  # recent commits and changed file names
```

The run never pushes, merges, reverts or kills by itself (those shell commands are
denied). The helpers check every rule at the moment of the action and refuse with
the reason when one fails.

Pause: `touch ~/.local/state/alert-watch/PAUSED`. Start again: delete the file.
The dispatcher pauses itself after 3 failed runs in a row and says so in Telegram. An expired Claude login, in a run whose JSON proves no model call answered, is not a failed run: one note says to log in again (on the VM run `claude`, then /login), the reports wait in the inbox, and a run is tried again every 15 minutes. A login error without that proof (after model work, on a timeout, or with no JSON) is an ordinary failed run, and its failure note says to log in.
Deleting `PAUSED` resumes it: the failures that caused the pause do not count again.
Capture off for one command: `ALERT_INBOX_DIR=off`.

When a run exits cleanly but its result fails validation, the run record and
failure note name the problem. A blank note is allowed only for a report with
quiet verdicts (`not_a_failure` or `same_as_run`) and all other lists empty.
A confirmed fix and a reply to a direct message both need a note. A run that
may have acted is never replayed.

## Rollout

1. **Capture.** Merging this branch turns capture on at once: every job calls
   `~/projects/ai-harness/bin/tg-send` from the main checkout. Let the inbox fill for
   a day, then check the sorting with `--dry-run`.
2. **Diagnose for 48 hours.** Install the cron line below with `mode = "diagnose"`
   (the committed default), and `touch ~/.local/state/alert-watch/ENABLED` so the
   watchdog check starts. A diagnose run has read-only tools only (an allowlist, not
   `--dangerously-skip-permissions`); every action is a "Needs you" line.
3. **Act.** After Rex approves, add the section below to `~/.claude/CLAUDE.md`,
   set `mode = "act"` in `config.toml`, and merge that change.
   **Done 2026-11-27.** Rex chose to switch without the two gates (a read-only
   database key and an OS sandbox) and accepted both gaps. Back to diagnose: set
   `mode = "diagnose"` and merge, or `touch ~/.local/state/alert-watch/PAUSED`.

## Replies from Telegram

Reply to any alert-watch note (or write to @meettrack_bot) in Telegram. Each minute
`python3 -m alertwatch.telegram_in` reads the bot's new messages. Only a text message
from Rex's user id (`rex_user_id`), in his private chat, not older than
`reply_max_age_s` (6 hours), is kept; the first pass ever skips what was waiting. It
goes to the inbox as source `rex-telegram` with the note it replies to, and Rex gets
"got your message" with what it waits for, if anything. The dispatcher runs it alone,
before any report and past the run caps. His words are the instruction: "do it: ..."
approves that step, a database write included (only such a message, in act mode and
under 6 hours old, runs without `MEETTRACK_DB_READ_ONLY`). Never: messages to anyone, keys or tokens, denied paths; the merge cap holds.
The run always answers with a note. State: `telegram-in.json` (the update offset).

### Short notes, asks and reminders (2026-11-29)

A note is at most 3 short lines (`note`); the whole story is the run's `details`.
Each decision a run needs from Rex is an ask (`needs_rex` item `{"ask", "step",
"about", "changes"}`): the dispatcher gives it the next id. Rex reads the plain line
(`ask`) with a tag for each kind of change (`code change`, `restart`, `database
change`, from `changes` and from words in the step); `more A7` shows the exact
step. A plain line that looks like code (a branch, path, file or run name, a
commit id, over 100 characters) is replaced with "Approve the next <about> step".
Notes, `list` and reminders all show asks the same way:

```
Waiting on you:
A2  Put the Coruche gender fix live (code change).
Reply yes A2 or no A2. Reply more A2 for details.
```

One open ask per topic (`about`): a new ask on a topic replaces the open one
(`replaced`, with `replaced_by`), so Rex never gets a chain to answer in order.
Closed asks are not listed in notes. State: `asks.json` under `asks.lock`
(`alertwatch/asks.py`). Rex's short replies are answered by `telegram_in.py`
itself, with no run (one message may hold several: `yes A1 and yes A2`,
`yes A1, no A2`):

| Reply | What happens |
|---|---|
| `yes A7` (or `yes` in reply to a note with one ask; to a note with no ask, a plain `yes` goes to a run) | The stored step goes to the inbox as his `do it: <step>`, with `ask_id`; the ask is `approved`. After that run: `done` (verdict `fixed` or `live_step`), `open` again if the run ended without doing it (or `replaced` when that run asked a new step on the same topic), or `uncertain` if it failed (it may have done part of the step, so it is not offered again). A yes still waiting after 48 h (alert-watch was down) is taken back and the ask is open again. |
| `no A7` | The ask is closed (`declined`). |
| `more A7`, or `more` in reply to a note | The ask, the run's note and `details`, and its `claude --resume` line. |
| `list` | What waits on him. |
| `help` | How to answer. |

Any other text is an instruction for a run, as before. A run sees the open asks in
its prompt and closes the ones it finished or replaced (`closes`).

Reminders (since 2026-12-06): one combined message, at most one a day (Lisbon
date, `reminded_on` in `asks.json`), never in `quiet_hours` (22:00 to 08:00
Lisbon). It goes out once an open ask has waited `ask_remind_first_s` (2 h) since
Rex last saw it, lists the open asks (up to twenty, then "and N more: reply list"), and carries the day's news (an ask that
expired, a yes that never started, a run that did not finish). A refused send
does not use up the day. Any message the bot sends that names an open ask (a
note, a reply, `list`) restarts that ask's wait. An ask with no answer closes
after `ask_max_age_s` (48 h) and is filed in the Chief of Staff issues folder
(config `issues_dir`). An ask opened again after a yes that stopped short starts
its age and reminder count again.

Handoffs (since 2026-12-06, `alertwatch/handoff.py`): a `needs_rex` item whose
branch touches a denied path (checked from the branch's diff, never from its
words), or that the run marks `"session": true`, never becomes a phone ask. The
dispatcher files one issue per topic in `issues_dir` (README template, with the
branch, SHA and the run's test result; found again by its `alert-watch key` line,
so a replay or a later run updates the same file), sends Rex one line the first
time ("Sent to the Chief of Staff for a session: ..."), and closes open asks on
that topic as `handed_off`. A file that cannot be written is kept in
`state.json` (`unfiled_handoffs`) and tried again each pass. The folder is never
committed from here.

The prompt lists up to 20 open fixes from the WorkOS issues folder. It puts
topics mentioned in the reports first, then sorts by file name, newest first.
It includes the topic, repository, latest branch and commit, issue path and run
reference. `python3 -m alertwatch.handoff` shows the full list. Both reads skip
archived, done and shelved issues and expired asks with no fix. Neither read
creates files or follows issue symlinks. Only single-link regular files up to
256 KiB are read. A missing folder, damaged record or unreadable file flags
the list as incomplete and shows the affected paths. A note without an
alert-watch filename or key can use a different text encoding. A file too
large to check for a key still blocks filing. WorkOS owns the folder.
The dispatcher checks the key in top-level Markdown files even after a
rename. It queues filings for retry if the open inbox scan failed. Restore
the folder or repair the named paths to resume filing on the next pass.
Links to earlier issues in `decided/` are best effort. A missing or unreadable
archive never decides whether a fix is open.

An unchanged repeat reuses the handoff even after the 24-hour run history
expires. The session checks the full list and branch before starting work.
Only the existing filing code appends updates. It leaves human edits in place
and retries if the file changed during the scan. It preserves the original key
when a unique topic in the same repository differs in case, spacing,
punctuation or a phrase like “fix for the”. A shared branch alone is
insufficient to combine different topics. If only one of two matching fixes
names the repository, filing waits for the missing information. An exact
match and a second equivalent topic in the same repository are ambiguous.
The dispatcher waits until only one open match remains.

The Linux dispatcher creates a new issue with an unnamed temporary file
(`O_TMPFILE`) and gives it one name through `/proc/self/fd` after writing.
If the filesystem lacks this support, the handoff stays queued.
The dispatcher checks again just before publication and reuses a matching
issue that appeared during preparation. It checks again after publication.
If an editor publishes a second name at the same instant, both files stay
intact and the filing stays queued. Closing one duplicate lets the next
pass resolve the handoff.

An editor can take an exclusive `flock` on an issue to pause updates to it.
The dispatcher takes this lock for an append, then checks the saved contents
and file identity before it reports success. Other editors can still save
after that check. Keep the key and the update comments when editing. Only
complete updates count. A retry finishes a partial append if the bytes match,
even on another day. A different update to that issue waits for the retry.
An interrupted update shows as `update_pending` with the last complete fix.

A watchdog page whose every issue is the `alertwatch` check is not looked at
(rule `watchdog-about-alert-watch` in `alertwatch/rules.py`): a run cannot fix
alert-watch from inside alert-watch.

The merge helper refuses only unsaved changes in the files the merge (or revert)
changes; unsaved work in other files of the main checkout stays as it is, so it
never turns into a chore for Rex. The merge output names those files
(`unsaved_elsewhere`): a restarted writer runs them too, so the run reports them.

The meet monitor sends Rex one line per alert (`watchdog/expect_alerts.py`
`render_short`); `tg-send` keeps the full alert for alert-watch through
`ALERT_CAPTURE_TEXT`.

```
* * * * *  cd /home/dev/projects/ai-harness && /usr/bin/flock -n /home/dev/.local/state/alert-watch/telegram-in.lock /usr/bin/python3 -m alertwatch.telegram_in >> /home/dev/.local/state/alert-watch/telegram-in.log 2>&1
```

### Cron line (stage 2)

```
*/2 * * * *  cd /home/dev/projects/ai-harness && /usr/bin/flock -n /home/dev/.local/state/alert-watch/cron.lock /usr/bin/python3 -m alertwatch.dispatch >> /home/dev/.local/state/alert-watch/dispatch.log 2>&1
```

Install it by editing a file, never through a pipeline (a `cat` alias wiped the
whole crontab on 2026-07-07):

```
crontab -l > ~/.local/state/alert-watch/crontab.before
cp ~/.local/state/alert-watch/crontab.before ~/.local/state/alert-watch/crontab.new
# add the line above to crontab.new with an editor
crontab ~/.local/state/alert-watch/crontab.new
crontab -l | diff ~/.local/state/alert-watch/crontab.before - # shows only the new line
```

Rollback: `crontab ~/.local/state/alert-watch/crontab.before`, then
`rm ~/.local/state/alert-watch/ENABLED`.

### `~/.claude/CLAUDE.md` section (stage 3, needs Rex's approval of the words)

```
### alert-watch runs (2026-11-27)
Rex approved that alert-watch runs (started by `alertwatch/dispatch.py`, with
`ALERT_WATCH_RUN=1` set) may take the live steps and merges listed in
`~/projects/ai-harness/alertwatch/POLICY.md` without asking. That policy is Rex's
standing rule for those runs only. Every other session keeps the merge protocol.
```

## Guard rails

- `diagnose` mode: an allowlist only: Read, Grep and Glob (they honor the
  credential and `.env` deny rules), `ls`, `stat`, and the read-only helpers
  `alertwatch.dbread`, `alertwatch.restart history` and `alertwatch.gitinfo` (commit
  lines and file names, never contents). No `cat`, `grep`, `git log/show/diff`, `wc`
  or `date`: each can print a file's contents past the deny rules. Everything else is
  refused. Proved with real runs on Claude Code 2.1.317 on 2026-11-15, planted
  secrets included.
- Only messages to `watch_chats` (Rex's chat) are captured or claimed; a capture
  whose chat cannot be proven is never claimed and is deleted after an hour.
- The run gets a whitelisted environment, and credential files are denied in both modes.
- `act` mode: `--dangerously-skip-permissions` with deny rules passed by `--settings`
  (proved on 2026-11-15 to hold): no push, merge, revert or kill as shell commands
  (only the helpers), no Edit or Write inside `~/projects` (fixes are made in
  `<state>/worktrees/`), no crontab, systemctl, sudo, curl, wget, ssh, deploy CLIs,
  `tg-send`, `.env` reads, or `supervise_meets.py`. A shell command can still change
  files; the deny rules stop mistakes and obvious misuse, not a determined agent.
- `MEETTRACK_DB_READ_ONLY=1` for the run: splash_poller's `db.py` refuses writes.
  It stops a mistake, not a determined agent; the database rule is still a policy rule.
- Caps: 30 runs a day, 6 an hour (the dispatcher), 3 merges a day (the merge helper,
  from `actions.jsonl`). One run at a time, 60 minutes each; at the end every process
  that carries the run's `ALERT_WATCH_RUN_ID` is killed.
- The watcher's own notes and reruns are tagged (`ALERT_SOURCE=alert-watch...`) and
  dropped, so it never reacts to itself.
- The watchdog's `alertwatch` check warns when the inbox stops moving or a run fails.
