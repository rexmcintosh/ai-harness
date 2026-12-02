# Delegate plugin nudge kept off

> **Status 2026-12-02:** **Active**, Monday 07:35 Lisbon time, one cron line.

**Contract:** v1.0 · **Date:** 2026-12-02 · **Entrypoint:** `~/.local/bin/delegate-hook-off` (source `setup/job-scripts/delegate-hook-off` since 2026-12-02) · **Log:** `~/projects/.session-gc/preamble-reapply.log` (shared with the preamble reapply)

## Purpose and authority

Rex turned off the Delegate plugin's `UserPromptSubmit` nudge in the 2026-10-10
clean-up audit. A plugin update brings the hook back. Once a week this script
reads each `~/.claude/plugins/cache/authority-hacker-plugins/delegate/*/hooks/hooks.json`
and, when the `UserPromptSubmit` list is not empty, sets it to an empty list and
prints `cleared <path>`. It changes nothing else.

**Secrets:** none.

## Success and evidence

Exit 0. A `cleared` line in the log means an update had turned the nudge back on
and the script turned it off. No line means nothing needed to change.

## Failure, escalation, and gaps

- No alert on failure. A failed run shows only in the shared log.
- Up to a week can pass between a plugin update and the next run, so the nudge
  can come back for a few days.
- Edit the source in `setup/job-scripts/`, then run `setup/job-scripts/install.sh`.
