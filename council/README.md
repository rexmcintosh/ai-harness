# council

A multi-model council that runs on the owner's ChatGPT, Claude and Google plans, through the `codex`,
`claude` and `agy` command-line tools. Fan a question/artifact out to a panel of personas, then a "chair" model
synthesizes a recommendation with typed disagreements. Members answer in
parallel, blind to each other, so their agreement is meaningful.

## Install

    pipx install .            # from this repo (recommended)
    # or: pip install -e .

There is no API key. It needs `claude` (logged in with `claude auth login`) and `codex` (logged in with
`codex login`) on this machine, each on its plan. One of the two is enough for a reduced panel. `agy`
(logged in with `agy login`) adds the Google seat; it cannot hold a run alone.

## Use

    council ask "Postgres or SQLite for a single-user app?"     # router auto-picks → decision
    council ask --panel red-team "Critique this plan" --file plan.md
    council review path/to/file.py
    council review --diff                                       # reviews `git diff`
    council compare --task "make f handle empties" a.py b.py    # rank candidates, pick a winner
    council sweep path/to/repo                                  # repo-wide security sweep
    council panels                                              # list councils + seats

Flags: `--panel NAME` (skip the router), `--rigor daily|deep` (noise gate),
`--format md|term`, `--file PATH` (repeatable; `-` = stdin), `--panels FILE`.

## compare — waste tokens, save time

`council compare` is the *selection* half of "throw N models at it": you generate N
candidate solutions however you like, then the panel ranks them and the chair picks a
winner + says what to graft from the runners-up. Generate the candidates with `claude`, `codex` or
parallel git worktrees, then `council compare` the results.

## sweep — autonomous security research

`council sweep <path>` walks a whole tree, fans the `red-team` panel across it chunk
by chunk, **dedups** findings, **gates** by confidence (critical always kept), sorts
worst-first, and has the chair write a phone-glanceable summary. It is deliberately
**bounded** — `--max-chunks` caps coverage and the report states how many files were
dropped, so it never silently claims to have scanned everything. It reports; it opens
nothing. Each chunk is a whole panel run on the plans, so the default is 10 chunks. When both plans run
out during a sweep, the report says INCOMPLETE and the command exits 3. Nothing schedules a sweep.

## Panels

`code-review` · `decision` · `brainstorm` · `red-team` · `spec-review`. Three model families can answer:
OpenAI, Claude and Google. Every panel has one Google seat (Gemini 4 Neon), used only for repositories
on its list; see "The Google seat" below. The Adversary is always on Codex, because most changes here are
written by Claude. In `code-review` the Security Officer is the Google seat, and the other two seats and
the chair run on Codex. Edit `council/panels.toml` (or drop a `~/.config/council/panels.toml`
override) to change personas/models or add seats. A personal file from before 0.7 needs the chair names
`claude-chair` and `codex-chair`: an old chair name is answered by the ordinary seat model.

**The chair, per panel.** `[settings] chair_model` is the chair for every panel. A panel
can name its own with `chair_model = "..."` under `[panels.<name>]`, and that model then
synthesizes every run of that panel: `ask`, `review`, `compare`, `sweep`, the backlog
runner's review, and that panel's slice of `run_pr_review`. A panel that names none uses
the global chair. Today only `code-review` names one (`codex-chair`). The evidence,
the scope and the rollback are in `docs/council-chair-decision-2026-09-20.md`.

## Rigor (the noise gate)

- `daily` (default): show findings with confidence ≥ 8; demote 5–7 to a
  collapsed section; drop < 5 — **unless** severity is `critical` (always shown).
- `deep` (default for `red-team`): show everything ≥ 2, flagged tentative.

The gate is presentation-only — the chair always sees the full set.

## Merge gate (PR review)

`run_pr_review` (a library entry point for a pull-request front-end; none runs today) splits a PR diff into a
**code** slice (gated) and a **doc** slice (advisory). What blocks a merge is decided
by `council.gate`, not by any single panelist:

- **Chair-arbitrated + grounded.** Only findings the chair lists in `blocking_findings`
  block. The chair sees the full contents of the changed files (passed as `file_context`
  by the caller) and is told to **drop** any finding the code refutes — so "X used before
  declaration" when X is declared, or "no engines pin" when `package.json` has one, no
  longer fails the build. A raw panelist finding can no longer gate on its own.
- **Blast-radius tiered.** `risk_tier` puts production source on the `full` bar
  (`critical`, or `high` ≥ 8) and developer tooling (`tools/`, `scripts/`, configs) on a
  `reduced` bar (`critical` or `high`, each only at confidence ≥ 8). The bar decides what is
  *eligible*; the chair still has to confirm it against the code. High-risk segments
  (auth/payment/…) force `full`. Decision record: `docs/council-gate-policy-2026-09-18.md`.
- **Fail-closed.** A genuine chair/panel outage is `unavailable`, never a pass.

See `docs/council-audit-2026-06-25.md` for the failure modes this replaced.

## The plans: who answers, and what happens at a limit

`[settings.plans]` in `panels.toml` maps each seat, chair and router name to a tool, a model, an effort
and a timeout, plus a `fallback` on another plan. `tests/test_council_plans_run.py` walks every panel
and fails on a missing route, a Claude Adversary or a panel without its Google seat.

**One plan is out.** That means: its limit is reached, or its tool is missing, or its login is not the
plan. The call that found out runs again on the fallback, and later calls in the same run go straight
there. Answers already given stay. The report then starts with `COUNCIL RUN, REDUCED PANEL`, names the
plan that is out and why, and lists the model that really answered for each seat. A complete reduced run
still counts as a council review. With Codex out that means Claude alone reviews, the Adversary
included, so read it with that in mind.

**Nothing else changes the model on Codex or Claude.** A timeout, a refused reply, a broken reply or a
child that is not isolated is a failed seat.

**The Google seat.** It falls back to Codex, then Claude, and has one more rule: a slow, blocked or broken
call moves to the fallback too. The report is then marked `REDUCED PANEL` with the reason. A reply from a
child that was not locked down is still a failed seat. Google gets work only from repositories on the
list `google_repos` in `panels.toml`, or in `~/.config/council/google-repos.txt` (one name per line), and only
when the working directory and every file on the command line are in one and git tracks those files. Otherwise the seat runs on Codex and
the report says so; that is not a reduced panel. Text on stdin must also be a git diff of commits
in the working directory's repository (`git diff <base>...HEAD`). Tests, terms and reasons: `docs/council-neon-seat-2026-12-25.md`.

**Codex and Claude are both out.** The chair cannot answer, and the run is incomplete.

**Exit codes.** 0 is a usable result. 3 is `INCOMPLETE`: every seat failed, at least half failed (the bar
`run_pr_review` fails closed on), the chair failed, or neither tool was found. 2 is a usage error.

**What you see.** A banner at the very top in `md` and `term`: the plan state, how many model families
answered, whether the run counts, and which seat ran on which tool and model.

**Limits of these tools.** `temperature` and `max_completion_tokens` have no equivalent on them. The cap
is accepted and not used.

**Isolation.** A child has no tools, MCP servers, hooks, plugins, project or memory files, or saved
session, and an environment built from an allow list. The Claude and Codex logins are checked
before the first model call of each run: a login that is not the plan is not used. `agy` has no such check: it
gets no API key from us, and paid credits are off. Codex's prompt is previewed
once per model per run, and Claude's reply carries its own setup. Either way a child that is not
isolated is refused. These checks fail closed, so a tool update can stop a run outright, with the
reason in the message. After updating `claude`, `codex` or `agy`, run the live proof:

    COUNCIL_LIVE=1 python3 -m pytest tests/test_council_plans_live.py -q

Flags, models and measurements: `docs/council-backup-mode-2026-11-04.md`, written when this route was
the backup.

**Log.** `~/.local/state/council/runs.jsonl` (`COUNCIL_LOG` moves it): time, command, panel, seat-to-tool
map, ok and failed counts, plans that were out. No prompts, diffs or keys.

**History.** Until 2026-12-25 council ran on a paid API with these plans as its backup. The variable
`COUNCIL_BACKUP` from that time has no effect.

## Jev shadow signals (display only)

After the chair has answered, `council review` asks Jev (TypeSafe's small typed judge, model
`jev-1.13.0`) three label-and-score questions and prints the answers as one last section:
how it reads the chair's verdict, which findings two seats both raised ("raised by 2 of 3
seats"), and which panel finding each chair block confirms. `council sweep` adds one note
with the findings Jev would also group. This is **shadow mode**: the answers are shown and
logged (`~/.local/state/council/jev-shadow.jsonl`, ids and numbers only) and nothing reads
them. The panel, the chair, the gate, `run_pr_review` and every exit code are unchanged.
Every call goes through the shared client (`jev/`, `docs/contracts/jev.md`). `COUNCIL_JEV=0`
turns it off, and so does the shared `JEV_DISABLED=1`. Scope is an allow list of repositories
(`IN_SCOPE_REPOS` in `jev/scope.py`, shared with the backlog hold gate: the five the signals
were measured on; adding one is an owner decision). No `TYPESAFE_API_KEY`, or a repository that is not on the list, means no
call and byte-identical output. Text on stdin, or a diff saved outside any repository, is
judged by the working directory's repository alone. Details, the data rule and what
is deliberately not built: `docs/council-jev-shadow-2026-09-19.md`.

## Architecture

Pure Python (`subprocess` + `concurrent.futures`), no agent framework.
`engine.run_panel` fans out → `synthesize` (the chair) → `render`
(synthesis-on-top, raw panel below).
