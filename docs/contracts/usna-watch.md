# HQ watch: USNA Summer Seminar 2027 application

> **Status 2026-12-02:** **Active**, 09:05 and 15:05 Lisbon time, one cron line. It stops itself after it sees the application open.

**Contract:** v1.0 · **Date:** 2026-12-02 · **Entrypoint:** `~/projects/hq/watch/usna-summer-seminar.py` (HQ repo, `master`, no remote) · **State:** `~/.local/state/hq-watch/usna-summer-seminar.json` · **Log:** `~/.local/state/hq-watch/usna-summer-seminar.log`

## Purpose and authority

Rex, 2026-10-14: a family application for the USNA Summer Seminar 2027. Last year the
application opened on 6 Jan 2026 at 09:00 EST. Twice a day the script reads
`https://www.usna.edu/Admissions/Programs/NASS.php`, keeps only the status lines
(open and close dates, the "applications are closed" banner, any apply link), and
sends Rex one Telegram message each time those lines change. It reports a fetch
failure only after 3 failed days in a row. It writes only its own state file.

**Secrets, names only:** the Bebop bot token, through `ai-harness/bin/tg-send`
(`TG_ENV` is not set on this line, so `tg-send` uses the Bebop bot file).

## Success and evidence

The state file's `checked` time is the evidence of the last good run. Checked
2026-12-02: `checked` is 2026-12-02 09:05 UTC, `fails` is 0, the last change was
seen on 2026-11-06. The log is empty because a good run prints nothing.

## Failure, escalation, and gaps

- Fetch failures alert Rex after 3 days.
- If the script crashes before it writes the state file, nothing alerts. The
  watchdog does not check this job.
- When the application opens, the job stops itself. The cron line then stays in
  place doing nothing; remove it after the alert.
