# Backblaze B2 + restic off-site backup

Daily encrypted backup of `/home/dev` on `bebop-vm`, the Linux VM hosted by the
Mac mini. The first B2 upload and remote recovery check are required before
activation. Installing the files does not start or enable the timer.

## Scope

Includes projects, assets, `.git` and worktrees, Claude/Codex histories and settings,
secrets, SSH keys, the wiki, local scripts, and preserved migration archives.
Online SQLite databases are copied through Python's SQLite backup API and checked
with `PRAGMA quick_check`. Originals and their WAL/SHM/journal files are excluded;
the consistent copies appear at `.local/state/restic-offsite/sqlite/<relative-path>`
in each snapshot, with a `manifest.json` list. Frozen `.codex/recovery-backups`
and `migration-archive` are included directly and are not duplicated into staging.

Excludes `node_modules`, `.venv`, `venv`, `__pycache__`, `.cache`, `.npm`, `.rustup`,
`.local/share/pipx/venvs`, `.cargo/registry`, `projects/ultimate-portugal/dist` (build
output that a deploy replaces while the backup reads it; rebuild it with `npm run
build`), T3 Code's undo points (`.git/refs/t3` in every ordinary checkout, see
[T3 undo points](#t3-undo-points)), and the runner's own machine-bound
`.config/restic-offsite` credentials, which live in the Bitwarden recovery record. Check these exclusions before
placing unique files inside those directories. Backups preserve links but do not
follow them. Data outside `/home/dev`, remote Supabase/Postgres databases, macOS
files, Lima's disk image, and system configuration require separate recovery.
This is a data backup, not a bootable image. Recreate the Linux VM and install
its tools before restoring. Other files are copied while services run, so this
is not one atomic filesystem snapshot.

The timer runs daily at 03:30 Europe/Lisbon, with up to ten minutes of jitter.
`Persistent=true` catches a missed run after startup. Keep 30 daily snapshots and
six monthly snapshots, grouped by the stable machine-specific host and tag. Configuration is bound to
the Linux machine ID to prevent reuse from mixing different machines. These count days and
months with successful snapshots, not exact calendar-age limits. Each complete
backup must pass repository metadata checks and an exact-snapshot recovery-probe
restore before retention runs. Failed or partial uploads never run retention.
Prune runs after successful Sunday backups to reclaim unused data. An exclusive
local lock prevents overlapping staging work. Only online database copies are
staged locally. The upload step keeps a private metadata cache in
`~/.local/state/restic-offsite/backup-cache`, described in
[Backup cache](#backup-cache). Probe restores, retention, unlock and manual
`restic-offsite restic` commands use `--no-cache`. Repository checks use a fresh
private temporary metadata cache, then remove it, so repeated trees do not download
the same pack repeatedly. No check cache is retained between checks. Allow space for
that temporary metadata as well.

## B2 account setup

1. Enable B2 on the Backblaze account. For a new account, choose the EU region.
2. Create a dedicated **private** bucket, for example `rex-bebop-offsite-<unique>`.
   Record the bucket's S3 endpoint, such as `s3.eu-central-003.backblazeb2.com`.
3. Set Lifecycle Settings to **Keep only the last version of the file**. Restic
   handles snapshot retention; this rule removes hidden superseded B2 versions
   after one day. Do not set an upload-age rule that hides current objects.
4. Leave Object Lock/default retention disabled for this setup, so restic can
   remove expired snapshots and prune unused data.
5. Under Application Keys, create `bebop-restic`, scoped to this bucket with
   **Read and Write** access. Select **Allow List All Bucket Names** for S3
   compatibility. Leave the filename prefix empty. Use an application key,
   not the master account key.
6. Save the endpoint, bucket, keyID, applicationKey and a new random restic
   password of at least 20 characters in Bitwarden. The applicationKey is shown
   only once. This password is separate from the Mac login password. Keep this
   recovery record accessible if the mini and VM are lost.

References: [Backblaze restic setup](https://www.backblaze.com/docs/cloud-storage-integrate-restic-with-backblaze-b2),
[Backblaze lifecycle rules](https://www.backblaze.com/docs/cloud-storage-lifecycle-rules),
[restic retention](https://restic.readthedocs.io/en/stable/060_forget.html).

## Install and configure

Restic is installed from Ubuntu's package repository. From this directory:

```sh
./install.sh
```

From the Mac terminal, enter the secrets through hidden prompts. They are saved
in a mode-600 file within a mode-700 directory and are not put in shell history:

```sh
ssh -t dev@bebop-vm '~/.local/bin/restic-offsite configure'
```

Do not paste secrets into chat. This command only saves configuration. After it
finishes, the agent can initialize the repository, upload and test the first
backup without another secret handoff. The configuration is deliberately not
replaced if it already exists.

## First backup and activation

Run on `bebop-vm` as `dev`. The initial upload can take time. Use systemd for the
upload so it survives an SSH disconnect. First initialize the new repository:

```sh
~/.local/bin/restic-offsite init
systemctl --user start --no-block restic-offsite.service
journalctl --user -u restic-offsite.service -f
```

When the service has finished, confirm `restic-offsite status` reports `ok` and
`verified: true`, and the service exited with status 0. Then run the initial
remote data check and a database restore test before enabling the timer:

```sh
(
  restic_check_cache=$(mktemp -d) || exit 1
  trap 'rm -rf "$restic_check_cache"' EXIT
  ~/.local/bin/restic-offsite restic check --no-cache=false --cache-dir "$restic_check_cache" --with-cache --read-data-subset=1%
)
```

For a database restore, obtain the successful snapshot ID from `status`, dump
`/home/dev/.local/state/restic-offsite/sqlite/manifest.json`, choose a listed DB,
and dump its staged path into a private temporary file. Open the restored file
with Python sqlite3 and run `PRAGMA quick_check`; expect `ok`. Remove that
scratch copy after the test. Never restore over a running database.

Only after those checks succeed:

```sh
systemctl --user enable --now restic-offsite.timer
systemctl --user list-timers restic-offsite.timer --no-pager
```

## Check and repair

```sh
~/.local/bin/restic-offsite status
systemctl --user status restic-offsite.service --no-pager
journalctl --user -u restic-offsite.service -n 60 --no-pager
~/.local/bin/restic-offsite restic snapshots --tag bebop-offsite
```

Each backup run first clears stale repository locks with plain `restic unlock` (never
`--remove-all`): a run killed by a restart leaves its lock, and the next run would fail
on it. Only locks from a dead process on this host, or not refreshed for 30 minutes,
are removed. A failed unlock is printed and the backup goes on (2026-11-27).

A status of `failed`, a failed unit, or no new successful snapshot for 36 hours
means protection needs attention. `last-error.json` preserves historical stderr from captured commands with nonzero exits,
with configured credentials removed and without recording restored file contents.
Its presence does not indicate current failure; use status and timestamps. Timeouts
and diagnostic write failures still fail the operation visibly. Status records backup ID, times, database
count and verification result. `last-success.json` separately preserves the last
verified snapshot and probe across failed later runs. The watchdog reads these files and
the service state every 30 minutes and alerts when a run fails, stops without a result,
leaves its snapshot unverified, or when no run has passed for 30 hours. It cannot tell a
run started by hand from one that died, so start runs through the service. After a good
run by hand, `systemctl --user reset-failed restic-offsite.service` clears an old failure. Repository structure and a recovery-probe
restore are tested on each run; this does not read every stored data pack.
Run periodic `restic check --read-data` when a full integrity audit is needed.

The private config accepts three time limits in seconds. `run_timeout` defaults
to 39600 for the run, including discovery, copying and verification. Keep it
below the service's 12-hour `TimeoutStartSec` to leave time to record a failure.
`restic_timeout` defaults to 36000 per command. `sqlite_timeout` defaults to
600 per database, including its integrity check. The earlier deadline wins.

The scanner checks the clock at each directory entry and before sizing each
database and write-ahead log. These checks cannot interrupt a stalled filesystem
call. The service's 12-hour `TimeoutStartSec` is the external limit. Even a
stop signal can be delayed until an uninterruptible kernel operation returns.
The runner checks each closed copy in a separate process with SQLite's
`query_only` mode. If time runs out, it stops the check, records a failure at
the SQLite stage and skips upload and retention.

Status reports `database_count` for staged copies and `skipped_database_count`
for databases that disappeared before copying. A missing copy stops the run at
the SQLite stage, even after a permanent deletion. The runner cannot tell if a
path will return during upload. It uploads nothing, keeps the previous verified
record and skips retention. The next run discovers the current databases afresh.

The runner trusts the home directory set by its service environment. The
configured home must match that absolute path. State must be exactly
`~/.local/state/restic-offsite` with `~` expanded. The home, state and SQLite
staging paths cannot use symbolic links. Before upgrading a redirected
installation, preserve the current state and restore the standard directory
layout while the backup is idle. The Linux runner uses `/proc/self/fd` to
keep cleanup in the state directory it locked, even if the directory moves.
The runner also locks `restic-offsite.lock` in the user's private runtime
directory (`$XDG_RUNTIME_DIR`, default `/run/user/<uid>`). Use the same directory
for the service and command line. It must exist, belong to the runner and deny
access to other users. This lock survives replacement of the state tree. It
releases on exit. Leave the file in place.
Run database staging before any other threads open files. The runner identifies
the read-only SQLite handle by checking which file the connection opened.

If a partial snapshot exists, diagnose unreadable/changing files and rerun.
Never bypass the failed-backup check or remove a repository lock while a backup
is running. A failed backup leaves the timer's service visibly failed and cleans
only its own SQLite staging directory. The runner needs free space for roughly
twice the active SQLite file and WAL sizes plus a 512 MiB reserve, on top of the
kept backup cache and the temporary check cache (each about 0.5 GB in January 2027). The recovery record
must live outside this machine. A bucket-scoped read/write key can also delete
backups if the `dev` account is compromised. This setup protects against machine
loss; it does not promise immutable recovery after an account compromise. Encrypted backups of local secrets do not replace
that record.

## Backup cache

restic compares each folder with its listing in the previous snapshot. Without a
local cache it reads every one of those listings from B2, one request per folder,
even when nothing changed. On 2027-01-01 that cost about 0.65 seconds per folder
across roughly 81,000 folders, so the run approached its 10-hour `restic_timeout`
while reading almost no file data. A test listing of 62 folders took 98 seconds
without a cache, 37 seconds with an empty cache and 9 seconds with a warm one.

The upload step therefore passes `--cache-dir ~/.local/state/restic-offsite/backup-cache`.
The runner creates it with mode 700, excludes it from every snapshot and never
removes it, also after a failed run. If a link or a file has that name, the run fails
at the upload stage and changes nothing there. It holds encrypted copies of the repository index and of the packs that
hold folder listings: about 0.5 GB in January 2027 (463 MB of listing packs and
57 MB of index). It grows with new folders and shrinks when Sunday's prune removes
old packs. It has no size limit of its own: it can only hold copies of repository
metadata, so it stays near that size. Only the upload uses it. Checks keep their own
fresh cache.

The folder is disposable. Delete it only while no backup runs
(`systemctl --user is-active restic-offsite.service` prints `inactive` or `failed`).
The next run downloads it again, which makes that run slower. To go back to no
cache, install an earlier runner and then delete the folder.

## Recover on a replacement VM

Install restic and this runner and configure it from Bitwarden against the **same**
repository. Do not run `init` on an existing repository.

Use the `snapshot_id` from the last verified `last-success.json` record
(`verified` must be true). An upload can fail verification after restic has
saved the snapshot. The raw `restic` command will still select it as `latest`.
On the original machine, `restic-offsite verify` checks the recorded good
snapshot even after a later failure.

If the local record is lost, a later snapshot may contain
`.local/state/restic-offsite/last-success.json` from a **previous** run.
Check that the recorded ID still exists and that its recovery probe matches
the record. If there is no verified record, treat every candidate as unverified.
Check the manifest, database copies and recovered files in an empty scratch
directory before using them. Always restore by explicit ID.

```sh
~/.local/bin/restic-offsite restic snapshots --tag bebop-offsite
~/.local/bin/restic-offsite restic restore SNAPSHOT_ID --target /path/with/enough/space --exclude /home/dev/.config/restic-offsite
```

Preserve the replacement machine's newly configured `.config/restic-offsite`
directory when copying the restored home. Do not replace it with the old machine's
configuration; its machine-ID binding will reject the replacement VM.

Restored home files are under `<target>/home/dev`. Stop each database's consumer.
For every relative path listed in the restored SQLite `manifest.json`, copy
`<target>/home/dev/.local/state/restic-offsite/sqlite/<relative-path>` to the same
path under the restored home, remove only that database's `-wal`, `-shm` and
`-journal` companions, and verify SQLite integrity before starting its consumer.
Check file ownership and permissions, recreate excluded dependencies, and test
service behavior before replacing the working home. Use the snapshot's database
copies rather than any earlier raw database archive.

### T3 undo points

T3 Code saves the working files after each chat turn as a Git commit, and keeps a ref to
it under `.git/refs/t3/`. It uses them for "rewind" and for the diff of a turn. No branch,
tag or worktree needs them, and T3 makes new ones as it goes.

The backup leaves the loose refs out. Automatic `git gc` moves loose refs into
`packed-refs` and deletes the files; on 2026-12-27 it did that to about 1,800 of them in
one repository while restic was reading them, so the run ended with exit code 3. Refs that
are already in `packed-refs` are still saved. Their commits are ordinary Git objects and
are backed up like the rest (as copied live files, not one atomic Git snapshot).

Branches, tags and worktrees do not depend on these refs. In a restored repository, T3's
rewind and turn diffs of old chats say the checkpoint is unavailable; one that was in
`packed-refs` may show an older value.

To get most of them back, run this in the restored repository before any other Git work
there. Restored files keep their old dates, so the next automatic `git gc` (after a
commit or a fetch, for example) may remove unused commits at once. The commands below
never start one. They stop at the first error, and "rebuilt N undo points" at the end
means they worked.

It is best effort. A commit names the ref it was made for. If two name the same ref, the
one with the newest commit date is used, also over a value that is already there. A copy
of another undo point names the original, so it does not come back.

<!-- rebuild-t3-refs -->

```sh
(
  set -eu
  t=$(mktemp -d)
  git cat-file --batch-all-objects --batch-check='%(objecttype) %(objectname)' > "$t/objects"
  sed -n 's/^commit //p' "$t/objects" > "$t/commits"
  git log --stdin --no-walk --format='%H %s' < "$t/commits" > "$t/log"
  sed -n 's#^\([0-9a-f]*\) t3 checkpoint ref=\(refs/t3/[^ ]*\)$#update \2 \1#p' "$t/log" > "$t/all"
  sort -s -u -k2,2 "$t/all" > "$t/updates"
  git update-ref --stdin < "$t/updates"
  echo "rebuilt $(wc -l < "$t/updates") undo points"
  rm -r "$t"
)
```

Only `.git/refs/t3` is left out. If any other ref or file disappears during a run, the
run still fails: a lost branch is a real gap in that snapshot. `git gc` at the wrong
moment can also cause that. The next run repairs it.

## Verification

```sh
python3 -m unittest discover -s offsite-backup -v  # from repo root
```

The tests use a temporary encrypted restic repository and a live WAL database.
They verify actual recovery of settings, unpushed Git work, assets and committed
SQLite data; exclusion of dependencies and raw active DB files; overlap refusal;
and failure without retention for restic's partial-backup exit code 3. They use
no cloud credentials or live source data.

## Setup evidence, 2026-10-05

Restic 0.16.4 from Ubuntu was installed on the arm64 VM. Nine focused tests passed during initial preparation.
A read-only online-copy rehearsal against the real home copied and checked 74
SQLite databases in 31 seconds, using 433,470,791 bytes of staging. The copies
were removed afterward. No production files were restored or changed.

The full repository suite reported 2,153 passes, one skip, and three existing
failures, also reproduced on unchanged main: `test_backfill_reads_recent_outputs_once`
and both real-ledger price coverage tests in `tests/venice_usage/test_price_coverage.py`.
The system Python test invocation lacked Flask; the complete run used the existing
repository virtual environment. These failures do not involve backup code.

B2 credentials, the first remote upload, remote data check/database restore, and
timer activation were pending at initial preparation. See the current setup evidence below.

## Account setup, 2026-10-06

B2 credentials are configured. The destination is the private bucket
`rex-bebop-offsite` in `us-east-005`. Its lifecycle removes hidden old versions
after one day; Object Lock is disabled. The service credential was narrowed to
this bucket. The account-wide recovery credential in Bitwarden remains valid.
An extra bucket created by mistakenly supplying the intended bucket's ID was
removed along with the two newly created repository objects.

The first upload transferred about 21.3 GB, then B2 rejected further uploads
with `storage cap exceeded`. The Daily Storage Cap was increased to $0.05.
This is at most about $1.50 of storage charges per 30 days before tax, not a
limit on other charge categories or a guaranteed bill. Existing uploaded packs
were indexed and reused. A later service interruption preceded global memory
exhaustion; the user service manager was restarted, Cockpit and the session
bridge were checked active, and the backup was retried without discarding data.

[Backblaze cap instructions](https://www.backblaze.com/docs/en/cloud-storage-create-and-manage-caps-and-alerts).

## Active backup and recovery evidence, 2026-10-06

The first complete snapshot is `8cf9f7d8d7f0fda1956f722826249b60d56f613c1ca5ffdf288ec73c5bb2a7ec`.
It contains 75 consistent SQLite copies. The backup service completed with exit
status 0 after repository metadata verification, an exact-snapshot probe restore,
and retention. The separate cloud audit checked 1% of stored data packs (20 packs)
and found no errors. Four files totaling about 282.6 MiB were restored into a
private scratch directory: settings, the installed runner, the repository's
working agreement, and a staged Codex history database. Every SHA-256 matched
the pre-upload source. The restored database passed `PRAGMA quick_check`.
Scratch files and the temporary audit cache were removed.

A no-cache repository metadata check took about twelve minutes. The same check
with a fresh temporary metadata cache completed in about one second. Automated
verification now uses that private per-check cache and removes it on normal
success or failure. SIGKILL or power loss can leave temporary files behind.
Until 2027-01-01, backups and probe restores ran without a persistent cache. Since
then the upload keeps one; see [Backup cache](#backup-cache).

Thirteen focused backup tests pass, including cache cleanup after verification
success and failure. The full suite reports 2,157 passes, one skip, and the same
three unrelated failures listed above. Council approved the production changes;
its requested cache flag test coverage was added and the focused suite rerun.

The daily timer is enabled and active. At activation, its next run was
2026-10-07 03:36:21 Europe/Lisbon, within the configured 03:30 plus ten-minute
jitter window. An additional incremental backup was already running at activation.
The verified snapshot remains recoverable independently of that later run.
Private commissioning evidence is in `~/.local/state/restic-offsite/`, including
`last-success.json`, `cloud-recovery-test.json`, test logs and review records.
Use the health checks above for current status rather than this dated record.

## Review fixes, 2026-10-13

Seven scheduled runs from 2026-10-07 to 2026-10-13 each finished with exit status 0
and a passed recovery check. Review then found two reliability gaps, now fixed:

- `restic backup` runs with `--json --quiet`, so its output is only the final
  summary. Before, about 40 progress lines per second were held in memory for
  the whole upload, which reaches hundreds of thousands of lines on a daily run.
- The runner removes its SQLite staging before it writes `status: ok`. If that
  removal fails, the status is `failed` with `failed_stage: cleanup`, and
  `last-success.json` still names the verified snapshot.
- Captured restic stderr is drained as it arrives. Only the last 32 KiB is kept
  in memory, starting at a whole line, and it is redacted before it is saved.
- SIGTERM, SIGINT and SIGHUP, including a systemd stop or `TimeoutStartSec`
  expiry, record `status: failed` with `error_type: Terminated` and the stage
  that was running, then remove staging. An uncatchable SIGKILL or OOM kill
  leaves `running` on disk; `restic-offsite status` then records and reports
  `interrupted` when no run holds the lock. Treat `interrupted` like `failed`.
- Database copying also checks free space before and during each copy and
  stops while the 512 MiB reserve remains, because live databases can grow
  after the estimate.
- `status.json` stays `running` through verification, retention and cleanup,
  and becomes `ok` only at the end. `last-success.json` records the verified
  snapshot as soon as verification passes. Any unfinished state with no lock
  holder is reported as `interrupted`, and the next run records it under
  `previous_run_interrupted`.
- New snapshots exclude `.config/restic-offsite`. Earlier snapshots still hold
  it, so keep the `--exclude` in the recovery restore command.

- Captured stdout is capped at 1 MiB; more output fails the command. A missing
  or unreadable `status.json` is reported as `unknown`.

- `restic-offsite verify` checks the current snapshot when the latest run is
  `ok`. Otherwise it checks the snapshot in `last-success.json`, updates only
  that file, and leaves the failed or interrupted current status in place.
- `uploaded_at` marks the end of the upload. `finished_at` is set only when
  the run ends, with success or failure.

- One run budget, `run_timeout` (default 39600 seconds, 11 hours), caps every
  restic command in a backup run, so a slow late stage times out and is
  recorded before the service's 12-hour `TimeoutStartSec` would stop it.
- Every discovered database and its journals stay excluded from raw uploads.
  The current runner requires a staged copy of each discovered database before
  upload, as described in [Check and repair](#check-and-repair).
- The configuration directory and file must be owned by the running user and
  have no group or other permissions (for example 700 and 600).
- Each run removes `verify-cache-*` directories left by a killed run, and
  backups exclude that prefix.

The run budget also covers database discovery and copying, so a slow SQLite
stage fails as `failed_stage: sqlite` with `TimeoutError`.

Thirty focused backup tests pass, including races where a database disappears
before it is opened and a malformed earlier `status.json`. Run `./install.sh`
after merging so the installed runner matches this version; the timer stays
enabled.
