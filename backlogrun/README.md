# backlog-run

The 3am backlog runner and the morning-review tool for `~/projects/backlog`. (The name is from its
first schedule. Since 2026-09-21 cron fires it at 22:00 UTC, two hours before the DIEM reset. The
budget-driven loop below is built to start at 18:00 UTC instead; see [Cron](#cron).)
Spec: `../docs/superpowers/specs/2026-09-03-backlog-runner-design.md`.
Contract it obeys: `~/projects/backlog/README.md` § "Safety contract for the 3am runner".

**Where the items live (since the 2026-12 move to Notion):** the shared list is the Notion
database "Work" when `BACKLOG_STORE=notion` (read from the environment, then `~/.env`), and the
old `backlog.yaml` / `archive.yaml` when it is `yaml` (rollback). All reads and writes go through
`backlogstore` (see `../backlogstore/README.md`); the commands, ids and status words below are
unchanged. In Notion, "archived" means Status Done or Dropped; nothing is committed to git.

Each `open` item is worked by a cold, headless Claude Code session inside its own git
worktree on a fresh `claude/bl-<slug>` branch of the item's repo, reviewed (council panel for
code, light review for docs-only; see [Review policy](#review-policy)), and left
as `in_review` (or `held`) for you. Nothing is ever pushed or merged by the clock.

## Commands

    backlog-run work --dry-run           # what tonight would do; changes nothing
    backlog-run work                     # the nightly run (cron); open -> in_review | held
    backlog-run work --only <id>         # one specific item (also --repo NAME, --max-items N, --stop-utc off)
    backlog-run rework <id> --dry-run     # show the rework target; changes nothing
    backlog-run rework <id> --no-notify   # continue its existing held/in_review branch
    backlog-run report                   # morning report, numbered
    backlog-run show 1  |  diff 1        # details / full diff (number from the report, or an id)
    backlog-run approve 1 3              # merge --no-ff into main, push, delete branch, archive done
    backlog-run approve <id> --held      # same for a held item's branch (read its note first)
    backlog-run drop 2                   # delete branch (journaled), archive dropped
    backlog-run hold <id> "why"          # park an item;  backlog-run reopen <id> returns it
    backlog-run list

`work` flags: `--max-items` session cap (10) · `--diem-floor` (1.5) · `--stop-utc` HH:MM or
`off` (23:30) · `--item-estimate` seconds (1200) · `--item-timeout` seconds (3600) ·
`--deadline` seconds (25200) · `--budget-usd` per session (20; 0 = none) · `--model`
(claude-opus-5-5) · `--effort` (high) · `--no-council` · `--no-notify` · `--keep-worktree`.
`rework` accepts the same session flags except the loop flags (`--max-items`,
`--diem-floor`, `--stop-utc`, `--item-estimate`, `--deadline`); it always targets one
existing branch. Both `work` and `rework` sessions run `--model claude-opus-5-5 --effort high`
unless `--model`/`--effort` say otherwise.

The loop flags are checked before any work starts, and a bad value exits with status 2:
`--max-items` and `--item-estimate` must be whole numbers above 0, and `--diem-floor` must be
a finite number of at least 0 (`nan`, `inf` and negatives are refused). Without this, a
negative estimate or a NaN floor would silently switch off the stop-time or balance check.
`cmd_work` runs the same check (`validate_budget_config`) on its `Config`, so a caller that
skips argparse gets the same refusal.

## The budget-driven loop

The goal of the night is to spend the day's Venice DIEM allowance (31 DIEM, reset at
00:00 UTC; unused DIEM expires). The runner spends DIEM only through its council reviews,
about 0.5 to 1 DIEM each, so it keeps taking planned items, oldest first, while **all three**
hold:

1. **Balance.** The DIEM balance is at least `--diem-floor` (1.5, one review with margin). It is
   read before each item the same way the review guard reads it: the review key
   (`VENICE_SECOND_OPINION_KEY`) through the drain's `BalanceClient`.
2. **Time.** The item can finish before `--stop-utc` (23:30 UTC), using `--item-estimate`
   (20 min) as its length. `--item-timeout` (3600 s) stays the kill limit for one session. The
   stop time is fixed on the day the run started, so a review that waits past the reset ends
   the night rather than starting a new one.
3. **Cap.** Fewer than `--max-items` (10) Claude sessions have run tonight. This protects the
   Claude Max plan limits, not DIEM.

The first rule to fail stops the loop: the log shows `- STOP  <reason>`, and every remaining
item stays `open` for the next night, with that reason in the summary. A balance that cannot
be read (no key, an outage) does not stop the night: the log says so and the time and cap
rules still bound it. `BACKLOG_RUN_BALANCE=off` skips the read on purpose (the test suite
does). `--deadline` (7 h) stays as a backstop for the whole run.

`--dry-run` reads the balance once and prints a `budget:` line and where the loop would stop,
for example `loop would stop after 2 item(s): stop time: ...`. It treats the balance as
fixed, so it cannot foresee the DIEM the reviews will spend.

Unchanged: not-before dates, holds, the Jev gate, `--only`, `--repo`, the usage-limit stop,
and the review guard below (`review_budget.py`: a review started on a spent allowance near
the reset waits for it). The DIEM drain keeps its 2 DIEM reserve while the runner holds
`~/projects/.backlog-run/lock` (`[reserve]` in `~/.config/diem/config.toml`), so the drain and
the runner do not compete for the last review.

## Rework

`rework <id>` continues one `held` or `in_review` item on the branch it already has. It is
the only command that touches a branch with work on it; the nightly `work` still holds
such items.

It refuses, with one sentence on stderr and exit 1, when:

- the id is not an active item (`not an active item`);
- the item is `open` (`item is open, not held/in_review`): use `work --only <id>`;
- the item has no `branch` field matching `claude/bl-<slug>` (`item has no matching
  backlog-run branch`);
- the branch is gone (`branch claude/bl-<slug> does not exist`);
- the repo or its local default branch cannot be resolved.

- the item has had 3 review rounds (`3 review rounds are done, so the owner decides; approve,
  drop, or pass --force to run another round`). `--force` is your call to run one more.

A refusal changes nothing. `--dry-run` runs the same checks, then prints the status, repo,
branch, head, commits ahead, worktree path, the number of review notes and the next review
round. It takes no
lock, starts no session, and leaves `reviewed_sha` alone. A real rework clears
`reviewed_sha` first, so the branch needs a fresh review before `approve`.

The session prompt ends with a numbered `REVIEW TO ADDRESS` section, oldest first. It
lists every `Rex's review (<date>): ...` paragraph in the item's prompt, plus the note when
the note starts with `Rex's review`. No review notes, no section.

## What the session gets

- cwd = the worktree; prompt = runner contract + the item's `prompt`; the repo's own
  CLAUDE.md applies.
- A whitelist environment (no `~/.env`, no Claude-session vars); `git push` to any
  https/ssh/git remote rewritten to a dead path via `GIT_CONFIG_*` `pushInsteadOf` (local-path
  remotes, i.e. temp repos in test suites, still work); deny rules for push/deploy/send/spend
  commands (held in `~/projects/.backlog-run/claude-settings.json`); no MCP servers.
- It must end with a `RUNNER-OUTCOME: done|held|failed` block; `held` is its escape hatch
  for anything that needs a human or an outward action.

## Guarantees under failure

- A new item is only transitioned if it is **still `open`** when the run finishes. A rework
  item must still have its exact starting status. If you
  held/reopened it meanwhile, your state wins and the run's result becomes a
  `runner: CONFLICT …` note (the branch is kept).
- An empty leftover `claude/bl-*` branch (no commits, no worktree) is reclaimed on the next
  run, journaled; a leftover branch **with** work holds the item instead.
- Every branch that carries work is reviewed — held ones too (see [Review policy](#review-policy)).
  A review failure is
  recorded as the verdict (`REVIEW FAILED: …`); the item still goes to `in_review` — the
  morning report shows it, you review by hand.
- `approve` takes `in_review` items; a held item's branch needs `--held`. Both require the
  branch head to equal `reviewed_sha`; advisory readiness does not add another gate.
- `repo:` must resolve inside `~/projects` (no `..`, no absolute escapes) or the item is held.
- `approve` records the merge in the backlog **before** deleting the branch and is safe to
  re-run (an already-merged branch is not merged twice). `drop` records before deleting.
- An archive move writes `archive.yaml` first; an id found in both files is reconciled in
  favour of the archive on the next write.
- Lock contention exits 75 (`EX_TEMPFAIL`), so a skipped nightly run shows up in `cron.log`.

## Item fields the runner writes

`status`, `branch`, `worked`, `council`, `note`, `session` (claude session id), `cost_usd`,
`reviewed_sha` (the exact branch commit submitted to review), `review_rounds` (how many
reviews ran on this item), `follow_ups` (the last review's minor points; absent when none).
`approve` adds `merged`, `merge_commit`; `drop` adds `dropped`. Both move the item to
`archive.yaml`.

## State

`~/projects/.backlog-run/`: `report.md` + `report.json` (number → id), `reviews/<id>.md`
(full review output; the first line is always `# council review — <id> — <time>`,
whichever reviewer ran, and the line after it names the reviewer, the reason and the
round), `runs/<ts>-<id>.json` (raw session result), `journal.log`
(branch deletions: ts, repo, branch, sha, action — restore with `git branch <name> <sha>`),
`lock`, `cron.log`.

Environment overrides: `BACKLOG_PATH`, `BACKLOG_RUN_STATE`, `BACKLOG_RUN_PROJECTS`,
`BACKLOG_RUN_CLAUDE` (binary), `BACKLOG_RUN_GIT=0` (no backlog commits),
`BACKLOG_RUN_TG=0` (no Telegram), `BACKLOG_RUN_TG_CHAT`, `BACKLOG_RUN_TG_SEND`,
`BACKLOG_RUN_ENV_FILE` (where the Venice key is read from for the council step).

Council reads only `VENICE_SECOND_OPINION_KEY`. It never falls back to the old
Council or generic Venice keys. The worker receives none of these credentials.

## Cron

The current line (since 2026-09-21) fires at 22:00 UTC. For the budget-driven loop, replace it
with this one, which starts at 18:00 UTC and leaves five and a half hours to spend the DIEM
before the 23:30 stop:

    0 18,19 * * *  [ "$(date -u +\%H)" = "18" ] && /home/dev/.local/bin/backlog-run work >> /home/dev/projects/.backlog-run/cron.log 2>&1

Why two hours and a test: the system clock is Europe/Lisbon and Debian cron ignores `CRON_TZ`,
so a fixed local hour is 18:00 UTC in one half of the year and 17:00 or 19:00 UTC in the other.
Firing at local 18 and 19 and letting only the one whose UTC hour is 18 run keeps the start at
18:00 UTC across daylight-saving changes. In winter (UTC+0) the 18:00 local firing runs; in summer
(UTC+1) the 19:00 local one does. The `%` is escaped because cron treats a bare `%` as a
newline. Edit the crontab by hand after merging and `pipx install --force`; the runner never
edits it.

## Install / update

    pipx install --force ~/projects/ai-harness

## Tests

    python3 -m pytest tests/test_backlogrun.py tests/test_backlogrun_budget_loop.py tests/test_backlogrun_review_policy.py -q

They run the whole `work`/`approve`/`drop` flow against temp git repos with a fake `claude`
binary (no network, no real sessions) and assert the scrubbed environment, the pushurl
guard, the state transitions, the YAML round trip and the lock.

## Review policy

Venice DIEM is the scarce resource, so the review is sized to the risk and the rework loop is
bounded (`backlogrun/review_policy.py`). Every item is still reviewed, and every round is a
full review, never a recheck of the last findings only: a replay of September 2026 showed a
recheck-only loop would have merged two real bugs that only later full reviews found.

**Review sized to risk.** The runner lists the branch's changed paths (`git diff --name-only
--no-renames base...branch`) and classifies them:

- **docs-only**: every path is prose or data: `.md`, `.markdown`, `.txt`, `.rst`, `.adoc`,
  `.csv`, `.tsv`, and `.yaml`/`.yml` inside a `docs/` or `doc/` folder.
- **code**: anything else. That includes every script and config that can execute (`.py`,
  `.js`, `.mjs`, `.ts`, `.sh`, `.json`, `package.json`, `.toml`, `.html`, files with no
  suffix such as `Makefile` or `bin/tg-send`), YAML outside a docs folder, anything under a
  dot folder (`.github/`, `.claude/`), agent instruction files (`CLAUDE.md`, `AGENTS.md`,
  `GEMINI.md`, `SKILL.md`), and any path with `cron` in it (crontab text). Unsure is code.
  One script among many reports makes the whole branch code.

| Diff | When (UTC) | Reviewer (recorded as) |
|---|---|---|
| code | any time | the full council `code-review` panel ("council code-review") |
| docs-only | 22:00-07:00 | a fresh Claude session: `claude -p --model claude-opus-5-5 --effort high --tools ""`, no MCP servers, a scrubbed environment, in an empty temp folder ("Claude review (docs)") |
| docs-only | 07:00-22:00 | the council `spec-review` panel cut to one seat, its cheapest model by the `venice_usage` price table, which also chairs ("council spec-review (one seat, docs)") |

The night window is when the owner's Claude plan is otherwise idle. The Claude reviewer has
no tools, so it cannot write anything; it returns the same JSON shape as the council chair.
Which reviewer ran, and why, is saved as `reviewer` and `reviewer_reason` in the review's
`inputs.json` and shown by `report` and `show`.

**Severity gate.** The reviewer returns its required changes plus one class per change
(`required_change_classes`: severity and whether it is a verified correctness or security
defect). A finding is **blocking/serious** when the chair lists it under `blocking_findings`,
its severity is high or critical, or it is a verified correctness or security defect.
Everything else is **minor**. Only serious findings make readiness "Changes requested";
minor-only reviews are "Ready with follow-ups" and the minor points are saved on the item as
`follow_ups`. When the classes are missing or do not line up one-to-one with the changes,
every change counts as serious (fail closed). Raw panelist findings the chair did not confirm
do not count.

**Round limit.** Each review that runs is one round, saved on the item as `review_rounds` and in
the review record as `review_round` (a `--no-council` pass is not a round). From round 3 on, a
review that still finds a serious point reads "Owner decides (3 rounds)", and `rework` refuses
unless you pass `--force`. A round-3 review with no serious point is ready as usual. The report
and `show` print the round, e.g. `review: round 2 of 3, by council code-review`. Items worked
before this policy start counting at their next review.

## Review readiness

`in_review` means the work awaits your decision. It does not mean checks passed.
The report now shows one of six evidence states for each worked branch:

| State | Meaning | Suggested next step |
|---|---|---|
| Ready for your review | Explicit completed outcome, explicit clean council verdict, and the declared checks passed for the current branch commit. | Read the full evidence, then decide. |
| Ready with follow-ups | As ready, and the review listed only minor points. They are shown as follow-ups and do not send the item back. | Read the evidence, decide; fold the follow-ups in or file them. |
| Changes requested | The review names a blocking or serious finding. | Address the listed conditions (`rework`). |
| Owner decides (3 rounds) | Round 3 or later still found a blocking or serious point. `rework` refuses without `--force`. | Approve, drop, or `rework --force`. |
| Review or checks failed | The runner, reviewer, synthesis, or a required check failed. | Inspect the failure evidence. |
| Review readiness unknown | Evidence is missing, malformed, incomplete, contradictory, or covers another commit. | Inspect or refresh the evidence. |

The outcome marker must occupy its own line; merely mentioning it in prose cannot
establish completion. Markdown decoration around the marker is supported.
The report preserves full conditions and links to the full review. Its JSON adds
`review_readiness`, keyed by item ID; the existing `numbers` mapping stays intact.
`show` displays the same readiness and full evidence. Short notifications state
readiness and point to `show`, instead of clipping a possibly conditional verdict.
Only ready rows (with or without follow-ups) suggest the numbered `approve` command. This is display guidance, not
a readiness gate. `approve` still uses the existing human authority, including `--held`,
but now refuses when the branch head differs from its exact recorded review SHA. There is
no automatic merge.

`report` and `show` may print one more line under the readiness lines, for example
`Jev reads the chair's verdict as: approve_with_conditions (0.91) [shadow, display only]`.
It is a second reading of the chair's written recommendation by a small model (Jev, see
`docs/council-jev-shadow-2026-09-19.md`), saved as `jev_shadow` in the review's
`inputs.json`. It is display only: it never changes the readiness state, the reasons,
`report.json`, which rows suggest `approve`, or `approve` itself. The council step runs in
the parent runner process, so the key (`TYPESAFE_API_KEY`, else `~/.env` read as text) never
enters the worker session's environment. Only items in repositories on the shared allow
list (`IN_SCOPE_REPOS` in `jev/scope.py`) get a Jev call. The repository is identified by
git (the main checkout's name, not a folder name), and that identity must also equal the
item's `repo` field; any mismatch means no call. `COUNCIL_JEV=0` turns the step and the line
off.

The pre-session hold gate (`docs/contracts/backlog-run.md`) follows the same allow list, by
the item's `repo` field: an item from any other repository, or with none, is never sent to
Jev. It skips that gate and runs as it did before the gate existed.

For new items, an optional `required_validations` list declares check names before
the session starts, for example `required_validations: [pytest, lint]`. Names are
labels, not commands that the parent runner executes. The session follows the
repo's instructions to run them and returns a one-line `RUNNER-VALIDATIONS` JSON
array with `name`, `branch_sha`, `status` (`passed`, `failed`, or `unknown`), and
`evidence` (command, exit code, and output, as a string or JSON object). The runner saves that evidence and
includes it in the council's input. Results are explicitly **session-reported**;
the parent does not independently rerun the commands. All reported checks must
refer to the reviewed commit. Missing or malformed results cannot imply success.
A session that reports a short SHA (a hex prefix of at least 7 characters) is taken to mean
the reviewed head only when it really is a prefix of that head's full SHA; the runner then
stores the full SHA. Any other value stays invalid, as before.

An absent required list means validation coverage is unknown, even if the review
is clean. An explicit empty list is appropriate only for work with no required
commands. Neither the session nor this upgrade fills in or relaxes that list.
Existing backlog records are not rewritten. A historical prose verdict, including
one that says "approve", stays unknown with its old full review still accessible.

Each new attempt creates `runs/<timestamp>-<id>.json` before starting the session,
then fills in the raw result. Evidence lives under `reviews/` with the same stem:
`.md` (complete review and conditions), `.validation-N.txt` (reported check output),
`.inputs.json` (version 1 inputs), and `.readiness.json` (derived snapshot). The
legacy `reviews/<id>.md` path remains the latest full review. Prior attempt files
remain intact. Reports recompute from the inputs and the current branch commit;
they never trust a cached ready snapshot. An unfinished or malformed newest
attempt cannot reuse a clean older review.

The evidence validator checks types, readable files inside the state directory,
UTC timestamps, commit identity, and contradictory outcomes. A later complete
review supersedes older evidence for the same commit. Conflicting duplicate IDs
or conflicting newest records remain unknown. A truncated review input or an
incomplete panel also remains unknown; reviewer or synthesis errors are failures.

Run the focused checks with:

    python3 -m pytest tests/test_backlogrun.py tests/test_backlog_readiness.py tests/test_synthesize.py -q

For older review records without `reviewed_sha`, the owner can inspect the exact current review and use `approve <id> --reviewed-sha <full-40-character-SHA>`. That explicit identity applies to one item. Romance Ops passes its displayed review SHA into this same entrypoint. The merge names the immutable commit, so movement of the branch after validation cannot add unreviewed commits. A revised brief during rework preserves the owner's item and stores `runner_conflict` instead of marking the newer request complete.
