#!/usr/bin/env python3
"""Pull job for bebop-alerts (runs on the VM from cron every minute).

T3 is reachable only on Rex's tailnet, which Cloudflare cannot reach. So the Worker
never pushes: it queues alerts, and this job fetches them (GET /outbox), posts each one
to the T3 webhook task "Infra alerts -> Chief of Staff", and confirms (POST /ack) only
the ones T3 took with a 2xx. If the VM is down, nothing is pulled; the outside alarm
`bebop-uptime` reports the VM itself, and the Worker keeps alerts for 12 hours.

The T3 URL (~/.config/bebop-alerts/t3-url) is a secret: never printed or logged.
Usage: bebop-alerts-pull
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HOME = Path.home()
BASE = "https://bebop-alerts.rex-651.workers.dev"
UA = "bebop-alerts-vm/1"  # Cloudflare refuses Python's default User-Agent (error 1010)
CONF = Path(os.environ.get("BEBOP_ALERTS_CONF", HOME / ".config/bebop-alerts"))
STATE_FILE = Path(os.environ.get("BEBOP_ALERTS_PULL_STATE", HOME / ".local/state/bebop-alerts/pull.json"))
# Remember delivered ids this long, so a lost ack (retried next minute) never re-posts.
# It must stay well under the Worker's 6-hour dedupe window: after that window the same
# id may be queued again as a new alert, and it must be posted then.
KEEP_S = 3600
# Only these T3 answers mean "this one alert can never pass". 401, 403 and 404 mean a
# wrong URL or setup: every alert would fail, so they are retried, never dropped.
REJECT = (400, 413, 415, 422)


def rejected(status) -> bool:
    return status in REJECT


def deliver(alerts: list, post, delivered: dict, now: int, save=None):
    """Post each alert once. Returns (ids to ack, ids rejected, log lines, delivered).
    `post(alert)` returns the HTTP status, or None for no answer. `save(delivered)` runs
    after each delivery, so a crash mid-batch cannot post an alert twice. Stops at the
    first alert T3 did not take for any other reason (down, timeout, wrong URL)."""
    done = {k: v for k, v in delivered.items() if now - v < KEEP_S}
    ids, bad, lines = [], [], []
    for a in alerts:
        aid = a.get("id") if isinstance(a, dict) else None
        if not isinstance(aid, str) or not aid:
            continue
        if aid in done:  # posted before, but the ack did not arrive
            ids.append(aid)
            continue
        status = post(a)
        if isinstance(status, int) and 200 <= status < 300:
            done[aid] = now
            if save:
                save(done)
            ids.append(aid)
            lines.append(f"delivered {aid} ({status})")
        elif rejected(status):
            bad.append(aid)
            lines.append(f"T3 refused {aid} ({status}); dropped")
        else:
            lines.append(f"T3 did not take {aid} ({status or 'no answer'}); retry next minute")
            break
    return ids, bad, lines, done


def request(url: str, secret: str | None = None, body=None, method="GET"):
    """(status, parsed JSON or None). Never raises; never includes the URL in errors."""
    headers = {"User-Agent": UA}
    if secret:
        headers["Authorization"] = f"Bearer {secret}"
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
            try:
                return r.status, json.loads(raw) if raw else None
            except ValueError:
                return r.status, None
    except urllib.error.HTTPError as e:
        return e.code, None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None, None


def load_state() -> dict:
    try:
        d = json.loads(STATE_FILE.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    os.replace(tmp, STATE_FILE)


def main() -> int:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        secret = (CONF / "ingest-secret").read_text().strip()
        t3_url = (CONF / "t3-url").read_text().strip()
    except OSError as e:
        print(f"{stamp} bebop-alerts-pull: missing {Path(e.filename).name} in {CONF}", file=sys.stderr)
        return 1
    if not secret or not t3_url:
        print(f"{stamp} bebop-alerts-pull: empty secret or T3 URL file", file=sys.stderr)
        return 1

    status, body = request(f"{BASE}/outbox", secret)
    if status != 200 or not isinstance(body, dict) or not isinstance(body.get("alerts"), list):
        print(f"{stamp} bebop-alerts-pull: GET /outbox failed ({status or 'no answer'})", file=sys.stderr)
        return 1
    alerts = body["alerts"]
    if not alerts:
        return 0

    state = load_state()
    now = int(time.time())
    def save(done: dict) -> None:
        state["delivered"] = done
        save_state(state)

    ids, bad, lines, delivered = deliver(
        alerts, lambda a: request(t3_url, body=a, method="POST")[0], state.get("delivered", {}), now, save)
    save(delivered)  # before the ack: a lost ack must not post again
    for line in lines:
        print(f"{stamp} {line}")
    if ids or bad:
        s, _ = request(f"{BASE}/ack", secret, {"ids": ids, "rejected": bad}, "POST")
        print(f"{stamp} ack {len(ids)} delivered, {len(bad)} dropped: {s or 'no answer'}")
        if s != 200:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
