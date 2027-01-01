# Current setup (living reference)

Last verified: 2026-11-27. This is the one place that says how Rex's machines and
tools fit together **now**. Update it in the same change whenever the setup
changes (a new app, a new link between machines, a new always-on job, a resize).
Older documents ([ARCHITECTURE.md](ARCHITECTURE.md), the
[Oct 2 runtime record](vps-decommission-2026-10-02.md)) are history and context.

## Machines

| Machine | What it is | Role |
| --- | --- | --- |
| **bebop-vm** | Ubuntu 24.04 arm64 VM (kernel 6.8.0-151) (Lima, `vz`) inside the Mac mini. Linux hostname `lima-vps`, Lima instance `vps`, user `dev` (passwordless sudo). Tailnet `100.99.202.95`, `bebop-vm.taila64e8f.ts.net`. 8 CPUs, 14 GiB RAM (since 2026-11-27), 4 GiB swapfile, 100 GiB disk. | Where all work runs: projects, T3 server, Claude and Codex sessions, cron, services. |
| **mini** | Mac mini M4, 16 GB, macOS Tahoe. Login `bebop_admin` (`ssh bebop_admin@mini`, `100.65.130.64`). Auto-login on, FileVault off, sleep off (Amphetamine), restarts after power loss. LaunchAgent `io.lima-vm.autostart.vps` starts the VM at login. | Host for the VM only. Rex uses it for nothing else, so the VM gets priority for memory. Not used for on-screen jobs. |
| **rexmb** | MacBook, M1, 16 GB. Claude, ChatGPT and T3 Code apps, Tailscale. | Rex's daily window into the VM. If on-screen (computer-use) jobs are set up, they run here, only while it is open. |
| iPhone, iPad | Tailscale clients. | Thin clients. |
| cai-laptop | Windows, someone else's laptop on the tailnet. | Not part of Rex's work setup. |

The VM is reachable **only over Tailscale** (ufw DROP, inbound on `tailscale0`
only; see [MESH-ONLY-LOCKDOWN.md](MESH-ONLY-LOCKDOWN.md)).

## How Rex works

- **T3 Code** is the main work app (since 2026-11-03). Its server runs on the VM:
  `t3 serve` v0.1.11 as the user service `t3code.service`, on `127.0.0.1:3773`,
  shared on the tailnet at `https://bebop-vm.taila64e8f.ts.net:8444`.
  The MacBook's T3 app connects to that server; the MacBook is a window.
  - **MacBook linked (2026-12-03):** the VM links to `RexMB` (environment
    `263ba930-8bf0-4220-a2a8-eab8d46014c8`) at `https://rexmb.taila64e8f.ts.net`
    (the Mac's own `tailscale serve` of its T3 desktop server, 127.0.0.1:3773),
    full-access, expires 2027-01-27 (renewed 2026-12-28). Agents here can start threads on the Mac
    (`t3_thread_launch` with that environmentId; pass `modelSelection`, Mac
    scratch projects have no default model). Re-link before expiry: on the Mac
    `~/.t3/bin/t3 pair --label bebop-vm-agents` (over `ssh rexmcintosh@rexmb`),
    then here `t3 environment link https://rexmb.taila64e8f.ts.net
    --pairing-code <token> --access full-access`. Never print the token. The Mac
    also has the Antigravity provider on (Gemini 4 Neon). Since 2026-12-06   - **Copywriting goes to Gemini Neon (2026-12-03):** Rex's rule in both machines'
    `~/.claude/CLAUDE.md` ("Copywriting goes to Gemini Neon").
  - **Neon on the VM (2026-12-06):** the Antigravity CLI 1.5.25 (linux_arm64, from
    Google's own manifest `antigravity-cli-auto-updater-974169037036.us-central1.run.app/
    manifests/linux_arm64.json`, sha512 checked) lives at
    `~/.local/share/antigravity-cli/1.5.25/antigravity`, linked as `~/.local/bin/agy`.
    Rex signed it in with Google OAuth on 2026-12-06 (token in
    `~/.gemini/antigravity-cli/`; optional "help improve" data sharing left OFF).
    `agy models` lists `gemini-4-neon-low|medium|high|xhigh`. Headless use:
    `~/.local/bin/neon-write [--model ...] < brief` runs `agy -p --output-format json`
    in an empty temp folder with `~/.config/neon-writer/settings.json` denying
    `read_file(*)`, `write_file(*)`, `command(*)` and the other file tools (headless mode
    also auto-denies writes and commands). Web fetch could not be denied by rule; with
    files blocked there is nothing local to leak. Proven with `env -i HOME PATH` (cron
    shape): 6 to 9 s for a short piece. T3's `antigravity` provider instance is enabled in
    `~/.t3/userdata/settings.json` with `config.binaryPath` `/home/dev/.local/bin/agy`
    (backup `settings.json.bak-before-antigravity`); T3 now sees it with no constraints,
    but no T3 Antigravity thread has run yet (untested). The iPad app showed no install
    buttons, so the CLI was installed by hand. The CLI has its own auto-updater
    (`~/.gemini/antigravity-cli/updater/`); after an update, re-run a canary (ask it to
    read a file outside its folder) to prove the deny rule still holds. Updates: `agy update`, or re-run the
    manifest download. If the sign-in expires, `agy` with no arguments in a terminal
    starts the Google OAuth code-paste flow again (Rex pastes the code).
   files: `~/.claude/CLAUDE.md.bak-20261203-neon`.
  - **Browser control on the MacBook (2026-12-03):** Mac T3 Claude threads get
    Claude in Chrome through the user MCP server `chrome-bridge`
    (`~/.local/bin/claude --claude-in-chrome-mcp`; the name `claude-in-chrome`
    is reserved). Chrome reaches it through the native host
    `com.anthropic.claude_code_browser_extension` (manifest in Chrome's
    `NativeMessagingHosts`, wrapper `~/.claude/chrome/chrome-native-host`).
    `~/.claude.json` also has `claudeInChromeDefaultEnabled: true` (backup
    `~/.claude.json.bak-20261203-chrome`), but that setting alone gave T3 threads
    no Chrome tools; the `chrome-bridge` MCP server is what works. Proven: a Mac thread made a Gmail
    filter in Rex's signed-in Chrome. The Mac's `claude` CLI over SSH cannot
    log in (no keychain), so browser jobs run as Mac T3 threads, not over SSH.
  - **Gmail connector limits:** the claude.ai Gmail connector reads, drafts and sends
    only. Archive, label, spam and filter calls fail with "Insufficient scope", and it
    has no filter tool. Do those through a MacBook thread (above). The Chief of
    Staff BRIEF says so too. Link renewal: backlog item
    `2026-12-03-renew-macbook-t3-link`.
  - T3's CLI can drive threads: `t3 thread list|start|send|show`.
  - **Chief of Staff thread** (since 2026-12-01; replaces the OpenBot plan): the
    thread "Chief of Staff" in the T3 project "Bebop HQ" (root `/home/dev`), Claude
    Opus, full access. Two T3 scheduled tasks post into it at 08:00 and 18:00
    Lisbon, each in a fresh session. Its memory is files, not chat:
    `~/projects/hq/chief-of-staff/BRIEF.md` (standing orders and authority),
    `~/projects/hq/now.md` and `log.md`. Each run starts with
    `python3 ~/projects/hq/chief-of-staff/snapshot.py` (local state, read-only),
    then T3 threads, Gmail and Calendar through its own tools. It may read, draft,
    update now.md and the backlog, and start up to 2 worker threads per run (4
    open at most). Sends, calendar changes, merges, public or paid actions wait
    for Rex; money moves never. No Telegram. Since 2026-12-03 a webhook task, "Infra
    alerts → Chief of Staff" (`scheduled-task:f68755ab-...`), takes alerts from the
    Cloudflare Worker `bebop-alerts`; the VM job `bebop-alerts-pull` delivers them
    (see the services table). Since 2026-12-16 it runs in its own alerts thread
    (unbound, fresh session per alert), not this retired HQ thread; it reports to
    the WorkOS Chief of Staff chat. The HQ morning and evening tasks are disabled.
    MacBook linked 2026-12-03.
    T3 shows the next runs in UTC (08:00Z, 18:00Z), but `fixed_time` tasks run on
    the server's local clock (`Europe/Lisbon`), so they stay at 08:00 and 18:00
    Lisbon after the clocks change (checked in the T3 0.1.11 scheduler code on
    2026-12-02). No retime is needed.
    Task ids end in `cos-morning-setup-2026-12-01` and `cos-evening-setup-2026-12-01`
    (`list_scheduled_tasks` in the Bebop HQ project).
- **Claude desktop app** (MacBook): each sidebar chat runs a CLI program on the VM
  (`~/.claude/remote/ccd-cli/<version>`, parent `~/.claude/remote/srv/.../server`).
  Programs idle for 24 h are stopped nightly by `idle-chats`
  ([setup/idle-chats](../setup/idle-chats/README.md)); typing in a chat resumes it.
- **Codex app** (MacBook): connects over Tailscale SSH and a relay
  (`codex app-server proxy`) to one shared Codex background server on the VM
  (`codex app-server --listen unix://`, started by the app; not managed by
  `codex app-server daemon`). Restart it with SIGTERM; the app starts a new one.
- **ChatGPT app**: Rex chats with "Steve" (a ChatGPT Dot), by typing only. Steve
  cannot touch the VM.
- **Terminal / tmux** sessions on the VM: a separate lane from the apps.

## Always-on services on the VM

| Service | How it runs | Tailnet address |
| --- | --- | --- |
| T3 server | user `t3code.service` | `:8444` |
| Finance tracker (Next.js) | user `finance-tracker.service`, `127.0.0.1:3000` | `https://bebop-vm.taila64e8f.ts.net` |
| Nutrition tracker | node `src/main.ts` in `~/projects/nutrition-tracker/server`, `127.0.0.1:3791` | `:8445` |
| Home Assistant | Docker container `homeassistant`, restart `unless-stopped`, `8123` | `:8443` (also plain `8123` on the tailnet) |
| earlyoom | system service; settings managed by the memory guard | |
| Backups | `restic-offsite.timer`, daily 03:30 | |
| Outside alarm | Cloudflare Worker `bebop-uptime` ([setup/uptime-worker](../setup/uptime-worker/README.md)), cron every 5 min; the VM (cron `bebop-uptime-ping`) and the Mac mini guard ping it; it messages Rex when a ping is late (house power or internet down). Watched by the VM watchdog. Added 2026-11-27. | `https://bebop-uptime.rex-651.workers.dev` (secret in an `Authorization` header; Cloudflare logs show it as REDACTED) |
| Infra alerts to T3 | Cloudflare Worker `bebop-alerts` ([setup/alerts-worker](../setup/alerts-worker/README.md)): GitHub failed workflow runs (webhooks on 6 repos), a 5-minute check of 10 live sites (alert after 2 failures in a row), and Supabase health and row growth from the VM (cron `bebop-alerts-supabase`, every 5 min, posts to `/ingest`). It queues one clean alert (same id at most once per 6 h). T3 is tailnet-only and Cloudflare cannot reach it, so the VM cron `bebop-alerts-pull` (every minute) fetches the queue and posts each alert to the T3 webhook task "Infra alerts → Chief of Staff", acking only what T3 took. If the VM is down, `bebop-uptime` reports it and the Worker keeps alerts 12 h. Cloudflare notifications (`/cloudflare`) are built but not connected: the token lacks the Notifications Write permission. New source: README "Add a new source". Added 2026-12-03. Telegram alerts unchanged. | `https://bebop-alerts.rex-651.workers.dev` (every path checks a secret) |
| Watchdog extras | cron: `python3 -m watchdog.heal` every 5 min (restarts a service that runs but does not answer; at most once per 6 h; never T3; pause file `~/.local/state/heal/pause`) and `python3 -m watchdog.weekly` Mondays 09:00 (one Telegram line: all well, or what needs a look). Logs in `watchdog/logs/`. Also the other no-AI fixers: `watchdog.fix_backup` and `watchdog.fix_jobs` every 15 min, `watchdog.cleanup` hourly (live since 2026-11-27), and `watchdog.fix_orphans` at :10 and :40 (stops a leftover `codex` process after 3 h) (see [watchdog/README.md](../watchdog/README.md), "Automatic fixers"). Crontab backup before the fixer lines: `~/.local/state/crontab.bak-20261127-fixers`. Added 2026-11-27. | |
| Code review (council) | `council` (pipx, from this repo). `council review --diff` runs on Rex's ChatGPT, Claude and Google plans through the `codex`, `claude` and `agy` tools on the VM; no API key. One seat per panel is Gemini 4 Neon, only for repositories on its list ([why](council-neon-seat-2026-12-25.md)). When a plan is out, another answers and the report says REDUCED PANEL. Run log: `~/.local/state/council/runs.jsonl`. Since 2026-12-25 nothing here uses Venice AI. | |
| Cron jobs | `crontab -l` (40 active lines on 2026-12-05, four of them the DIEM drain, now retired, see [contracts/diem-drain.md](contracts/diem-drain.md); full list with owners in [contracts/README.md](contracts/README.md)). Debian cron ignores `CRON_TZ`; all times are server time, Europe/Lisbon. Since 2026-12-02 the scripts `ads-pull-daily` and `delegate-hook-off` are installed from [setup/job-scripts](../setup/job-scripts/README.md), and the user timer `btmm-catalogue.timer` (5th of each month, 04:00 UTC) runs `~/.local/bin/btmm-catalogue-run` from its own clone ([setup/btmm-catalogue](../setup/btmm-catalogue/README.md)); the watchdog checks both jobs. | |

## Service keys on the VM

| Key | Where | Use |
| --- | --- | --- |
| Cloudflare (`CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`, user token, verified 2026-11-27) | `~/.env` | `wrangler deploy` of Workers (e.g. `bebop-uptime`). It cannot create D1 databases or read billing. Site deploys do not use it (Workers Builds). |
| Alarm bot `@Alertbebopbot` token (alert-only, made 2026-11-27; separate from the Bebop bot so a leak can only spam) | Mac mini `~/.config/mini-guard/telegram-token` (600); Cloudflare Worker secret `TELEGRAM_TOKEN` on `bebop-uptime` | outside alarm and Mac mini guard messages to Rex (chat 7735693897) |
| bebop-uptime ping secret | `~/.config/bebop-uptime/secret` (600); same value as the Worker secret `PING_SECRET` and in the mini's `~/.config/mini-guard/config.json` | VM and mini pings, watchdog reads `/status` |
| bebop-alerts secrets (2026-12-03) | `~/.config/bebop-alerts/` (dir 700, files 600): `t3-url` (the T3 webhook URL; the URL is the secret; VM only, never in Cloudflare), `github-secret`, `ingest-secret`, `cloudflare-secret`. The last three are also Worker secrets on `bebop-alerts` (`GITHUB_WEBHOOK_SECRET`, `INGEST_SECRET`, `CF_WEBHOOK_SECRET`) | GitHub webhook signatures; the VM pull job and Supabase check, `/outbox`, `/ack`, `/status`; the Cloudflare notification destination once made. `SUPABASE_ACCESS_TOKEN` stays in `~/.env` and never goes to Cloudflare. |
| App Store Connect API (team key `M59TFWW762`, App Manager, added 2026-11-27) | `~/.appstoreconnect/private_keys/AuthKey_M59TFWW762.p8` (600); key and issuer ids in `~/.appstoreconnect/config.env` | MeetTrack store page: text, screenshots, build choice, review notes. Helpers in `~/.appstoreconnect/tools/` (`asc.py` signs each call; `fill_text.py` reads `splash_poller/ios/APP_STORE.md`; `upload_shots.py`). Submitting for review stays Rex's step. |
| Claude long-lived token `CLAUDE_CODE_OAUTH_TOKEN` (made with `claude setup-token` on 2026-12-15; valid 1 year, so renew before 2027-12-15) | `~/.env` (600). `~/.zshenv` loads `~/.env` but unsets this one key | Unattended `claude -p` jobs read it by name: the Ultimate Portugal engine runs (morning, evergreen, refresh, fix, revise), alert-watch runs and the watchdog investigator. It goes to the `claude` command only. Interactive sessions (T3, terminal) keep the stored login, which still expires (2026-12-20 to 12-23, then `claude auth login`); the council backup accepts only that stored login. Renew: `claude setup-token`, then replace the line in `~/.env`. |
| Telegram bots (MeetTrack bot `@meettrack_bot` added 2026-11-27) | MeetTrack: `~/.config/meettrack/telegram.env` (600). Bebop: `~/.claude/channels/telegram/.env` | `tg-send` reads the token file named by `TG_ENV` (Bebop's file when unset). The meet monitor (`watchdog/run-expect.sh`), `coverage_check.py`, `discover_meets.py` and alert-watch notes (`alertwatch/config.toml` `tg_env`) set it to the MeetTrack file. Everything else, the general watchdog report included, stays on Bebop. Both bots write to Rex's private chat `7735693897`. Rex's replies to @meettrack_bot become alert-watch runs (`alertwatch/telegram_in.py`, cron every minute, since 2026-11-28); "yes A7", "no A7", "more A7" and "list" answer the asks in alert-watch notes, and the same job sends the ask reminders (since 2026-11-29; one combined message at most once a day since 2026-12-06). Since 2026-12-06 a fix only a Claude session can merge (a denied path) and an ask that expires are filed in `~/projects/hq/chief-of-staff/issues/` instead of becoming phone asks; nothing else reads that bot's messages. Meet monitor alerts are one line each since 2026-11-29. |

## Memory

- 14 GiB RAM (raised from 12 on 2026-11-27), 4 GiB swapfile. Out-of-memory stops happened often in November.
- **Memory guard** ([docs/memory-guard.md](memory-guard.md)): earlyoom prefer/avoid
  lists and per-scope caps for agent and SSH sessions.
- **Browser helper stand-in** `mcp-lazy` ([setup/mcp-lazy](../setup/mcp-lazy/README.md)):
  the Playwright MCP starts only when a session uses it (Claude and Codex).
- **idle-chats** nightly at 04:00 (see above).
- **zswap** on since 2026-11-27 (compressed swap cache, zstd, zsmalloc, 20% pool):
  `zswap-settings.service`, files in [setup/zswap](../setup/zswap/README.md).

## VM disk space

Checked 2026-12-19. The persistent system journal uses a 256 MiB limit in
`/etc/systemd/journald.conf.d/60-bebop-size.conf`. The WorkOS disk runner
accepts `status 0` for current build room. Subtract any manual allowances
separately. For trusted foreground npm tests, `--reuse-npm` can expose matching
libraries read-only with private caches. It keeps the clean install allowance
and falls back to a private install when verification fails before launch.

The optional [T3 copy report](../sessiongc/README.md#monday-review-of-t3-copies)
is separate from the Monday branch sweep. It prints a list for review only.
A user cron line runs it on Mondays at 07:45 inside the session-gc block and
overwrites `~/.local/state/session-gc/finished-copies-latest.txt` (private, 0700
folder). It deletes nothing.

## Alert handoffs

The Chief of Staff issues folder moved on 2026-12-11 to
`~/projects/workos/00-brain/roles/chief-of-staff/issues/`. The older HQ path in
the Telegram row is a symlink. The alert-watch dispatcher uses the WorkOS path
directly. It reads open fixes for each prompt and keeps the existing issue
writer for handoffs and expired asks.

## Backups

- `restic-offsite` ([offsite-backup](../offsite-backup/README.md)): daily 03:30 to
  Backblaze B2, 30 daily + 6 monthly, each run verified by a test restore.
  Last checked success: 2026-11-26 (finished 05:25).
- The upload keeps a metadata cache of about 0.5 GB in
  `~/.local/state/restic-offsite/backup-cache` (disposable; see the README's Backup cache).
- Covers `/home/dev` only. Not a whole-machine image: system files and anything
  outside the home folder (for example `/opt`, `/var/lib`) need rebuilding first.

## Updates

- **Before any VM stop or restart, follow [vm-restart-runbook.md](vm-restart-runbook.md).**

- VM: Ubuntu packages through apt. **Run mutating apt commands inside tmux** (or
  detached): a network-daemon restart once killed an apt run over SSH and left
  apt broken for 12 days (`~/.config/zsh/apt-tmux-guard.zsh`).
- Kernel meta package is `linux-virtual`, so `linux-modules-extra` (zram) is not
  installed. zswap is built in.
- Mac mini: Homebrew (Lima, tools). To stop the VM from a script, check
  `limactl list --format '{{.Status}}' vps` instead of the exit code of `limactl stop`:
  on 2026-11-26 it exited with an error after the VM had stopped, the script quit,
  and the VM stayed off for about 12 hours. The fixed script is
  `~/restart-2026-11-26.sh` on the mini. Its exit trap starts the VM again after an
  error, but not if the script is killed or the Mac crashes.
  `limactl stop` still gives up after about 3 minutes, because the guest shutdown
  stalls (the journal stops mid-shutdown). The script runs `sync` in the guest first,
  so nothing is lost; the cause of the stall is not known yet.
- Lima 2.3.0 since 2026-11-27. Disk copy (APFS clone) from before the 14 GiB change:
  `~/lima-snapshots/vps-disk-2026-11-27` on the mini. Delete it after about two
  weeks (it grows as the VM disk changes).
- macOS Tahoe 26.7.3 is still to install (needs the Mac password). Automatic macOS installs are off; install
  minor macOS updates on purpose. A Mac restart restarts the VM (auto-login, then
  the LaunchAgent starts it).
- Claude Code, Codex and T3 do not update themselves; T3 shows update checks.

## Decisions

- **Home power and internet are accepted limits** (Rex, 2026-11-27). No second server
  elsewhere unless income starts to depend on uninterrupted uptime.
- **Power:** the house has a whole-house backup battery. The Mac mini is also on an
  Eaton 5E UPS, connected by USB (`pmset -g batt` shows it; macOS shutdown-on-battery
  settings are off). The router has no UPS yet; Rex plans one.
- **Starlink is being installed** as a backup internet line; how it fits in is not
  decided yet.
- Watchers must not share the fate of what they watch: the Mac mini guards the VM, the
  VM watches the mini's guard, the MacBook checks both while open (design agreed
  2026-11-27, not built yet).

## Pending decisions (2026-11-26)

- OpenBot: dropped 2026-12-01. Rex chose the T3 Chief of Staff thread instead
  (see "How Rex works"). On-screen jobs on the MacBook would need a linked
  environment first; not set up.
- Restart window: after the current build posts its merge recommendation.
