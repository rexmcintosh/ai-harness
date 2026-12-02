# Small cron job scripts

Two cron jobs ran scripts that existed only in `~/.local/bin`, outside version
control. Their source now lives here; `install.sh` copies them into
`~/.local/bin`, where the crontab calls them. Edit the copy here, then run
`setup/job-scripts/install.sh`.

| Script | Cron | Contract |
|---|---|---|
| `ads-pull-daily` | 15:15 daily (Lisbon time) | [docs/contracts/ads-pull.md](../../docs/contracts/ads-pull.md) |
| `delegate-hook-off` | Monday 07:35 (Lisbon time) | [docs/contracts/delegate-hook-off.md](../../docs/contracts/delegate-hook-off.md) |

`install.sh` only copies the files. It does not touch the crontab. Before it
replaces a copy that differs, it saves the old copy in
`~/.local/state/job-scripts/<name>.<UTC time>`.

One change from the old copies: `ads-pull-daily` takes the commit e-mail from
`git config user.email` instead of a hard-coded address, because this repo is
public.

The watchdog checks the ads pull's log (`watchdog/triage.py` `check_ads_pull`).
