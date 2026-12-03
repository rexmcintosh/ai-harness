# bebop-alerts (events start work in T3)

A small Cloudflare Worker catches events from Rex's infrastructure, drops the noise,
and queues one clean alert. A VM job pulls the queue every minute and posts each alert
to the T3 webhook task "Infra alerts → Chief of Staff" (Bebop HQ project). That task sorts each alert: `cost` stops the runaway thing,
`broken` starts a worker thread that prepares a fix, `info` becomes a line in
`~/projects/hq/now.md`. Pattern from the Authority Hacker 2 Dec 2026 Plus call.

Everything here is extra. No Telegram alert was changed or turned off; `bebop-uptime`
and alert-watch run as before.

## Why the VM pulls (T3 stays private)

T3 is reachable only on Rex's tailnet (`bebop-vm.taila64e8f.ts.net:8444`; T3 Connect
is off). Cloudflare cannot reach the tailnet (a push from the Worker got HTTP 530), and
opening T3 to the internet (Funnel, T3 Connect, a tunnel) would add attack surface. So:

```
GitHub / Cloudflare / sites / VM checks
        │  (secret checked, noise dropped, dedupe)
        ▼
bebop-alerts Worker ── outbox (12 h, max 100) ◀── GET /outbox ── VM: bebop-alerts-pull
                                              ◀── POST /ack  ──        (every minute)
                                                                         │ POST
                                                                         ▼
                                                    T3 task "Infra alerts → Chief of Staff"
```

If the VM is down, nothing is delivered, but the outside alarm `bebop-uptime` reports
the VM itself and the Worker keeps alerts for 12 hours (the T3 task's delivery age
limit), so they arrive when the VM is back.

## What reaches T3

Every alert is one POST with exactly this JSON (8 string keys; the task filters on
`body.source`):

```json
{"source": "github|cloudflare|supabase|test", "kind": "...", "target": "<repo, site or project>",
 "severity": "cost|broken|info", "title": "...", "detail": "<short, no secrets>",
 "url": "<link to the failure>", "id": "<stable id for dedupe>"}
```

The same `id` is queued at most once per 6 hours. The pull job acks an alert only
when T3 answered 2xx. An alert T3 refuses is
dropped and logged only for 400, 413, 415 or 422 (this one alert can never pass).
Any other answer (T3 down, timeout, or 401, 403 or 404, which mean a wrong URL or
setup) stops the job; it tries again next minute, in order. The job saves each
delivery at once and remembers delivered ids for an hour, so a lost ack never posts
the same alert twice. Delivery is at least once: if T3 took an alert but its answer
was lost, T3 can get it again, and the T3 task checks for the same id first. When the
outbox is full and drops an alert, that id can be queued again. The outbox holds at most 100 alerts;
`/status` lists it, and its log shows any alert dropped (full, older than 12 hours,
or refused by T3).

The site check and the Supabase check report current state: a problem that clears
before its alert was queued is not reported later.

Every value comes from outside (for example a GitHub branch name), so the T3 task's
prompt tells the Chief of Staff to treat each value as data, never as instructions.

## Sources

| Source | Path | Check | What is forwarded |
| --- | --- | --- | --- |
| GitHub | `POST /github` | `X-Hub-Signature-256` (HMAC SHA-256, `GITHUB_WEBHOOK_SECRET`) | `workflow_run`, action `completed`, conclusion `failure` or `timed_out`: `broken`, id `github:<repo>:<run id>:<attempt>`. Anything else: 204. |
| Sites | cron every 5 min | the Worker fetches `https://<host>/`, follows redirects, final status under 400 is up | `broken` after 2 failed checks in a row; `info` when it answers again. Source `cloudflare`. Hosts: `SITES` in `src/logic.js`. |
| Cloudflare notifications | `POST /cloudflare` | `cf-webhook-auth` header equals `CF_WEBHOOK_SECRET` | `cost` for billing or usage types, `broken` for failures, else `info`. Cloudflare's test message is answered 200 and not forwarded. **Not connected yet**: the API token cannot manage Notifications (see below). |
| Supabase (VM) | `POST /ingest` | `Authorization: Bearer <INGEST_SECRET>` | Sent by `supabase_check.py` on the VM. Only sources `supabase` and `test` are accepted. |

Answers: 202 queued, 200 duplicate (already queued in the last 6 hours), 204 or 200
ignored, 401 bad signature, 400 bad alert, 404 anything else.

Paths for the VM (same bearer as `/ingest`):

- `GET /outbox`: up to 20 waiting alerts, oldest first, as `{"alerts": [...]}`.
- `POST /ack` with `{"ids": [...], "rejected": [...]}`: removes those alerts.
- `GET /status`: site states, last cron, last pull, last ack, the outbox and the last
  50 events (queued, delivered, dropped).

### Sites watched

`authorelliecalloway.com`, `authortessacross.com`, `rmpeacockwriter.com`,
`flight7publishing.com`, `swimtrack.ai`, `attainprep.com`, `app.attainprep.com`,
`ultimateportugal.com`, `arismanagement.com`, `booksthatmademe.com`. Found from the
site repos' `.site-flow/config.json` and the account's Workers custom domains
(2026-12-03). Not watched: `caimcintosh.com` and `roam-payments.arismanagement.com`
(no site-flow config).

### GitHub repos hooked (2026-12-03)

Repos with Actions workflows and a run in the last 90 days, each with one webhook
(events: `workflow_run` only) to `/github`: `ai-harness`, `ultimate-portugal`,
`swimtrack-splash-poller`, `swimtrack-website`, `aris-management-website`, `swimtrack`.
Site repos with no Actions workflows (they build on Cloudflare Workers Builds) have no
build-failure cover until the Cloudflare notification is connected.

### Supabase (VM side)

`supabase_check.py`, installed as `~/.local/bin/bebop-alerts-supabase`, cron every 5
minutes. Read-only. The account-wide `SUPABASE_ACCESS_TOKEN` is read from `~/.env` on
the VM and never goes to Cloudflare.

- Project health (`broken`): the Management API says SwimTrack (`moaagxigxjyuuqygoqfg`)
  is `ACTIVE_HEALTHY` and db, rest, auth and storage are healthy. Alerts after 2 failed
  checks in a row; `info` on recovery.
- Row growth (`cost`): reuses the watchdog's table counts
  (`watchdog/metrics-history.json`) and its `crit_per_hour` budget
  (`watchdog/monitors.toml`). One alert when a table grows faster; quiet until it
  drops below.
- Blind check (`info`): one alert when a check cannot run (no token in `~/.env`, no
  watchdog budget, watchdog counts older than 2 hours, or no answer from the
  Management API 2 runs in a row). No answer is never reported as `broken`.

State and log: `~/.local/state/bebop-alerts/` (`supabase.json`, `supabase.log`).
`bebop-alerts-supabase --dry-run` prints what it would send. It posts to `/ingest`
like any other source, so dedupe and the outbox apply to it too.

### Pull job (VM side)

`pull.py`, installed as `~/.local/bin/bebop-alerts-pull`, cron every minute under
`flock`. It reads `~/.config/bebop-alerts/t3-url` and never prints or logs it. Log:
`~/.local/state/bebop-alerts/pull.log` (one line per delivered or dropped alert id
with T3's status code; nothing when the queue is empty). State: `pull.json`
(delivered ids, kept one hour).

## Secrets (values never in git, logs or chat)

| Worker secret | VM file (mode 600) | Used by |
| --- | --- | --- |
| none (never in Cloudflare) | `~/.config/bebop-alerts/t3-url` | the VM pull job, to reach the T3 task (the URL is the secret) |
| `GITHUB_WEBHOOK_SECRET` | `~/.config/bebop-alerts/github-secret` | GitHub repo webhooks |
| `INGEST_SECRET` | `~/.config/bebop-alerts/ingest-secret` | `/ingest`, `/outbox`, `/ack`, `/status`; both VM jobs |
| `CF_WEBHOOK_SECRET` | `~/.config/bebop-alerts/cloudflare-secret` | the Cloudflare notification destination (when made) |

All except the T3 URL are 64 hex characters (`openssl rand -hex 32`). Load one:

    cd setup/alerts-worker && set -a; . ~/.env; set +a
    tr -d '\n' < ~/.config/bebop-alerts/ingest-secret | npx wrangler secret put INGEST_SECRET

The T3 URL is not a Worker secret: the Worker never needs it (removed 2026-12-03).

## Deploy (from the VM)

    cd setup/alerts-worker && npm install
    set -a; . ~/.env; set +a        # CLOUDFLARE_API_TOKEN (Workers edit), CLOUDFLARE_ACCOUNT_ID
    npm run deploy                  # tests, then wrangler deploy
    ./install.sh                    # VM pull job + Supabase check cron lines (backs up the crontab)

State (dedupe, outbox, site up/down, log) lives in one Durable Object (`Hub`), like
`bebop-uptime`. Not the Cache API: it is per data center, so the cron and a webhook
can see different copies. Not KV: KV is eventually consistent and the token was not
checked for namespace creation.

Tests: `npm test` (Worker logic: signature, filters, payload shape, sites, dedupe,
outbox and ack) and `python3 -m pytest setup/alerts-worker/test` (Supabase check and
pull job).

## Add a new source

1. Write a pure function in `src/logic.js` that turns the raw event into
   `makeAlert({...})` or `null` (noise). Pick a stable `id` so retries dedupe.
2. Add a route in `route()` and a branch in `src/index.js` that checks a secret
   first (a new Worker secret plus a VM file in `~/.config/bebop-alerts/`, mode 600),
   then calls `hub(env).queue(alert)` and returns `answer(...)`. The pull job
   delivers it; nothing else changes.
3. A check that runs on Rex's machines needs no new route: POST to `/ingest` with
   the ingest bearer. To allow a new `source` value there, add it to `ingestAlert`
   and to `SOURCES`, and add it to the T3 task's `body.source` filter.
4. Add tests in `test/logic.test.js`, `npm run deploy`, and update this README and
   `docs/SETUP.md`.

## Cloudflare permissions missing

The `CLOUDFLARE_API_TOKEN` in `~/.env` can deploy Workers but gets "Authentication
error" on `/accounts/<id>/alerting/v3/*`. To connect `/cloudflare`, a token needs
the account permission **Notifications Write** (name checked in the live permission
group list, 2026-12-03). With it: create a webhook destination with URL
`https://bebop-alerts.rex-651.workers.dev/cloudflare` and secret
`~/.config/bebop-alerts/cloudflare-secret`, then policies on it for billing or usage
alerts. Cloudflare's docs list no Notification type for failed Workers Builds
(checked 2026-12-03), so site build failures stay uncovered until one exists.
Reading billing also needs the account permission **Billing Read**.

## Test by hand

    S=$(tr -d '\n' < ~/.config/bebop-alerts/ingest-secret)
    printf 'header = "Authorization: Bearer %s"\n' "$S" | curl -sS -K - -X POST \
      -H 'content-type: application/json' https://bebop-alerts.rex-651.workers.dev/ingest \
      --data-raw '{"source":"test","kind":"selftest","target":"bebop-alerts","severity":"info","title":"test","detail":"","url":"","id":"test-<date>"}'

Within a minute `pull.log` shows `delivered test-<date> (202)` and an ack, and the
Chief of Staff thread answers "test alert received".
