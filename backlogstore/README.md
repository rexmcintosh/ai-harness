# backlogstore and the `backlog` command

The one door to the shared backlog. Since the 2026-12 move the list is the Notion database
**Work** (backlog tasks and Rex's project tracker in one list, `Kind` = Task or Project). The
old YAML files in `~/projects/backlog/` are frozen history; `BACKLOG_STORE=yaml` switches every
caller back to them (rollback).

## Who uses it

- `/close` (`~/.claude/commands/close.md`): `backlog add` with a JSON item on stdin.
- Attain Prep feedback sync (`sat-prep/scripts/feedback-sync.ts`, cron): `backlog add --if-absent`
  and `backlog export --json --repo sat-prep --fields ...` for its status reconcile.
- `backlog-run` imports the store directly (`backlogrun.cli.load_active`, `mutate_backlog`).
- The Chief of Staff morning snapshot: `backlog list --json`.

Cron jobs call `/home/dev/.local/bin/backlog` by full path (the crontab PATH lacks `~/.local/bin`).

## Commands

    backlog where                         which store is live
    backlog add [--if-absent]             JSON item or list on stdin; defaults status open, created today
    backlog list [--json] [--repo R]      active Task items (no prompts)
    backlog show <id> [--json]            one item with its prompt
    backlog set <id> [--if-status S]      JSON fields on stdin merged in (null removes a field)
    backlog export --json [--repo R] [--fields a,b]           {"store", "active", "archive"}
    backlog export --yaml-dir DIR [--merge-archive PATH]      rollback copy in the old file shape
    backlog migrate --from PATH [--dry-run]                   one-time move, verifies every item
    backlog setup --parent <page id>      create or check the database (safe to rerun)

## Access and safety

- The key is `NOTION_TOKEN_BACKLOG` in `~/.env`, an internal integration ("Backlog") that sees
  only the Work page. The command reads it itself and never prints it. The database id lives in
  `~/.config/backlog/config.json` (mode 0600).
- `BACKLOG_RUN=1` (a backlog-run worker session) makes every write exit 77, and the runner's
  worker settings deny `Bash(backlog *)`.
- Notion API version is pinned to 2022-06-28. Requests are paced under three per second and a
  429 waits for `Retry-After`. Creates are never retried blindly; `--if-absent` makes a retry safe.

## How an item maps to a page

Columns hold short fields (see `mapping.COLUMNS`):

- Used every day: Task, Item ID, Status, Repository, Area, Kind, Created, Source, Result,
  Worked, Merged, Dropped on. `/close`, the feedback sync and the daily snapshot read these.
- Night runner only (`backlog-run`, paused since 2026-10-10): Not before, Gate OK, Branch,
  Session, Started, Readiness, Review rounds, Reviewed SHA, Merge commit, Cost USD. They stay in
  the code and the database, hidden from the views.
- Removed 2026-12-13 because no reader used them and every item had them blank: Mode,
  Done when, Checks, Finished, Run ID, Resume, and the Part of relation. `backlog setup` does
  not add them back. An item that still has one of those keys (an old YAML copy) keeps it under
  Other fields, so the YAML rollback and `migrate` lose nothing. Finishing an item no longer
  stamps a date of its own; Merged and Dropped on carry the dates that readers use.

The page body holds, under fixed headings and
in code blocks so whitespace survives: Prompt, Review (`council`), Follow-ups, Progress, Note (when
longer than 1,900 characters), and Other fields (YAML of any key without a column). Text the owner
adds to a page outside those headings is kept. Status words map as: open = Ready,
in-progress = Working, held = Needs your input, in_review = In review, done = Done,
dropped = Dropped, draft = Draft.

Tests: `python3 -m pytest tests/test_backlogstore.py` (fake Notion; it also round-trips the live
`backlog.yaml` when that file still exists).
