"""Asks: the steps alert-watch needs Rex for, each with a short id (A7).

A run hands a step to Rex in `needs_rex`: a plain line for him (`ask`) and the
exact step for the run (`step`). The dispatcher gives each one the next id and
keeps it here (<state>/asks.json), so Rex can answer from Telegram with "yes A7",
"no A7" or "more A7" (alertwatch/telegram_in.py). Rex sees `A7  <plain line>`, with
a tag for each kind of change the step makes (code change, restart, database
change), and "more A7" shows the step itself. "yes A7" sends exactly the stored
step back as his "do it: <step>".

One open ask per topic (`about`): a new ask on a topic replaces the open one, so Rex
never gets a chain of asks to answer in order.

An ask's life: open -> approved (Rex said yes; a run is on it) -> done, or
uncertain when that run failed (it may have done part of the step, so it is never
offered again as it is). open -> declined (Rex said no), replaced or done (a later
run closed it), expired (no answer in ask_max_age_s), or dropped (the run that made
it died before its decision was saved). An approved ask still waiting
ask_max_age_s after the yes: its step never started, so the queued step is taken
back and the ask is open again; if it did start and no result came, it is
uncertain. Reminders are one combined message, at most one a day (Lisbon date),
outside the Lisbon quiet hours. An ask that expires is filed for the Chief of
Staff (alertwatch/handoff.py). A fix only a Claude session can merge never becomes
an ask: the dispatcher hands it off, and an open or approved ask on that topic
closes as handed_off.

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
SAY_MAX = 100
KEEP_CLOSED_S = 30 * 86400
LIST_MAX = 6
REMINDER_MAX = 20         # one reminder a day: it names this many before "and N more"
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


# Words that show the text is for a program, not for Rex: a branch or a path, a
# file name, a run id or a commit.
_CODE_RE = re.compile(r"~/|(?:^|\s)\.{0,2}/\S|\S*[_.-]\S*/\S+|\S+/\S*[_.-]|\b\w+\.(?:py|sh|toml|json|md|sql|pdf|ts|tsx|js|ya?ml|env|lock|log|txt"
                      r"|csv|html|css)\b|\b\d{8}T\d{6}Z\S*"
                      r"|\b(?:branch|commit|worktree|rebase|cron|pid)\b|\b(?:into|onto|to|on) main\b"
                      r"|\bmain checkout\b"
                      r"|\b(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b|`", re.IGNORECASE)
# A tag for each kind of change: the run names them in `changes`, and these words
# in the step add any it left out.
_TAGS = (("code", "code change", re.compile(r"\b(?:branch|deploy|revert|commit)|\bmerge\b.*\bmain\b",
                                           re.IGNORECASE)),
         ("restart", "restart", re.compile(r"\brestart", re.IGNORECASE)),
         ("database", "database change", re.compile(
             r"\b(?:database|db|tables?|sql|merge_swimmer|fix_swimmer|backfill|stubs?"
             r"|swimmers?|swimmer records?|licen[cs]es?)\b",
             re.IGNORECASE)))


def _raw_step(item) -> str:
    if isinstance(item, dict):
        return str(item.get("step") or item.get("ask") or "")
    return str(item or "")


def say_line(say: str, step: str, about: str, changes=()) -> str:
    """The line Rex reads: the run's plain words, or a stand-in when they are
    missing, too long or look like code, then a tag for each kind of change the
    step makes (named in `changes`, or found in the step's words)."""
    say = " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", str(say or "")).split()).rstrip(".")
    if not say or len(say) > SAY_MAX or _CODE_RE.search(say):
        say = f"Approve the next {about} step" if about else "Approve the next step"
    if changes is None:
        changes = ["unknown"]           # the run did not say: never assume no change
    if isinstance(changes, str):
        changes = [changes]
    named = {str(c).strip().lower() for c in changes} if isinstance(changes, (list, tuple)) else set()
    tags = [tag for key, tag, rx in _TAGS if key in named or rx.search(step)]
    if named - {key for key, _, _ in _TAGS}:
        tags.append("other change")     # a kind we do not know: never dropped in silence
    return f"{say} ({', '.join(tags)})." if tags else f"{say}."


def normalize(item) -> tuple[str, str] | None:
    """(step, about) from one needs_rex item: {"ask", "step", "about"}, the older
    {"ask", "about"} (the ask is the step) or a plain line. A "do it:" in the text
    is dropped: Rex's "yes" adds it back."""
    if isinstance(item, dict):
        step, about = _raw_step(item), item.get("about") or ""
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
        raw = _raw_step(item)
        if normalize(item) is None and len(" ".join(raw.split())) > STEP_MAX:
            n += 1
    return n


def find(data: dict, aid: str) -> dict | None:
    aid = aid.upper()
    return next((a for a in data["asks"] if a.get("id") == aid), None)


def _topic_key(about) -> str:
    """The topic as one key: the whole `about` (not the 40 characters shown), any
    case and spacing."""
    return " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", str(about or "")).split()).casefold()


def _same_topic(a: dict, topic: str) -> bool:
    return bool(topic) and (a.get("topic") or _topic_key(a.get("about"))) == topic


def add(state: Path, items: list, run_id: str, now: float) -> list[dict]:
    """New asks from a run's needs_rex, each with the next id. A step that is
    already open with the same words and topic is not added again (and not shown
    again). A new ask replaces the open ask on its topic, so one topic has one open
    ask; an approved ask is left to its own run."""
    made = []
    with locked(state) as data:
        for item in items:
            norm = normalize(item)
            if not norm:
                continue
            step, about = norm
            topic = _topic_key(item.get("about") if isinstance(item, dict) else "")
            same = next((a for a in data["asks"] if a.get("status") in (OPEN, APPROVED)
                         and a.get("step") == step
                         and (a.get("topic") or _topic_key(a.get("about"))) == topic), None)
            if same:
                continue
            # The new ask is whole before the old one changes (the file is saved only
            # when the block ends without an error).
            plain = item.get("ask") if isinstance(item, dict) and item.get("step") else step
            # A new-style ask (with a step) must name its changes; an old one has none.
            changes = (item.get("changes") if "changes" in item else (None if item.get("step") else ())) \
                if isinstance(item, dict) else ()
            say = say_line(plain, step, about, changes)
            ask = {"id": f"A{int(data['next'])}", "say": say, "step": step, "about": about,
                   "topic": topic, "run_id": run_id, "created_at": now, "status": OPEN,
                   "reminders": 0, "last_reminded_at": None}
            for old in data["asks"]:
                if old.get("status") == OPEN and _same_topic(old, topic):
                    old.update(status="replaced", closed_at=now, closed_by=run_id, why="replaced",
                               replaced_by=ask["id"])
            data["next"] = int(data["next"]) + 1
            data["asks"].append(ask)
            made.append(ask)
        _prune(data, now)
    return [dict(a) for a in made if a["status"] == OPEN]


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


def reopen(state: Path, ids: list[str], now: float) -> list[str]:
    """An approved ask whose run ended ok but did not do the step: open again, so
    Rex can answer it once more (the run's note says why). When that run asked a
    new step on the same topic, the new ask takes its place: replaced, not open.
    Returns the ids opened again."""
    out = []
    with locked(state) as data:
        for aid in ids:
            ask = find(data, aid)
            if not ask or ask.get("status") != APPROVED:
                continue
            topic = ask.get("topic") or _topic_key(ask.get("about"))
            newer = next((a for a in data["asks"] if a is not ask and a.get("status") == OPEN
                          and _same_topic(a, topic)), None)
            if newer:
                ask.update(status="replaced", closed_at=now, why="replaced", replaced_by=newer["id"])
            else:
                # A fresh start: its age and reminder count begin again, so it is not
                # expired or nagged on the clock of the first ask.
                ask.update(status=OPEN, approved_at=None, approved_by=None, last_reminded_at=now,
                           created_at=now, reminders=0)
                out.append(ask["id"])
    return out


def hand_off(state: Path, topics: list[str], yes_ids: list[str], run_id: str, now: float) -> list[dict]:
    """A run handed the work on these topics to a Claude session: the open asks an
    earlier run made on them close as handed_off, and so does an approved ask of
    this run's own yes (Rex's yes cannot do it). An ask this run made itself is a
    separate decision for Rex and stays; another run's approved ask is left to that
    run."""
    keys = {_topic_key(t) for t in topics if _topic_key(t)}
    yes = {str(i).upper() for i in yes_ids or []}
    out = []
    if not keys:
        return out
    with locked(state) as data:
        for a in data["asks"]:
            if not any(_same_topic(a, k) for k in keys):
                continue
            if (a.get("status") == OPEN and a.get("run_id") != run_id) or (
                    a.get("status") == APPROVED and a.get("id") in yes):
                a.update(status="handed_off", closed_at=now, closed_by=run_id, why="handed_off")
                out.append(dict(a))
    return out


def shown(state: Path, text: str, now: float) -> None:
    """Rex was just sent `text`: the open asks it names wait a full reminder
    interval from now, so a reminder never follows a message that named them."""
    ids = {f"A{int(n)}" for n in ID_RE.findall(text or "")}
    if not ids:
        return
    with locked(state) as data:
        for a in data["asks"]:
            if a.get("id") in ids and a.get("status") == OPEN:
                a["last_reminded_at"] = now


def kept_for_note(state: Path, ids: list[str]) -> list[dict]:
    """The asks of a yes-run that did not do the step and that will be open again
    (no new ask on the same topic replaces them): the note shows them again."""
    data = load(state)
    out = []
    for aid in ids:
        ask = find(data, aid)
        topic = (ask.get("topic") or _topic_key(ask.get("about"))) if ask else ""
        if ask and ask.get("status") == APPROVED and not any(a is not ask and a.get("status") == OPEN and
                           _same_topic(a, topic) for a in data["asks"]):
            out.append(dict(ask))
    return out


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
                a.update(status=OPEN, closed_at=None, closed_by=None, why=None, replaced_by=None)
    return out


def get(state: Path, aid: str) -> dict | None:
    ask = find(load(state), aid)
    return dict(ask) if ask else None


def open_asks(state: Path) -> list[dict]:
    return [dict(a) for a in load(state)["asks"] if a.get("status") in (OPEN, APPROVED)]


def state_words(ask: dict) -> str:
    if ask.get("status") == "replaced" and ask.get("replaced_by"):
        return f"{ask['replaced_by']} replaced it"
    return {"approved": "you said yes; a run is on it", "done": "done",
            "declined": "you said no", "replaced": "a newer ask replaced it",
            "closed": "no longer needed", "expired": "closed with no answer",
            "dropped": "its run failed", "uncertain": "its run did not finish; check it first",
            "handed_off": "sent to the Chief of Staff for a Claude session"}.get(
                str(ask.get("status")), str(ask.get("status")))


def say(ask: dict) -> str:
    """Rex's line for an ask (an ask saved before plain lines gets one now)."""
    step = str(ask.get("step") or "")
    return ask.get("say") or say_line(step, step, str(ask.get("about") or ""))


def line(ask: dict) -> str:
    return f"{ask['id']}  {say(ask)}"


def waiting_block(waiting: list[dict], more: int = 0) -> list[str]:
    """"Waiting on you:", one line per ask, and how to answer. Every note, list
    and reminder shows asks this same way."""
    if not waiting:
        return []
    out = ["Waiting on you:", *[line(a) for a in waiting]]
    if more:
        out.append(f"and {more} more: reply list.")
    return out + [reply_line([a["id"] for a in waiting])]


def reply_line(ids: list[str]) -> str:
    if len(ids) == 1:
        return f"Reply yes {ids[0]} or no {ids[0]}. Reply more {ids[0]} for details."
    return (f"Reply yes or no with the id, like yes {ids[0]}. "
            f"Reply more {ids[0]} for details.")


def list_text(state: Path) -> str:
    asks = open_asks(state)
    if not asks:
        return "Nothing is waiting on you."
    waiting = [a for a in asks if a["status"] == OPEN]
    running = [a for a in asks if a["status"] == APPROVED]
    out = waiting_block(waiting[:LIST_MAX], max(0, len(waiting) - LIST_MAX))
    if running:
        out += ([""] if out else []) + ["Working on it now: " + ", ".join(a["id"] for a in running) + "."]
    return "\n".join(out).strip()


def quiet(cfg, now: float) -> bool:
    start, end = cfg.quiet_hours
    if start == end:
        return False
    h = dt.datetime.fromtimestamp(now, TZ).hour
    return (start <= h < end) if start < end else (h >= start or h < end)


def _today(now: float) -> str:
    return dt.datetime.fromtimestamp(now, TZ).strftime("%Y-%m-%d")


def reminder(cfg, now: float, send=None) -> str | None:
    """Send the reminder now if one is due; returns its text, or None.

    One combined message, at most one a day (Lisbon date): it is due when an open
    ask has waited ask_remind_first_s since Rex last saw it (in a note, a reply or
    a reminder), or when there is news (an ask expired, a yes never started, a run
    did not finish). It lists the open asks (REMINDER_MAX, then a count). Ages are acted on at any hour; the
    message waits for the end of the quiet hours. An ask that expires is filed for
    the Chief of Staff. The day, the clocks and the "told" marks move only when
    `send` did not answer "failed" (no `send`: the text is only returned,
    and nothing is marked)."""
    state = cfg.state_dir
    if not (state / FILE).exists():
        return None
    from . import handoff
    with locked(state) as data:
        for a in data["asks"]:
            if a.get("status") == OPEN and now - float(a.get("created_at") or now) > cfg.ask_max_age_s:
                a.update(status="expired", closed_at=now, why="expired", untold=True, issue_pending=True)
            elif a.get("status") == APPROVED and now - float(a.get("approved_at") or now) > cfg.ask_max_age_s:
                _stale_approval(state, a, now)
        pending = [dict(a) for a in data["asks"] if a.get("issue_pending")]
    # The issue files are written outside the lock (a slow folder never holds up
    # telegram_in or the dispatcher); the file is found again by its key, so a
    # crash before the mark below only rewrites nothing next minute.
    filed = {}
    for a in pending:
        try:
            filed[a["id"]] = str(handoff.file_expired(cfg, a, now)[0])
        except OSError:
            pass                        # tried again next minute; the ask stays expired
    with locked(state) as data:
        for a in data["asks"]:
            if a.get("id") in filed and a.get("issue_pending"):
                a["issue"] = filed[a["id"]]
                a.pop("issue_pending", None)
        if quiet(cfg, now) or data.get("reminded_on") == _today(now):
            return None
        # An expired ask is told once its issue is filed, so the line is true.
        told = [a for a in data["asks"] if a.get("untold") and not a.get("issue_pending")]
        waiting = [a for a in data["asks"] if a.get("status") == OPEN]
        due = [a for a in waiting
               if now - float(a.get("last_reminded_at") or a.get("created_at") or now) >= cfg.ask_remind_first_s]
        # Whatever makes the day's message go out, it lists what waits, so the one
        # message of the day never leaves an ask out.
        listed = waiting if (due or told) else []
        text = _reminder_text(listed, told)
        shown_ids, told_ids = [a["id"] for a in listed][:REMINDER_MAX], [a["id"] for a in told]
    if not text or send is None:
        return text
    if send(text) == "failed":     # uncertain may have arrived: never sent again
        return None
    with locked(state) as data:
        data["reminded_on"] = _today(now)
        for a in data["asks"]:
            if a.get("id") in shown_ids and a.get("status") == OPEN:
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
        out += ["Reminder.", *waiting_block(due[:REMINDER_MAX], max(0, len(due) - REMINDER_MAX))]
    groups = (("expired", "Closed with no answer: {ids}. Sent to the Chief of Staff."),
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
