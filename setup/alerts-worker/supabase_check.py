#!/usr/bin/env python3
"""Supabase check for bebop-alerts (runs on the VM from cron every 5 minutes).

Two read-only checks on the SwimTrack/MeetTrack Supabase project. A problem goes to
the bebop-alerts Worker (POST /ingest, bearer secret), which forwards it to the T3
Chief of Staff. The account-wide SUPABASE_ACCESS_TOKEN stays on this VM; the Worker
never sees it. This sends nothing to Telegram and changes no other job.

1. Project health (severity broken): the Management API says the project is
   ACTIVE_HEALTHY and db, rest, auth and storage are healthy. Alerts after 2 failed
   checks in a row (10 minutes); one info alert when it recovers.
2. Row growth (severity cost): reuses the watchdog's own table counts
   (watchdog/metrics-history.json, every 30 min) and its crit budget
   (watchdog/monitors.toml [supabase] crit_per_hour). One alert when a table grows
   faster than the budget; quiet until it drops below again.

3. Blind check (severity info): one alert when a check cannot run (no token, no
   watchdog budget, watchdog counts older than 2 hours, or 2 runs in a row with no
   answer from the Management API), so silence never means
   "all well" by accident.

An alert counts as sent only when the Worker took it; otherwise the next run retries.
Usage: bebop-alerts-supabase [--dry-run]
"""
from __future__ import annotations

import json
import os
import sys
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

HOME = Path.home()
PROJECT_REF = "moaagxigxjyuuqygoqfg"
PROJECT_NAME = "SwimTrack (MeetTrack)"
SERVICES = ("db", "rest", "auth", "storage")
FAILS_TO_ALERT = 2
INGEST_URL = "https://bebop-alerts.rex-651.workers.dev/ingest"
UA = "bebop-alerts-vm/1"  # Cloudflare refuses Python's default User-Agent (error 1010)
DASHBOARD = f"https://supabase.com/dashboard/project/{PROJECT_REF}"
STALE_S = 2 * 3600  # the watchdog writes its counts every 30 minutes

ENV_FILE = Path(os.environ.get("BEBOP_ALERTS_ENV", HOME / ".env"))
SECRET_FILE = Path(os.environ.get("BEBOP_ALERTS_INGEST_SECRET", HOME / ".config/bebop-alerts/ingest-secret"))
STATE_FILE = Path(os.environ.get("BEBOP_ALERTS_STATE", HOME / ".local/state/bebop-alerts/supabase.json"))
WATCHDOG = Path(os.environ.get("BEBOP_ALERTS_WATCHDOG", HOME / "projects/ai-harness/watchdog"))


# --- pure logic (tested) ------------------------------------------------------

def api_answered(project, services) -> bool:
    """True when the Management API gave a usable answer. No answer (expired token,
    API outage, no network) is a blind spot (info), never a 'broken' project."""
    if not isinstance(project, dict):
        return False
    return project.get("status") != "ACTIVE_HEALTHY" or isinstance(services, list)


def health_problem(project: dict | None, services: list | None) -> str | None:
    """None when healthy, else a short reason. Never includes a token."""
    if project is None:
        return "Management API did not answer for the project"
    status = project.get("status")
    if status != "ACTIVE_HEALTHY":
        return f"project status is {status}"
    if services is None:
        return "Management API did not answer the health check"
    bad = [s.get("name", "?") for s in services if not s.get("healthy")]
    missing = [n for n in SERVICES if n not in {s.get("name") for s in services}]
    if bad or missing:
        return "unhealthy: " + ", ".join(bad + [f"{m} (no answer)" for m in missing])
    return None


def health_step(state: dict, problem: str | None, now: int) -> tuple[dict, dict | None, str | None]:
    """Returns (new state, alert or None, the 'announced' value to set if it is sent)."""
    s = {"fails": 0, "announced": "up", "since": 0, **state}
    if problem is None:
        s["fails"] = 0
        if s["announced"] == "down":
            return s, alert("project_recovered", "info", f"Supabase {PROJECT_NAME} is healthy again",
                            f"healthy again; it was unhealthy since {iso(s['since'])}",
                            f"supabase:{PROJECT_REF}:up:{s['since']}"), "up"
        s["since"] = 0
        return s, None, None
    s["fails"] += 1
    if s["fails"] == 1:
        s["since"] = now
    s["problem"] = problem
    if s["fails"] >= FAILS_TO_ALERT and s["announced"] != "down":
        return s, alert("project_unhealthy", "broken", f"Supabase {PROJECT_NAME} is unhealthy",
                        f"{problem} ({s['fails']} checks in a row)",
                        f"supabase:{PROJECT_REF}:down:{s['since']}"), "down"
    return s, None, None


def growth_step(state: dict, metrics: dict, crit_per_hour: int, tables: list[str],
                now: int | None = None) -> tuple[dict, list[tuple[str, dict]]]:
    """Compare the watchdog's newest counts with the last ones seen here.
    Returns (new state, [(table, alert)]). A table alerts once until it drops below."""
    s = {k: dict(v) for k, v in state.items()}
    out = []
    for table in tables:
        cur = metrics.get(f"sb:{table}") or {}
        value, ts = cur.get("value"), cur.get("ts")
        if not isinstance(value, int) or not isinstance(ts, int):
            continue
        t = s.setdefault(table, {"announced": False})
        prev_v, prev_ts = t.get("value"), t.get("ts")
        if prev_ts != ts:  # a new reading: work out the rate
            t["value"], t["ts"] = value, ts
            if not isinstance(prev_v, int) or not isinstance(prev_ts, int) or ts <= prev_ts or value < prev_v:
                t["per_hour"] = None  # first reading or a reset: no trustworthy rate
                continue
            t["per_hour"] = int((value - prev_v) / (ts - prev_ts) * 3600)
        per_hour = t.get("per_hour")
        if not isinstance(per_hour, int) or (now is not None and now - ts > STALE_S):
            continue  # no rate, or the watchdog count is stale: the blind check reports it
        if per_hour >= crit_per_hour:  # also retries an alert the Worker did not take
            if not t.get("announced"):
                out.append((table, alert(
                    "row_growth", "cost", f"Supabase table {table} is growing fast",
                    f"{table}: +{per_hour} rows/hour (budget {crit_per_hour}); "
                    "a runaway writer can run up the Supabase bill",
                    f"supabase:{PROJECT_REF}:rows:{table}:{ts}")))
        else:
            t["announced"] = False
    return s, out


def blind_reason(token: str, cfg: dict, metrics: dict, now: int, api_blind: bool = False) -> str | None:
    """Why a check cannot run, or None."""
    reasons = []
    if api_blind:
        reasons.append("the Supabase Management API did not answer (expired token or API "
                       "outage), so project health is unknown")
    if not token:
        reasons.append("SUPABASE_ACCESS_TOKEN is not in ~/.env, so project health is not checked")
    if not (cfg.get("crit_per_hour") and cfg.get("tables")):
        reasons.append("watchdog/monitors.toml has no [supabase] budget, so row growth is not checked")
    else:
        for t in cfg["tables"]:
            ts = (metrics.get(f"sb:{t}") or {}).get("ts")
            if not isinstance(ts, int):
                reasons.append(f"watchdog/metrics-history.json has no count for {t}")
            elif now - ts > STALE_S:
                reasons.append(f"the watchdog count for {t} is {(now - ts) // 60} min old")
    return "; ".join(reasons) or None


def blind_step(state: dict, reason: str | None, now: int) -> tuple[dict, dict | None]:
    """One info alert per blind spell; the caller sets announced when it is sent."""
    if reason is None:
        return {}, None
    s = {"announced": False, "since": now, **state, "reason": reason}
    if s["announced"]:
        return s, None
    return s, alert("check_blind", "info", "Supabase alert check cannot see everything",
                    reason, f"supabase:{PROJECT_REF}:blind:{s['since']}")


def alert(kind: str, severity: str, title: str, detail: str, id_: str) -> dict:
    return {"source": "supabase", "kind": kind, "target": PROJECT_NAME, "severity": severity,
            "title": title, "detail": detail, "url": DASHBOARD, "id": id_}


def iso(ts: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ts)) if ts else "?"


def read_env_key(path: Path, name: str) -> str:
    """One key from a KEY=value file, without loading the rest into the environment."""
    try:
        for line in path.read_text().splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[7:].lstrip()
            if line.startswith(name + "="):
                return line[len(name) + 1:].strip().strip("'\"")
    except OSError:
        pass
    return ""


# --- I/O --------------------------------------------------------------------

def mgmt_get(path: str, token: str):
    req = urllib.request.Request(f"https://api.supabase.com/v1{path}",
                                 headers={"Authorization": f"Bearer {token}", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None


def post(alert_: dict, secret: str) -> str:
    """'sent', 'duplicate', or a short failure reason. Never prints the secret."""
    req = urllib.request.Request(INGEST_URL, data=json.dumps(alert_).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {secret}", "User-Agent": UA,
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return "duplicate" if r.status == 200 else "sent"
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code}"
    except (urllib.error.URLError, TimeoutError, OSError):
        return "no answer"


def load_json(path: Path) -> dict:
    try:
        d = json.loads(path.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    os.replace(tmp, STATE_FILE)


def main(argv: list[str]) -> int:
    dry = "--dry-run" in argv
    now = int(time.time())
    state = load_json(STATE_FILE)
    secret = SECRET_FILE.read_text().strip() if SECRET_FILE.exists() else ""
    if not secret and not dry:
        print(f"bebop-alerts-supabase: no {SECRET_FILE}", file=sys.stderr)
        return 1

    def send(a: dict) -> bool:
        if dry:
            print("would send:", json.dumps(a))
            return False
        r = post(a, secret)
        print(f"{iso(now)} {a['id']} {a['severity']}: {r}")
        return r in ("sent", "duplicate")

    token = read_env_key(ENV_FILE, "SUPABASE_ACCESS_TOKEN")
    if token:
        project = mgmt_get(f"/projects/{PROJECT_REF}", token)
        services = None
        if project is not None:
            q = "&".join(f"services={s}" for s in SERVICES)
            services = mgmt_get(f"/projects/{PROJECT_REF}/health?{q}", token)
            if not isinstance(services, list):
                services = None
    api_blind = False
    if token:
        if not api_answered(project, services):
            # Health state left as it was; blind only after 2 runs in a row with no answer.
            state["apiFails"] = state.get("apiFails", 0) + 1
            api_blind = state["apiFails"] >= FAILS_TO_ALERT
        else:
            state["apiFails"] = 0
            problem = health_problem(project, services)
            h, a, to = health_step(state.get("health", {}), problem, now)
            if a and send(a):
                h["announced"] = to
                if to == "up":
                    h["since"] = 0
            state["health"] = h
    else:
        print("bebop-alerts-supabase: SUPABASE_ACCESS_TOKEN not in ~/.env; health check skipped",
              file=sys.stderr)

    try:
        cfg = tomllib.loads((WATCHDOG / "monitors.toml").read_text()).get("supabase", {})
    except (OSError, tomllib.TOMLDecodeError):
        cfg = {}
    metrics = load_json(WATCHDOG / "metrics-history.json")
    if cfg.get("crit_per_hour") and cfg.get("tables"):
        g, alerts = growth_step(state.get("growth", {}), metrics,
                                int(cfg["crit_per_hour"]), list(cfg["tables"]), now)
        for table, a in alerts:
            if send(a):
                g[table]["announced"] = True
        state["growth"] = g

    b, a = blind_step(state.get("blind", {}), blind_reason(token, cfg, metrics, now, api_blind), now)
    if a and send(a):
        b["announced"] = True
    state["blind"] = b

    state["lastRun"] = now
    if not dry:
        save_state(state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
