# session-gc

Lifecycle hygiene for Claude Code session worktrees & branches across `~/projects`.

The Claude Code harness owns worktree **directories** — it creates them per session and
reliably reaps them (sometimes mid-session). It leaves two layers unmanaged, which this
tool owns:

- **WIP layer** — uncommitted work in a live worktree is lost when the harness reaps the
  directory. `snapshot` captures it out-of-band.
- **Branch layer** — `claude/*` branches outlive their reaped worktrees. `sweep` deletes
  the safe (merged) ones and reports the stranded (unmerged) ones.

The primary defense against branch accumulation is deleting the session branch **at merge
time** (see the merge protocol in `~/.claude/CLAUDE.md`); `session-gc` is the safety net
for merges done outside that protocol and for abandoned sessions.

## Commands

    session-gc snapshot            # cron ~10min: snapshot dirty claude/* worktrees -> refs/wip/*
    session-gc sweep               # dry-run: classify orphan claude/* branches, write report
    session-gc sweep --apply       # delete Tier A (merged); journaled + restorable
    session-gc sweep --apply --delete-tier-b   # also delete content-merged branches >14d
    session-gc sweep --repo NAME   # scope to one repo
    session-gc report              # print the last sweep report
    session-gc finished-copies     # print T3 copies for review, never remove anything
    session-gc restore             # list the deletion journal
    session-gc restore BRANCH      # recreate a deleted branch from the journal

`snapshot` writes a new `refs/wip/<branch>/<ts>` ref only when the worktree's content
differs from the newest ref for that branch. An unchanged worktree gets a fresh ref only
when its newest one is within 2 days of the 30-day expiry, so it always keeps at least one.
Existing duplicate refs are not deleted; the 30-day expiry clears them.

State lives in `~/projects/.session-gc/` (`report.md`, `journal.log`, `lock`, optional
`exclude` = one repo dir-name per line).

## Monday review of T3 copies

Run this separately from `sweep`. On a VM with a packaged copy of `session-gc`,
use the merged checkout so the command matches the reviewed code.

    cd ~/projects/ai-harness && ionice -c3 nice -n 16 /usr/bin/python3 -B -m sessiongc.cli finished-copies

The new command prints a private text report to standard output. It does not
send messages or write the sweep report, a lock, a journal, Git refs or T3 state.
It accepts no removal options. Keep the output private because it includes
local paths, branches and thread IDs. Scheduling is a separate operator step.

- `REVIEW` lists the folder, all T3 owners and finishing times, the retained
  branch and commit, local merge evidence and private bytes. These are allocated
  blocks inside the copy. Files with multiple hard links and the shared Git
  database are excluded. This number is a review estimate. The report checks
  shared and local Git locks and compares tracked bytes with the retained
  commit, even if Git trusts an old file timestamp.
- `SKIP` gives the first reason a folder fails a check. A missing owner, an
  unfinished or recent chat, an open review, pending work, a schedule reference,
  active use or a mixed folder all rule it out. So do Git locks, hidden index
  flags, edits, untracked or ignored files, submodules, empty folders Git
  cannot restore and uncertain links.
  The command counts entries inside each project folder under the T3 worktree
  root. Empty project folders have no copies to count. A checkout directly
  under the root counts as one skip. Existing recorded paths outside that root
  also appear as skips, without inspecting their contents.
- `INCOMPLETE` or a nonzero exit means a check could not run reliably. Inspect
  the gap before using the report. An unavailable T3 database or stale thread
  data must never look like an empty queue. If some processes of the user
  deny inspection, the report shows the count. Otherwise eligible copies
  then appear as incomplete skips with their evidence and the command exits
  nonzero. A copy already excluded by another check remains a normal skip.
  The scan has a two-minute deadline. A timeout discards the partial report.

The scanner reads the local T3 version 2 thread records, including committed
changes in the live SQLite journal. A closed journal stays closed and the
scanner checks that the database did not change. It requires a state update
within a day. An owner recorded on a parent folder blocks its child copies.
The 48-hour wait covers each owner and the files. The branch tip must be an
ancestor of the matching local and recorded origin default tips. This offline
check does not fetch or contact a remote. The report checks reviews known to
T3, visible processes of the current user, the user's crontab, direct system
cron entries, installed service definitions, enabled units and their overrides.
It asks `systemd-analyze unit-paths` for both system and user search paths,
including runtime and user data locations. Missing user and system crontab
files are fine.
Unknown linked definitions block review. It can miss protected processes,
other accounts, commands and schedules using path aliases, indirect references
and concurrent changes. It matches literal paths in commands and schedules.
The final Git check narrows the time for a change but cannot prevent one.

This list grants no authority to remove a copy. Before any separately approved
action, check the live remote and open reviews, all owners, pending tasks,
services, schedules, processes and open files again. Recheck the entire worktree
and its locks. Preserve the branch and record the full commit and path for
recovery. To reconstruct a clean copy later, verify the branch still has the
recorded commit and use `git worktree add <path> <branch>` in the main repository.

## Classification

| Tier | Meaning | Detection | Action |
|------|---------|-----------|--------|
| A | ancestry-merged into default | `rev-list --count base..branch == 0` | auto-delete (`--apply`) |
| B | content-merged (rebase/squash) | `git cherry` all `-`, or `merge-tree` result tree == base tree | candidate; `--delete-tier-b` past 14d |
| C | genuinely unmerged | neither | **report-only, never deleted** (stranded WIP) |

## Safety invariants (I1–I9, enforced in `cli.py`)

1. Never writes inside a worktree directory or its real index/HEAD (snapshot uses a
   private temp `GIT_INDEX_FILE` seeded from HEAD; `commit-tree` only, no checkout).
2. Only `refs/heads/claude/*` and `refs/wip/*` are ever mutated; remote refs read-only.
3. Deletes only: `claude/*` + orphan (not checked out in any worktree) + Tier A (or gated
   Tier B) + default branch resolved + age > 1h grace.
4. Merged-ness is proven against the **default branch** by the tool (not `git branch -d`,
   whose upstream-based check is wrong here); `-D` is used but still refuses a checked-out
   branch (the live-session guard).
5. Creation-race grace via reflog oldest-entry age; fails **closed** (protects) when age
   is genuinely unknowable (reflogs disabled), eligible only when provably old (expired).
6. Every deletion is journaled **before** it happens.
7. Fail closed per repo — any ambiguity (default branch, git error, parse) → skip + report.
8. Tier C has **no** code path that deletes it.
9. One run at a time (flock); all git addressed via the main checkout (`-C repo`), safe to
   invoke from inside a session worktree.

## Cron

    */10 * * * *  session-gc snapshot   >> ~/projects/.session-gc/snapshot.log 2>&1
    0 8 * * 1     session-gc sweep       >> ~/projects/.session-gc/sweep.log 2>&1   # weekly, report-only

The weekly sweep is report-only; deletion is always an explicit `--apply` (or `/sweep`).
