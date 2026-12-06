"""MeetTrack "expected but missing" monitor: the I/O around the pure model.

    python3 -m watchdog.expect_run              # one run: evaluate, alert, investigate
    python3 -m watchdog.expect_run --dry-run    # read-only: print what it would send
    python3 -m watchdog.expect_run --narrate F  # (spawned) AI narrative for one file

Started by watchdog/run-expect.sh from cron every 5 minutes. One run:

1. reads a ``Snapshot``: a tiny database probe with a short timeout, then (only
   if that answered) the Portugal slice of meet_registry, the matching meets
   rows, per-event counts and today's result count for live meets only, the
   process list. No full-table counts.
2. evaluates expectations (watchdog/expectations.py) and the alert policy
   (watchdog/expect_alerts.py).
3. for each NEW alert (at most ``max_investigations``) runs the deterministic
   investigation and writes it under logs/investigations/.
4. sends one direct Telegram message through bin/tg-send (no model involved).
5. saves state, releases the run lock, and only then may spawn the optional AI
   narrative as a detached, time-capped child that never holds the run lock.

Nothing here writes to the database.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import tomllib

from .expectations import (Snapshot, _thin, evaluate, hm_day, in_racing_window, iso_epoch,
                           is_splash, make_config, meet_zone, meets_id, valid_sid,
                           writer_lines, _zone)
from . import alertwatch_read
from .expect_alerts import POLICY_DEFAULTS, notice_keys, notice_meets, plan, render, render_short
from .expect_investigate import Probes, investigate, write_investigation

BASE = Path(os.environ.get("WATCHDOG_BASE", "/home/dev/projects/ai-harness"))
# One destination for every alert; run-expect.sh reads the same variable.
CHAT_ID = os.environ.get("WATCHDOG_CHAT_ID", "7735693897")
SPLASH_LOGS = Path(os.environ.get("WATCHDOG_SPLASH_LOGS", "/home/dev/projects/splash_poller/logs"))
LIVE_PAGE = "https://live.swimrankings.net/{sid}/"

RUN_DEFAULTS = {
    "enabled": True,
    "db_timeout_s": 8,
    "read_timeout_s": 15,
    "max_investigations": 3,
    "investigation_budget_s": 40,
    "ai_narrative": False,
    "ai_timeout_s": 300,
    "ai_model": "haiku",
    "send_timeout_s": 60,
}

_REGISTRY_COLS = ("sr_meet_id,name,city,nation,start_date,end_date,feed_type,ingest_status,"
                  "last_ingest_at,updated_at,events_published,events_with_results,"
                  "last_tick_errors,coverage_at,entries_requested_at,entries_ingested_at,"
                  "dispatch_paused,listed,meet_url")


# ---------------------------------------------------------------------------
# config / state
# ---------------------------------------------------------------------------

def load_config(path: Path | None = None) -> tuple[dict, dict]:
    """(model config, raw [expect] table incl. runner and policy keys)."""
    path = path or BASE / "watchdog" / "monitors.toml"
    try:
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        raw = {}
    table = dict(raw.get("expect") or {})
    run_cfg = {**RUN_DEFAULTS, **POLICY_DEFAULTS, **table}
    sb = raw.get("supabase") or {}
    run_cfg.setdefault("url", sb.get("url", ""))
    run_cfg.setdefault("key_env", sb.get("key_env", "SUPABASE_SERVICE_ROLE_KEY"))
    model_keys = {k: v for k, v in table.items() if k not in RUN_DEFAULTS and k not in POLICY_DEFAULTS}
    return make_config(model_keys), run_cfg


def load_json(path: Path) -> dict:
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}


def save_json(path: Path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w") as fh:
        fh.write(json.dumps(data, indent=2, default=str) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(path)


# ---------------------------------------------------------------------------
# reading the world (read-only)
# ---------------------------------------------------------------------------

class Rest:
    """Minimal read-only PostgREST client. Every call has a timeout and returns
    (data, error_text); it never raises."""

    def __init__(self, url: str, key: str, session=None):
        self.url, self.key = url.rstrip("/"), key
        self.session = session

    def _http(self):
        if self.session is None:
            import requests
            self.session = requests.Session()
        return self.session

    def get(self, path: str, timeout: float, count: bool = False):
        headers = {"apikey": self.key, "Authorization": f"Bearer {self.key}"}
        if count:
            headers.update({"Prefer": "count=exact", "Range": "0-0"})
        try:
            r = self._http().get(f"{self.url}/rest/v1/{path}", headers=headers, timeout=timeout)
        except Exception as exc:                 # noqa: BLE001
            return None, f"{type(exc).__name__}"
        if r.status_code >= 400:
            return None, f"HTTP {r.status_code} {r.text[:120]}"
        if count:
            rng = r.headers.get("Content-Range", "")
            total = rng.rsplit("/", 1)[-1] if "/" in rng else ""
            return (int(total) if total.isdigit() else None), None
        try:
            return r.json(), None
        except ValueError:
            return None, "unreadable JSON"


def _utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ps() -> str:
    try:
        return subprocess.run(["ps", "-eo", "pid,etime,args"], capture_output=True, text=True,
                              timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def processes_by_meet(ps_text: str, ids, urls=None) -> dict:
    urls = urls or {}
    return {sid: writer_lines(ps_text, sid, meet_url=urls.get(sid)) for sid in ids}


def build_snapshot(now: float, cfg: dict, run_cfg: dict, rest: Rest, ps=_ps) -> Snapshot:
    t0 = time.monotonic()
    _, err = rest.get("meet_registry?select=sr_meet_id&limit=1", timeout=run_cfg["db_timeout_s"])
    latency = time.monotonic() - t0
    if err is not None:
        return Snapshot(now=now, db_ok=False, db_latency_s=latency, db_error=err)
    snap = Snapshot(now=now, db_ok=True, db_latency_s=latency)
    tz = _zone("Europe/Lisbon")
    today = datetime.fromtimestamp(now, tz=tz).date()
    nations = ",".join(cfg["nations"])
    lo = (today - timedelta(days=1)).isoformat()
    hi = (today + timedelta(days=2)).isoformat()
    rows, err = rest.get(f"meet_registry?select={_REGISTRY_COLS}&nation=in.({nations})"
                         f"&end_date=gte.{lo}&start_date=lte.{hi}&order=start_date",
                         timeout=run_cfg["read_timeout_s"])
    if rows is None:
        snap.registry_error = err
        return snap
    snap.registry = rows
    _read_seeded_start_lists(snap, rows, cfg, run_cfg["read_timeout_s"], rest)
    live = []
    for r in rows:
        if not valid_sid(r.get("sr_meet_id")):
            continue                     # evaluate() reports it; never used in a URL or path
        mtz = meet_zone(cfg, r.get("nation"))
        day = datetime.fromtimestamp(now, tz=mtz).date().isoformat()
        if (r.get("start_date") or "") <= day <= (r.get("end_date") or r.get("start_date") or ""):
            if r.get("feed_type") in ("pdf", "fragment", "lenex"):
                live.append((str(r["sr_meet_id"]), mtz, day))
    t_read = run_cfg["read_timeout_s"]

    def failed(sid, what, err):
        snap.read_errors.setdefault(sid, []).append(f"{what}: {err}")

    if live:
        ids = ",".join(meets_id(sid) for sid, _, _ in live)
        meets, err = rest.get(f"meets?select=id,live_rankings_id,status,start_date,end_date,nation"
                              f"&live_rankings_id=in.({ids})", timeout=t_read)
        if meets is None:
            for sid, _, _ in live:
                failed(sid, "meets", err)
        by_lr = {m.get("live_rankings_id"): m for m in (meets or [])}
        for sid, mtz, day in live:
            m = by_lr.get(meets_id(sid))
            if not m:
                continue                 # no meets row yet: nothing seeded, nothing written
            if not _PLAIN_ID.fullmatch(str(m.get("id"))):
                failed(sid, "meets", "meet id is not a plain id")   # it goes into filters
                continue
            snap.meets[sid] = m
            # due: the start-list heats past their slot + heat_due_min (a heat
            # with no slot counts as due), what a thin judgment counts against;
            # last_due: the newest of them with a slot, from the same read.
            due_by = _utc(now - int(cfg["heat_due_min"]) * 60)
            evs, err = rest.get(f"events?select=id,event_number,session_number,day_time,relay_count,"
                                f"results(count),heats(count),due:heats(count),"
                                f"last_due:heats(scheduled_at)"
                                f"&due.or=(scheduled_at.is.null,scheduled_at.lte.{due_by})"
                                f"&last_due.scheduled_at=lte.{due_by}"
                                f"&last_due.order=scheduled_at.desc&last_due.limit=1"
                                f"&meet_id=eq.{m['id']}&order=event_number",
                                timeout=t_read)
            if evs is None:
                failed(sid, "events", err)
            snap.events[sid] = [_event(e) for e in (evs or [])]
            midnight = datetime.fromisoformat(day).replace(tzinfo=mtz).timestamp()
            n, err = rest.get(f"results?select=id&meet_id=eq.{m['id']}&created_at=gte.{_utc(midnight)}",
                              timeout=t_read, count=True)
            if n is None:
                failed(sid, "results today", err or "no count")
            snap.results_today[sid] = n or 0
            thin = _thin(snap.events[sid], cfg)        # one per event number
            usable = [g for g in thin
                      if g["ids"] and all(_PLAIN_ID.fullmatch(str(i)) for i in g["ids"])]
            if len(usable) < len(thin):
                snap.thin_skipped[sid] = len(thin) - len(usable)
            if usable:
                ids_in = ",".join(str(i) for g in usable for i in g["ids"])
                newest, _ = rest.get(f"results?select=created_at&event_id=in.({ids_in})"
                                     f"&order=created_at.desc&limit=1", timeout=t_read)
                if newest:               # optional refinement: a failure only costs precision
                    snap.thin_last_write[sid] = iso_epoch(newest[0].get("created_at"))
                    snap.thin_refined[sid] = {g["key"] for g in usable}
        urls = {str(r.get("sr_meet_id")): r.get("meet_url") for r in rows if r.get("meet_url")}
        snap.processes = processes_by_meet(ps(), [sid for sid, _, _ in live], urls)
    cutoff = (today - timedelta(days=int(cfg["stale_active_days"]))).isoformat()
    stale, _ = rest.get(f"meets?select=live_rankings_id,name,nation,end_date&status=eq.ACTIVE"
                        f"&end_date=lt.{cutoff}&order=end_date", timeout=run_cfg["read_timeout_s"])
    snap.stale_active = stale or []
    return snap


def _read_seeded_start_lists(snap: Snapshot, rows: list, cfg: dict, timeout, rest: Rest) -> None:
    """Count start-list rows (heats) for meets whose registry row has no
    entries_ingested_at, so a start list the live writer seeded is not reported
    missing. One read for all of them; on a failure those checks are not judged."""
    open_ = [str(r["sr_meet_id"]) for r in rows
             if valid_sid(r.get("sr_meet_id")) and r.get("start_date")
             and r.get("entries_ingested_at") is None
             and r.get("ingest_status") not in ("finished", "unsupported", "failed")
             and (r.get("entries_requested_at") is not None or cfg["startlist_scope"] == "all")]
    if not open_:
        return
    for i in range(0, len(open_), _SEEDED_CHUNK):
        chunk = open_[i:i + _SEEDED_CHUNK]
        ids = ",".join(meets_id(sid) for sid in chunk)
        meets, err = rest.get(f"meets?select=live_rankings_id,events(heats(count))"
                              f"&live_rankings_id=in.({ids})", timeout=timeout)
        if not isinstance(meets, list):
            # Only the start-list check is affected (not read_errors, which would
            # stop the results checks for a live meet). Stop at the first failure:
            # one timeout at most, not one per chunk.
            for sid in open_[i:]:
                snap.startlist_unread[sid] = err or "no reply"
            return
        by_lr = {m.get("live_rankings_id"): m for m in meets if isinstance(m, dict)}
        for sid in chunk:
            m = by_lr.get(meets_id(sid))
            if m:          # no meets row yet: no rows seeded, the check judges as before
                snap.startlist_heats[sid] = sum(_count(e.get("heats"))
                                                for e in (m.get("events") or [])
                                                if isinstance(e, dict))


_SEEDED_CHUNK = 20


def _count(v) -> int:
    """An embedded `heats(count)`: PostgREST gives one {"count": n}; any others add up."""
    total = 0
    for c in (v if isinstance(v, list) else []):
        try:
            total += int(c.get("count") or 0) if isinstance(c, dict) else 0
        except (TypeError, ValueError):
            pass
    return total


# Meet and event ids go into PostgREST filters: plain ids only. Both columns
# are text NOT NULL filled by splash_poller db.gen_id() (str(uuid.uuid4())):
# this accepts every such id and none of the filter metacharacters (, . ( ) & = * : space).
_PLAIN_ID = re.compile(r"[A-Za-z0-9-]{1,64}")


def _event(e: dict) -> dict:
    def n(v):
        if isinstance(v, list) and v:
            return int(v[0].get("count") or 0)
        return 0
    return {"event_number": e.get("event_number"), "session_number": e.get("session_number"),
            "id": e.get("id"),
            "day_time": e.get("day_time"), "relay_count": e.get("relay_count") or 1,
            "results": n(e.get("results")), "entries": n(e.get("heats")),
            "entries_due": n(e.get("due")) if "due" in e else None,
            **({"due_slot": _newest_slot(e["last_due"])} if "last_due" in e else {})}


def _newest_slot(rows) -> float | None:
    """The newest due heat's slot (epoch); None when no due heat has one."""
    if isinstance(rows, list) and rows:
        return iso_epoch(rows[0].get("scheduled_at"))
    return None


def real_probes(urls=None) -> Probes:
    """`urls` maps a registry key to its meet_url, for meets on another
    SPLASH host (their page is their own folder, not live.swimrankings.net)."""
    urls = urls or {}

    def tail(sid: str):
        if not valid_sid(sid):
            raise ValueError(f"not a meet id: {sid!r}")
        p = (SPLASH_LOGS / f"poller-{sid}.log").resolve()
        if not p.is_relative_to(SPLASH_LOGS.resolve()):
            raise ValueError("log path outside the splash_poller logs")
        try:
            with p.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 65536))
                return fh.read().decode("utf-8", "replace")
        except OSError:
            return None

    def sup():
        p = SPLASH_LOGS / "supervise.cron.log"
        try:
            return p.read_text(errors="replace")[-32768:]
        except OSError:
            return None

    def page(sid: str):
        if not valid_sid(sid):
            raise ValueError(f"not a meet id: {sid!r}")
        splash = is_splash(sid)
        url = urls.get(sid) if splash else LIVE_PAGE.format(sid=sid)
        if not url or not url.startswith(("http://", "https://")):
            raise ValueError(f"no results page known for {sid!r}")
        if splash:
            from urllib.parse import urlparse
            p = urlparse(url)
            if p.username or p.password or p.port:
                raise ValueError(f"refused {sid!r}: its meet_url carries credentials or a port")
        import requests
        r = requests.get(url, timeout=10, allow_redirects=not splash,
                         headers={"User-Agent": "Mozilla/5.0 (MeetTrack monitor)"})
        r.raise_for_status()
        return r.text

    return Probes(ps=_ps, read_log_tail=tail, fetch_page=page, supervise_tail=sup)


# ---------------------------------------------------------------------------
# what alert-watch already holds (read-only; fails open)
# ---------------------------------------------------------------------------

# Verdicts that mean alert-watch found the cause and either handed Rex a step
# (needs_rex), found nothing to fix (not_a_failure) or matched an earlier run
# (same_as_run). "fixed" and "live_step" never mute: if the alert is still
# open, the fix did not take.
MUTE_VERDICTS = ("needs_rex", "not_a_failure", "same_as_run")
_NOTICE_HEADS = re.compile(r"(?m)^\[(?:CRIT|WARN|OK|--)\] ")
DIAGNOSIS_MAX_AGE_S = 24 * 3600
ASK_RUN_MAX_AGE_S = 3 * 86400      # an ask lives at most 48 h (ask_max_age_s)


def alertwatch_covers(now: float, state=None) -> list:
    """(kind, registry key, day, since) for each meet alert alert-watch holds:
    - an open or approved ask about that meet: made by a run that answered that
      alert with needs_rex, and whose own words name the meet (its id or name),
      so one ask never covers another meet the same run looked at. Any day,
      until the ask closes, for an incident that opened before the ask;
    - a run that diagnosed that alert (MUTE_VERDICTS) in the last day, in a
      message about that one meet alert alone: that Lisbon day only, and only
      for an incident that opened before the run."""
    try:
        return _covers(now, state)
    except Exception:                    # noqa: BLE001 - damaged records never block an alert
        return []


def _covers(now: float, state) -> list:
    runs = alertwatch_read.recent_runs(now - ASK_RUN_MAX_AGE_S, state)
    asks = alertwatch_read.open_asks(state)
    tz = _zone("Europe/Lisbon")
    by_id = {r.run_id: r for r in runs}
    covers = []
    for ask in asks:
        made = ask.get("created_at")
        if isinstance(made, bool) or not isinstance(made, (int, float)) or made != made:
            continue                     # no time: cannot tell which incident it is about
        run_id = ask.get("run_id")
        run = by_id.get(run_id) if isinstance(run_id, str) else None
        words = " ".join(str(ask.get(k) or "") for k in ("about", "topic", "say", "step")).lower()
        for eid, text in (run.texts.items() if run else ()):
            if run.verdicts.get(eid) != "needs_rex":
                continue
            covers += [(kind, sid, None, float(made)) for kind, sid, name in notice_meets(text)
                       if re.search(rf"\b{re.escape(sid.lower())}\b", words)
                       or (name and re.search(rf"\b{re.escape(name.lower())}\b", words))]
    for run in runs:
        if run.ended_at < now - DIAGNOSIS_MAX_AGE_S:
            continue
        day = datetime.fromtimestamp(run.ended_at, tz=tz).date().isoformat()
        for eid, text in run.texts.items():
            meets = notice_keys(text)
            # A verdict is about the whole message: it covers a meet only when
            # the message held that one meet alert and no other line of any kind.
            if (run.verdicts.get(eid) in MUTE_VERDICTS and len(meets) == 1
                    and len(_NOTICE_HEADS.findall(text)) == 1):
                covers += [(kind, sid, day, run.ended_at) for kind, sid in meets]
    return covers


# ---------------------------------------------------------------------------
# sending
# ---------------------------------------------------------------------------

def tg_send(text: str, timeout: float = 60, capture: str | None = None) -> str:
    """Direct Telegram through bin/tg-send. 'accepted' | 'failed' | 'uncertain'.
    `capture`: the text alert-watch keeps instead of `text` (the full alert, when
    Rex gets the short one)."""
    sender = os.environ.get("WATCHDOG_TG_SEND", str(BASE / "bin" / "tg-send"))
    env = {**os.environ, "TG_SEND_RECEIPT_OUTPUT": "1"}
    env.pop("ALERT_CAPTURE_TEXT", None)
    if capture:
        env["ALERT_CAPTURE_TEXT"] = capture
    try:
        r = subprocess.run([sender, CHAT_ID, "-"], input=text, text=True, capture_output=True,
                           timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return "uncertain"
    except OSError:
        return "failed"
    if r.returncode == 0:
        return "accepted"
    return "uncertain" if r.returncode == 3 else "failed"


# ---------------------------------------------------------------------------
# one run
# ---------------------------------------------------------------------------

def run_once(now: float, cfg: dict, run_cfg: dict, state: dict, snap: Snapshot, *,
             probes: Probes, sender, inv_dir: Path, dry_run: bool = False,
             covers=()) -> dict:
    """Pure-ish core of a run, with every effect injected. Returns
    {"expectations", "notices", "text", "state", "delivery", "investigations"}.
    `covers`: what alert-watch already holds (alertwatch_covers)."""
    exps, mem = evaluate(snap, cfg, state.get("memory"))
    racing = in_racing_window(now, {**cfg})
    notices, alerts = plan(exps, state.get("alerts") or {}, now, run_cfg, racing, covers)
    by_id = {e.id: e for e in exps}
    written = []
    budget = int(run_cfg.get("max_investigations", 3))
    for n in notices:
        if n.kind != "new" or budget <= 0 or n.id not in by_id:
            continue
        budget -= 1
        try:
            inv = investigate(by_id[n.id], snap, probes,
                              budget_s=float(run_cfg.get("investigation_budget_s", 40)))
        except Exception as exc:                          # noqa: BLE001
            inv = {"summary": f"investigation failed: {type(exc).__name__}", "sections": [],
                   "facts": {}}
        n.investigation = {"summary": inv["summary"]}
        if not dry_run:
            try:
                path = write_investigation(inv_dir, by_id[n.id], inv, now)
                n.investigation["path"] = str(path)
                written.append(str(path))
            except OSError as exc:
                n.investigation["path"] = f"(not written: {exc})"
        else:
            n.investigation["sections"] = inv["sections"]
    text = render(notices, now) if notices else ""
    short = render_short(notices, now) if notices else ""
    delivery = "none"
    new_state = {"memory": mem, "alerts": alerts, "last_run": now}
    if notices and not dry_run:
        delivery = sender(short, text)
        if delivery == "failed":
            # Definitely not delivered: keep the old alert state so the next
            # run sends the same news again. Evaluator memory still advances.
            new_state["alerts"] = state.get("alerts") or {}
    new_state["last_delivery"] = {"at": now, "status": delivery, "notices": len(notices)} \
        if notices else (state.get("last_delivery") or {})
    return {"expectations": exps, "notices": notices, "text": text, "short": short, "state": new_state,
            "delivery": delivery, "investigations": written, "racing": racing}


def format_dry_run(result: dict, now: float) -> str:
    tz = _zone("Europe/Lisbon")
    stamp = datetime.fromtimestamp(now, tz=tz).strftime("%a %d %b %Y %H:%M Lisbon")
    lines = [f"MeetTrack expectations dry-run, {stamp} "
             f"(racing hours: {'yes' if result['racing'] else 'no'})", ""]
    rank = {"missed": 0, "unknown": 1, "pending": 2, "closed": 3, "met": 4, "n/a": 5}
    exps = sorted(result["expectations"],
                  key=lambda e: (e.severity == "info", rank.get(e.status, 9), e.meet or "", e.id))
    for e in exps:
        tag = (f"NOTE" if e.severity == "info" and e.status == "missed"
               else f"{e.status.upper()} {e.severity}" if e.status == "missed" else e.status)
        due = f" | due {hm_day(e.deadline, tz, now)}" if e.deadline else ""
        lines.append(f"[{tag}] {e.id}  {e.meet or ''}{due}")
        lines.append(f"    {e.evidence}")
    lines.append("")
    if result["notices"]:
        lines.append("WOULD SEND (direct Telegram):")
        lines.append(result["text"])
        for n in result["notices"]:
            if n.investigation and n.investigation.get("sections"):
                lines.append("")
                lines.append(f"--- investigation for {n.id} (dry-run: not written) ---")
                for title, body in n.investigation["sections"]:
                    lines.append(f"  {title}:")
                    lines.extend(f"    {ln}" for ln in body[:16])
    else:
        lines.append("WOULD SEND: nothing")
    return "\n".join(lines)


class RunLock:
    def __init__(self, path: Path):
        self.path, self.fh = path, None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "w")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            self.fh.close()
            self.fh = None
            return False

    def release(self) -> None:
        if self.fh:
            fcntl.flock(self.fh, fcntl.LOCK_UN)
            self.fh.close()
            self.fh = None


_SECRET_ENV = ("SUPABASE", "KEY", "TOKEN", "SECRET", "PASSWORD", "VAPID")


def spawn_narrative(path: str, run_cfg: dict, log_dir: Path, popen=subprocess.Popen) -> bool:
    """Detached, time-capped AI narrative. Called after the run lock is released;
    the child gets no secrets from this environment and holds no run lock."""
    env = {k: v for k, v in os.environ.items() if not any(s in k.upper() for s in _SECRET_ENV)}
    env["PYTHONPATH"] = str(BASE)
    cap = int(run_cfg.get("ai_timeout_s", 300)) + 60
    argv = ["timeout", "--kill-after=30", str(cap), sys.executable, "-m",
            "watchdog.expect_run", "--narrate", path]
    try:
        err = open(log_dir / "expect-narrative.err", "a")
        popen(argv, cwd=str(BASE), env=env, stdin=subprocess.DEVNULL, stdout=err, stderr=err,
              start_new_session=True, close_fds=True)
        return True
    except OSError:
        return False


def narrate(path: str, run_cfg: dict, log_dir: Path, *, runner=subprocess.run, sender=tg_send) -> int:
    """The optional second opinion: the Claude investigator reads the
    investigation file (and splash_poller logs) and writes a short diagnosis,
    appended to the file and sent as a follow-up. Best effort; never retried."""
    lock = RunLock(log_dir / "expect-narrative.lock")
    if not lock.acquire():
        return 0
    try:
        target = Path(path)
        body = target.read_text()
        prompt_path = BASE / "watchdog" / "prompts" / "investigate-expect.md"
        prompt = prompt_path.read_text().replace("{{INVESTIGATION}}", body).replace(
            "{{PATH}}", str(target))
        claude = os.environ.get("WATCHDOG_CLAUDE_BIN", "claude")
        try:
            r = runner([claude, "-p", prompt, "--model", run_cfg.get("ai_model", "haiku"),
                        "--allowedTools", "Read", "--output-format", "json"],
                       capture_output=True, text=True, timeout=int(run_cfg.get("ai_timeout_s", 300)))
            result = json.loads(r.stdout or "{}").get("result", "").strip()
        except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
            result = ""
            with target.open("a") as fh:
                fh.write(f"\n## AI narrative\n\n    unavailable: {type(exc).__name__}\n")
            return 0
        if not result or result.startswith("FAILED"):
            with target.open("a") as fh:
                fh.write("\n## AI narrative\n\n    unavailable (empty or FAILED)\n")
            return 0
        with target.open("a") as fh:
            fh.write("\n## AI narrative\n\n" + result + "\n")
        sender(f"MeetTrack investigation follow-up ({target.name}):\n{result}\n\nDetails: {target}")
        return 0
    finally:
        lock.release()


def main(argv=None) -> int:
    argv = list(argv if argv is not None else sys.argv[1:])
    cfg, run_cfg = load_config()
    log_dir = Path(os.environ.get("WATCHDOG_LOG_DIR", str(BASE / "watchdog" / "logs")))
    if argv[:1] == ["--narrate"] and len(argv) == 2:
        return narrate(argv[1], run_cfg, log_dir)
    dry_run = "--dry-run" in argv
    if not run_cfg.get("enabled", True) and not dry_run:
        print("expect monitor disabled in monitors.toml")
        return 0
    state_path = Path(os.environ.get("WATCHDOG_EXPECT_STATE",
                                     str(BASE / "watchdog" / "expect-state.json")))
    lock = RunLock(log_dir / "expect.lock")
    if not dry_run and not lock.acquire():
        print("expect monitor: previous run still holds the lock; skipping")
        return 0
    try:
        key = os.environ.get(run_cfg["key_env"], "")
        now = time.time()
        state = load_json(state_path)
        if not key or not run_cfg.get("url"):
            snap = Snapshot(now=now, db_ok=False, db_error=f"{run_cfg['key_env']} not set")
        else:
            snap = build_snapshot(now, cfg, run_cfg, Rest(run_cfg["url"], key))
        urls = {str(r.get("sr_meet_id")): r.get("meet_url")
                for r in (snap.registry or []) if r.get("meet_url")}
        result = run_once(now, cfg, run_cfg, state, snap, probes=real_probes(urls),
                          sender=lambda t, full=None: tg_send(t, run_cfg.get("send_timeout_s", 60),
                                                              capture=full),
                          inv_dir=log_dir / "investigations", dry_run=dry_run,
                          covers=alertwatch_covers(now))
        if dry_run:
            print(format_dry_run(result, now))
            return 0
        save_json(state_path, result["state"])
        missed = [e.id for e in result["expectations"] if e.status == "missed" and e.severity != "info"]
        line = {"ts": _utc(now), "db_ok": snap.db_ok, "racing": result["racing"],
                "missed": missed, "notices": [f"{n.kind}:{n.id}" for n in result["notices"]],
                "delivery": result["delivery"], "investigations": result["investigations"]}
        with open(log_dir / "expect-runs.log", "a") as fh:
            fh.write(json.dumps(line) + "\n")
        print(f"expect: {len(result['expectations'])} expectations, {len(missed)} missed, "
              f"{len(result['notices'])} notices, delivery={result['delivery']}")
    finally:
        lock.release()
    if (result["delivery"] in ("accepted", "uncertain") and result["investigations"]
            and run_cfg.get("ai_narrative", False)):
        spawn_narrative(result["investigations"][0], run_cfg, log_dir)
    return 3 if result["delivery"] == "failed" else 0   # 3: send failed, retried next run


if __name__ == "__main__":
    raise SystemExit(main())
