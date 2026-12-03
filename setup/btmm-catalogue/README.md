# Books That Made Me monthly catalogue job

The monthly catalogue (`my-9-books/scripts/monthly-catalogue.py --upload`) uploads
to production, so it runs only from a clean `main` whose `HEAD` matches a freshly
fetched `origin/main`. Until 2026-12-02 the systemd unit ran it from the primary
checkout, `~/projects/my-9-books`. Any open branch there made it fail: it failed on
2026-11-05 and nobody was told.

Now the unit runs `~/.local/bin/btmm-catalogue-run` (source: `run.sh` here). The
wrapper keeps its own clone at `~/.local/state/btmm-catalogue/repo`, resets it to
`origin/main` (fetch, switch to `main`, hard reset, clean), runs
`pnpm install --frozen-lockfile`, then runs the catalogue script from the clone.
The primary checkout is never read.

| File | Installed to |
|---|---|
| `run.sh` | `~/.local/bin/btmm-catalogue-run` |
| `btmm-catalogue.service` | `~/.config/systemd/user/` (oneshot, 12 h limit) |
| `btmm-catalogue.timer` | `~/.config/systemd/user/` (the 5th at 04:00 UTC, `Persistent=true`) |

Install or update: `setup/btmm-catalogue/install.sh`.

Check without building or uploading: `~/.local/bin/btmm-catalogue-run --check`
(prepares the clone and runs the script's checkout guard).

State: `~/.local/state/btmm-catalogue/last-run.json` (`status` installed,
running, ok or failed; `started`; `finished`; `detail`) and `last-run.log`.
`install.sh` writes `installed` the first time. The watchdog reads the JSON
(`check_btmm_catalogue`) once the timer unit exists:

- failed: crit (also when the run was killed: an exit trap records it);
- running for more than 14 h: crit;
- installed and the first run (the next 5th, 04:00 UTC) is 14 h overdue: warn;
- no good run for 33 days: warn;
- the file missing or unreadable: warn.

One run at a time (`run.lock`): `--check` gives up at once if a run holds the
lock; an upload waits up to 30 min, then records a failure. The wrapper refuses
to start an upload when it cannot write `last-run.json`. A clone left half-made by
a killed run is removed and made again.

A failed state stays until the next good run, and the watchdog repeats a standing
crit every 6 hours. To clear it, fix the cause and run the job again:
`systemctl --user start btmm-catalogue.service`. alert-watch has no rerun entry
for this job, so it never starts an upload by itself.

The build streams Open Library's data dumps from archive.org and keeps none on
disk (my-9-books commit `da3747f`, December 2026). Before that it
downloaded them into `~/btmm-work/dumps` (about 17 GB a month, never deleted).
It needs at least 12 GiB free at the start (the script checks); its own work
files in `~/btmm-work` peaked at about 7 GB in October. `watchdog.cleanup` never
touches that folder. A streamed `--dry-run` on the 2026-10-31 dumps passed on
2026-12-03 (79 minutes, 1,499,143 books). The first upload from the clone is due
on 2026-12-05.

Contract: [docs/contracts/btmm-catalogue.md](../../docs/contracts/btmm-catalogue.md).
