"""Read-only view of alert-watch's own records, for the watchdog's alert text.

alert-watch (alertwatch/) looks at the alerts Rex gets and writes what it found: a
run record per look (<state>/runs/<run_id>.json, with its note and a verdict per
alert), the alert texts it looked at (<state>/<dest>/<run_id>/<entry_id>.json) and
the steps waiting for Rex (<state>/asks.json). The watchdog and the expect monitor
read these so an alert can carry the cause alert-watch already found, and so a
reminder about a cause alert-watch already holds is not sent again.

Nothing here writes, locks or raises: a missing, damaged or unreadable file gives
an empty answer, and the caller alerts exactly as it would without alert-watch.
"""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

# Run and entry ids are file names: plain characters only, never a path.
_NAME = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]{0,95}")
_DESTS = ("done", "failed")
MAX_RUN_FILES = 300            # alert-watch prunes runs/; this only bounds a bad day
MAX_TEXT = 8000


def state_dir() -> Path:
    return Path(os.environ.get("ALERT_WATCH_STATE")
                or Path.home() / ".local" / "state" / "alert-watch")


@dataclass
class Run:
    run_id: str
    ended_at: float
    note: str
    verdicts: dict = field(default_factory=dict)    # entry id -> verdict
    texts: dict = field(default_factory=dict)       # entry id -> the alert text it looked at
    n_entries: int = 0                              # alerts it looked at, readable or not


def _num(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return float(v)


def _list(v) -> list:
    return v if isinstance(v, list) else []


def _json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None


def recent_runs(since: float, state: Path | None = None) -> list[Run]:
    """alert-watch runs that finished ok at or after `since`, newest first."""
    state = state or state_dir()
    try:
        files = sorted((state / "runs").glob("*.json"), reverse=True)[:MAX_RUN_FILES]
    except OSError:
        return []
    out = []
    for f in files:
        rec = _json(f)
        if not isinstance(rec, dict) or rec.get("status") != "ok":
            continue
        run_id = rec.get("run_id")
        if not isinstance(run_id, str) or not _NAME.fullmatch(run_id):
            continue
        ended = _num(rec.get("ended_at")) or _num(rec.get("started_at"))
        if ended is None or ended < since:
            continue
        result = rec.get("result") if isinstance(rec.get("result"), dict) else {}
        verdicts = {e.get("id"): e.get("verdict") for e in _list(result.get("entries"))
                    if isinstance(e, dict) and isinstance(e.get("id"), str)}
        dest = rec.get("dest") if rec.get("dest") in _DESTS else "done"
        texts = {}
        for e in _list(rec.get("entries")):
            eid = e.get("id") if isinstance(e, dict) else None
            if not isinstance(eid, str) or not _NAME.fullmatch(eid):
                continue
            body = _json(state / dest / run_id / f"{eid}.json")
            if isinstance(body, dict) and isinstance(body.get("text"), str):
                texts[eid] = body["text"][:MAX_TEXT]
        note = result.get("note") if isinstance(result.get("note"), str) else ""
        out.append(Run(run_id, ended, note, verdicts, texts, len(_list(rec.get("entries")))))
    out.sort(key=lambda r: r.ended_at, reverse=True)
    return out


def open_asks(state: Path | None = None) -> list[dict]:
    """The asks still waiting on Rex or on the run his yes started (open, approved)."""
    data = _json((state or state_dir()) / "asks.json")
    asks = data.get("asks") if isinstance(data, dict) else None
    return [a for a in _list(asks) if isinstance(a, dict)
            and a.get("status") in ("open", "approved") and isinstance(a.get("id"), str)]


def one_line(text: str, limit: int = 300) -> str:
    """A note as one line, cut at `limit` characters."""
    flat = " / ".join(ln.strip() for ln in (text or "").splitlines() if ln.strip())
    return flat if len(flat) <= limit else flat[:limit - 1].rstrip() + "…"
