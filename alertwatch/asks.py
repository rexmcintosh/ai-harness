"""Asks: the steps alert-watch needs Rex for, each with a short id (A7).

A run hands a step to Rex in `needs_rex`. The dispatcher gives each one the next
id and keeps it here (<state>/asks.json), so Rex can answer from Telegram with
"yes A7", "no A7" or "more A7" (alertwatch/telegram_in.py). "yes A7" sends exactly
the stored step back as his "do it: <step>", so he approves only the words he read.

An ask's life: open -> approved (Rex said yes; a run is on it) -> done, or
uncertain when that run failed (it may have done part of the step, so it is never
offered again as it is). open -> declined (Rex said no), replaced or done (a later
run closed it), expired (no answer in ask_max_age_s), or dropped (the run that made
it died before its decision was saved). An approved ask still waiting
ask_max_age_s after the yes: its step never started, so the queued step is taken
back and the ask is open again; if it did start and no result came, it is
uncertain. Each open ask is reminded on its own clock, outside the Lisbon quiet
hours.

Both the dispatcher and telegram_in change this file, so every change holds
<state>/asks.lock.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import re
from pathlib import Path
from zoneinfo import ZoneInfo

from .inbox import _write_json

FILE = "asks.json"
LOCK = "asks.lock"
STEP_MAX = 300           # POLICY.md asks for 200; a longer step is refused, never cut
ABOUT_MAX = 40
KEEP_CLOSED_S = 30 * 86400
LIST_MAX = 6
ID_RE = re.compile(r"\bA(\d{1,6})\b", re.IGNORECASE)
OPEN, APPROVED = "open", "approved"
CLOSE_WHY = ("done", "replaced", "not_needed")
_DO_IT_PREFIX = re.compile(r"^.*?\bdo it\s*:\s*", re.IGNORECASE | re.DOTALL)
TZ = ZoneInfo("Europe/Lisbon")


@contextlib.contextmanager
def locked(state: Path):
    """The asks file, read under the lock; saved when the block ends without error."""
    state.mkdir(parents=True, exist_ok=True)
    with open(state / LOCK, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        data = load(state)
        yield data
        _write_json(state / FILE, data)


def load(state: Path) -> dict:
    try:
        data = json.loads((state / FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("next", 1)
    if not isinstance(data.get("asks"), list):
        data["asks"] = []
    return data


def _clean(text, limit: int) -> str:
    text = " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", str(text or "")).split())
    return text if len(text) <= limit else text[:limit - 3].rstrip() + "..."


def normalize(item) -> tuple[str, str] | None:
    """(step, about) from one needs_rex item: {"ask", "about"} or an old plain line.
    A "do it:" in the text is dropped: Rex's "yes" adds it back."""
    if isinstance(item, dict):
        step, about = item.get("ask") or item.get("step") or "", item.get("about") or ""
    else:
        step, about = item, ""
    step = str(step or "")
    if re.search(r"\bdo it\s*:", step, re.IGNORECASE):
        step = _DO_IT_PREFIX.sub("", step, count=1)
    step = " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", step).split())
    if not step or len(step) > STEP_MAX:
        return None
    return step, _clean(about, ABOUT_MAX)


def too_long(items: list) -> int:
    """How many needs_rex items are refused for a step over STEP_MAX: Rex approves
    the exact words, so a step is never cut short."""
    n = 0
    for item in items or []:
        raw = (item.get("ask") or item.get("step") or "") if isinstance(item, dict) else item
        if normalize(item) is None and len(" ".join(str(raw or "").split())) > STEP_MAX:
            n += 1
    return n


def find(data: dict, aid: str) -> dict | None:
    aid = aid.upper()
    return next((a for a in data["asks"] if a.get("id") == aid), None)


def add(state: Path, items: list, run_id: str, now: float) -> list[dict]:
    """New asks from a run's needs_rex, each with the next id. A step that is
    already open with the same words and topic is not added again (and not shown again)."""
    made = []
    with locked(state) as data:
        for item in items:
            norm = normalize(item)
            if not norm:
                continue
            step, about = norm
            same = next((a for a in data["asks"] if a.get("status") in (OPEN, APPROVED)
                         and a.get("step") == step and a.get("about", "") == about), None)
            if same:
                continue
            ask = {"id": f"A{int(data['next'])}", "step": step, "about": about, "run_id": run_id,
                   "created_at": now, "status": OPEN, "reminders": 0, "last_reminded_at": None}
            data["next"] = int(data["next"]) + 1
            data["asks"].append(ask)
            made.append(ask)
        _prune(data, now)
    return [dict(a) for a in made]


def close(state: Path, closes: list, run_id: str, now: float) -> list[dict]:
    """A run's `closes` items ({"id": "A7", "why": "done|replaced|not_needed"}): only
    asks that are open; an approved ask is closed by its own run, never by another."""
    out = []
    with locked(state) as data:
        for c in closes or []:
            if not isinstance(c, dict):
                continue
            ask = find(data, str(c.get("id") or ""))
            if not ask or ask.get("status") != OPEN:
                continue
            why = c.get("why") if c.get("why") in CLOSE_WHY else "not_needed"
            ask.update(status=why if why != "not_needed" else "closed", closed_at=now,
                       closed_by=run_id, why=why)
            out.append(dict(ask))
    return out


def approve(state: Path, aid: str, now: float, by: str) -> tuple[dict | None, str]:
    """(the ask, "") when it was open and is now approved by the inbox entry `by`
    (the step's entry id; a stale approval is taken back through it); else (None, why)."""
    with locked(state) as data:
        ask = find(data, aid)
        if not ask:
            return None, f"{aid.upper()} is not an ask I know."
        mine = ask.get("status") == APPROVED and ask.get("approved_by") == by
        if not mine:
            if ask.get("status") != OPEN:
                return None, f"{ask['id']} is not open ({state_words(ask)})."
            ask.update(status=APPROVED, approved_at=now, approved_by=by)
        return dict(ask), ""


def decline(state: Path, aid: str, now: float) -> tuple[dict | None, str]:
    with locked(state) as data:
        ask = find(data, aid)
        if not ask:
            return None, f"{aid.upper()} is not an ask I know."
        if ask.get("status") != OPEN:
            return None, f"{ask['id']} is not open ({state_words(ask)})."
        ask.update(status="declined", closed_at=now, why="declined")
        return dict(ask), ""


def finish(state: Path, ids: list[str], ok: bool, run_id: str, now: float) -> list[dict]:
    """After the run Rex's "yes" started: done when it ended ok, else uncertain (it
    may have acted). An ask marked uncertain while its run was still out is settled
    the same way, so a late result is never lost."""
    out = []
    with locked(state) as data:
        for aid in ids:
            ask = find(data, aid)
            if not ask or ask.get("status") not in (APPROVED, "uncertain"):
                continue
            if ok:
                ask.update(status="done", closed_at=now, closed_by=run_id, why="done")
            else:
                ask.update(status="uncertain", closed_at=now, closed_by=run_id, why="run_failed")
            out.append(dict(ask))
    return out


def reopen(state: Path, ids: list[str], now: float) -> None:
    """An approved ask whose run ended ok but did not do the step: open again, so
    Rex can answer it once more (the run's note says why)."""
    with locked(state) as data:
        for aid in ids:
            ask = find(data, aid)
            if ask and ask.get("status") == APPROVED:
                ask.update(status=OPEN, approved_at=None, approved_by=None, last_reminded_at=now)


def drop_run(state: Path, run_id: str, now: float) -> list[str]:
    """Undo what a run did to the asks when it died before its decision was saved:
    close the asks it made (no note showed them, so Rex must never approve them
    from a reminder) and open again the asks it closed."""
    out = []
    with locked(state) as data:
        for a in data["asks"]:
            if a.get("run_id") == run_id and a.get("status") == OPEN:
                a.update(status="dropped", closed_at=now, why="run_failed")
                out.append(a["id"])
            elif a.get("closed_by") == run_id and a.get("status") in ("done", "replaced", "closed") \
                    and a.get("why") in CLOSE_WHY:
                a.update(status=OPEN, closed_at=None, closed_by=None, why=None)
    return out


def get(state: Path, aid: str) -> dict | None:
    ask = find(load(state), aid)
    return dict(ask) if ask else None


def open_asks(state: Path) -> list[dict]:
    return [dict(a) for a in load(state)["asks"] if a.get("status") in (OPEN, APPROVED)]


def state_words(ask: dict) -> str:
    return {"approved": "you said yes; a run is on it", "done": "done",
            "declined": "you said no", "replaced": "a newer ask replaced it",
            "closed": "no longer needed", "expired": "closed with no answer",
            "dropped": "its run failed", "uncertain": "its run did not finish; check it first"}.get(
                str(ask.get("status")), str(ask.get("status")))


def line(ask: dict) -> str:
    return f"{ask['id']}  {ask['step']}"


def list_text(state: Path) -> str:
    asks = open_asks(state)
    if not asks:
        return "Nothing is waiting on you."
    waiting = [a for a in asks if a["status"] == OPEN]
    running = [a for a in asks if a["status"] == APPROVED]
    out = []
    if waiting:
        out += ["Waiting on you:", *[line(a) for a in waiting[:LIST_MAX]]]
        if len(waiting) > LIST_MAX:
            out.append(f"and {len(waiting) - LIST_MAX} more.")
        out += ["", _reply_line(waiting[0]["id"])]
    if running:
        out += ([""] if out else []) + ["Running now: " + ", ".join(a["id"] for a in running) + "."]
    return "\n".join(out).strip()


def _reply_line(aid: str) -> str:
    return f"Reply: yes {aid}, no {aid}, or more {aid}."


def quiet(cfg, now: float) -> bool:
    start, end = cfg.quiet_hours
    if start == end:
        return False
    h = dt.datetime.fromtimestamp(now, TZ).hour
    return (start <= h < end) if start < end else (h >= start or h < end)


def reminder(cfg, now: float, send=None) -> str | None:
    """Send the reminder now if one is due; returns its text, or None. Each open ask
    is due on its own clock (first after ask_remind_first_s, then every
    ask_remind_every_s); the message lists only the due ones. Ages are acted on at
    any hour; the message waits for the end of the quiet hours. The reminder clocks
    and the "told" marks move only when `send` says the message was accepted (no
    `send`: the text is only returned, and nothing is marked)."""
    state = cfg.state_dir
    if not (state / FILE).exists():
        return None
    with locked(state) as data:
        for a in data["asks"]:
            if a.get("status") == OPEN and now - float(a.get("created_at") or now) > cfg.ask_max_age_s:
                a.update(status="expired", closed_at=now, why="expired", untold=True)
            elif a.get("status") == APPROVED and now - float(a.get("approved_at") or now) > cfg.ask_max_age_s:
                _stale_approval(state, a, now)
        if quiet(cfg, now):
            return None
        told = [a for a in data["asks"] if a.get("untold")]
        due = [a for a in data["asks"] if a.get("status") == OPEN and
               now - float(a.get("last_reminded_at") or a.get("created_at") or now)
               >= (cfg.ask_remind_every_s if a.get("reminders") else cfg.ask_remind_first_s)]
        due = due[:LIST_MAX]          # the rest get their turn next minute
        text = _reminder_text(due, told)
        due_ids, told_ids = [a["id"] for a in due], [a["id"] for a in told]
    if not text or send is None:
        return text
    if send(text) == "failed":     # uncertain may have arrived: never sent again
        return None
    with locked(state) as data:
        for a in data["asks"]:
            if a.get("id") in due_ids and a.get("status") == OPEN:
                a["last_reminded_at"] = now
                a["reminders"] = int(a.get("reminders") or 0) + 1
            if a.get("id") in told_ids:
                a.pop("untold", None)
    return text


def _stale_approval(state: Path, ask: dict, now: float) -> None:
    """An approved ask with no result after ask_max_age_s (alert-watch was down).
    Its step still waiting in the inbox never started: take it back and open the
    ask again. A step already claimed by a run may have acted: uncertain."""
    eid = str(ask.get("approved_by") or "")
    waiting = Path(state) / "inbox" / f"{eid}.json"
    if eid and waiting.exists():
        try:
            waiting.unlink()
        except OSError:
            return              # claimed this moment: a run has it; look again next minute
        ask.update(status=OPEN, approved_at=None, approved_by=None, created_at=now,
                   reminders=0, last_reminded_at=now, untold="restarted")
    else:
        ask.update(status="uncertain", closed_at=now, why="stuck", untold=True)


def _reminder_text(due: list[dict], told: list[dict]) -> str | None:
    if not (due or told):
        return None
    out = []
    if due:
        out += ["Waiting on you:", *[line(a) for a in due], "", _reply_line(due[0]["id"])]
    groups = (("expired", "Closed with no answer: {ids}."),
              ("restarted", "{ids} never started because alert-watch was down. "
                            "Reply yes {first} if you still want it."),
              ("uncertain", "{ids} did not finish. It may have done part of the step: "
                            "check before you ask again. Reply more {first} for details."))
    for status, words in groups:
        ids = [a["id"] for a in told
               if (a.get("untold") == "restarted") == (status == "restarted") and
               (status == "restarted" or a.get("status") == status)]
        if ids:
            out += ([""] if out else []) + [words.format(ids=", ".join(ids), first=ids[0])]
    return "\n".join(out)


def _prune(data: dict, now: float) -> None:
    data["asks"] = [a for a in data["asks"] if a.get("status") in (OPEN, APPROVED)
                    or now - float(a.get("closed_at") or now) < KEEP_CLOSED_S]
