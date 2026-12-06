"""Alert policy for MeetTrack expectations: pure functions, no I/O.

Rules (docs/meettrack-expectations.md, "Alert policy"):

- A missed crit/warn expectation alerts (NEW) once it is missed on
  ``confirm_misses`` runs in a row (2: the next 5-minute run confirms it), keyed by its id, so the
  same problem is never announced twice and a one-run blip is never announced.
  Database checks (db:*) are exempt: the evaluator already counts their failed
  probes in a row.
  Its clock starts at the first miss. (29 Nov 2026: Coruche went NEW, RESOLVED
  4 min later, NEW again.)
- While it stays missed, a REMINDER goes out every ``repeat_crit_min`` /
  ``repeat_warn_min`` (start lists: ``repeat_startlist_min``). No long mute, with
  one exception: while alert-watch covers the same meet and kind (an open or
  approved ask that names the meet, from a run that answered this alert with
  needs_rex, or a run that diagnosed it today in a message about that meet alone:
  verdict needs_rex, not_a_failure or same_as_run), reminders are held. The
  CLOSED line still goes out: it ends what Rex was told. Rex already has the cause or the step. "Now worse" and a late
  event that was not lacking at the last message still go out. A ``fixed``
  verdict never mutes: if it is still missing, the fix did not work.
  An expectation that reports progress (``data["progress_at"]``: late
  results:* events gaining results, or any result written for the meet) is
  reminded only once nothing has moved for a full interval: no reminder while
  it catches up.
- When it is met again, one RESOLVED line says so and how long it lasted.
- Live-meet expectations (window "racing") only alert inside racing hours.
  When racing hours end with one still open (missed, or not judged / not due
  at that moment), one CLOSED line says so and the reminders stop. A problem
  that persists tomorrow is a new id. If nothing changed since that CLOSED (no
  result written since, no event lacking that was not lacking then, not more
  severe: results checks missed at the close, which carry ``progress_at``), it is
  the same problem: it reopens
  silently under the new id and keeps its first-missed time. Anything new is a
  NEW alert.
  Database and start-list expectations (window "always") alert at any hour.
- An open alert whose expectation is no longer produced (the meet finished or
  left the registry window) is CLOSED, never left hanging. While the database
  is down nothing is closed or resolved: we cannot see, so we do not guess.
- "info" expectations are notes for dry-runs and investigations: never paged.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime

from .expectations import Expectation, _zone

SEVERITY_RANK = {"info": 0, "warn": 1, "crit": 2}

POLICY_DEFAULTS = {
    "confirm_misses": 2,
    "repeat_crit_min": 60,
    "repeat_warn_min": 60,
    "repeat_startlist_min": 360,
}


@dataclass
class Notice:
    kind: str                     # new | reminder | resolved | closed
    id: str
    meet: str | None
    expected: str
    evidence: str
    severity: str
    deadline: float | None = None
    first_missed: float | None = None
    sends: int = 1
    reason: str = ""
    investigation: dict | None = field(default=None)   # {"summary", "path"}


def _repeat_min(exp_kind: str, severity: str, cfg: dict) -> int:
    c = {**POLICY_DEFAULTS, **(cfg or {})}
    if exp_kind == "startlist":
        return int(c["repeat_startlist_min"])
    return int(c["repeat_crit_min"] if severity == "crit" else c["repeat_warn_min"])


def _record(e: Expectation, now: float, first: float | None = None, sends: int = 1) -> dict:
    return {"kind": e.kind, "meet": e.meet, "expected": e.expected, "evidence": e.evidence,
            "severity": e.severity, "window": e.window, "deadline": e.deadline,
            "first_missed": first if first is not None else now, "last_sent": now,
            "sends": sends}


CARRY_MAX_S = 36 * 3600          # a CLOSED at 22:00 can carry into the next racing day


def _num(v) -> float | None:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _late(e: Expectation) -> list | None:
    late = (e.data or {}).get("late")
    return [str(x) for x in late] if isinstance(late, list) else None


def _carry_key(e: Expectation) -> str | None:
    return f"{e.kind}:{e.sr_meet_id}" if e.sr_meet_id else None


def _carry(e: Expectation, rec: dict, now: float) -> dict | None:
    """What to remember when racing hours close an alert, to tell tomorrow whether
    anything changed. Only checks with a progress clock (results) can tell."""
    if (e.status != "missed" or _carry_key(e) is None or "progress_at" not in (e.data or {})
            or _late(e) is None):
        return None                      # no reliable baseline (not judged, not due)
    return {"at": now, "id": e.id, "first_missed": rec.get("first_missed"),
            "sends": rec.get("sends", 1), "late": _late(e),
            "severity": rec.get("severity", e.severity)}


def _unchanged(e: Expectation, carry: dict, now: float) -> bool:
    """Nothing new since yesterday's CLOSED: no result written since, no new late event."""
    at = _num(carry.get("at"))
    if at is None or now - at > CARRY_MAX_S or carry.get("id") == e.id:
        return False
    if SEVERITY_RANK.get(e.severity, 0) > SEVERITY_RANK.get(carry.get("severity"), 0):
        return False                     # worse than at the close: news
    data = e.data or {}
    if "progress_at" not in data:
        return False
    progress = _num(data.get("progress_at"))
    if progress is None or progress > at:
        return False                     # written since, or we cannot tell: news
    late = _late(e)
    return late is not None and set(late) <= set(carry.get("late") or [])


def _is_covered(e: Expectation, rec: dict | None, covers) -> bool:
    """Does alert-watch already hold this cause? `covers`: (kind, sid, day, since)
    tuples; day None = any day (an open ask). `since`: when alert-watch took it
    (the run's end, the ask's creation); it covers only an incident that opened
    before then."""
    if not covers or not e.sr_meet_id:
        return False
    first = _num((rec or {}).get("first_missed"))
    for kind, sid, day, since in covers:
        if kind != e.kind or sid != str(e.sr_meet_id):
            continue
        if day is not None and e.day is not None and day != e.day:
            continue
        if since is not None and (first is None or since < first):
            continue                     # it looked at an earlier incident (or we cannot tell)
        return True
    return False


def plan(expectations: list[Expectation], state: dict, now: float, cfg: dict,
         racing_now: bool, covers=()) -> tuple[list[Notice], dict]:
    """Return (notices to send this run, the new alert state). `covers`: what
    alert-watch already holds (see _is_covered); empty = no muting."""
    state = state or {}
    open_ = {k: dict(v) for k, v in (state.get("open") or {}).items()}
    old_pending = {k: v for k, v in (state.get("pending") or {}).items() if isinstance(v, dict)}
    pending: dict = {}
    closed = {k: dict(v) for k, v in (state.get("closed") or {}).items()
              if isinstance(v, dict) and (_num(v.get("at")) or 0) > now - CARRY_MAX_S}
    need = max(1, int({**POLICY_DEFAULTS, **(cfg or {})}["confirm_misses"]))
    notices: list[Notice] = []
    seen = set()

    def close(e, rec, reason):
        """A racing-hours CLOSED, always sent (it ends what Rex was told); kept
        for tomorrow's unchanged check."""
        c = _carry(e, rec, now)
        if c is not None:
            closed[_carry_key(e)] = c
        notices.append(Notice("closed", e.id, e.meet, e.expected, e.evidence,
                              rec.get("severity", e.severity), e.deadline,
                              rec.get("first_missed"), rec.get("sends", 1), reason=reason))
        del open_[e.id]
    # The probe failed (even once) or the registry is unreadable: the meet
    # expectations were not evaluated this run, so nothing may be closed for
    # being absent. Partial read failures (db:reads) do not count: those meets
    # are still produced, as "unknown".
    db_blind = any(e.id in ("db:reachable", "db:registry") and e.status != "met"
                   for e in expectations)

    for e in expectations:
        seen.add(e.id)
        rec = open_.get(e.id)
        pageable = SEVERITY_RANK.get(e.severity, 0) >= 1
        if e.status == "missed" and pageable:
            if e.window == "racing" and not racing_now:
                if rec:
                    close(e, rec, "racing hours are over; still missing at close, "
                                  "no more reminders today")
                continue
            if rec is None:
                carry = closed.get(_carry_key(e) or "")
                if carry and _unchanged(e, carry, now):
                    # Yesterday's CLOSED problem, nothing new since: the same
                    # incident under today's id, reopened without a NEW.
                    first = _num(carry.get("first_missed")) or now
                    open_[e.id] = _record(e, now, first, int(carry.get("sends") or 1))
                    open_[e.id]["carried_from"] = carry.get("id")
                    open_[e.id]["late_sent"] = _late(e)
                    del closed[_carry_key(e)]
                    continue
                first = _num((old_pending.get(e.id) or {}).get("first_missed"))
                misses = int((old_pending.get(e.id) or {}).get("misses") or 0) + 1
                if misses < need and not e.id.startswith("db:"):   # db: counts its own failed probes
                    pending[e.id] = {"first_missed": first or now, "misses": misses}
                    continue
                notices.append(Notice("new", e.id, e.meet, e.expected, e.evidence, e.severity,
                                      e.deadline, first or now))
                open_[e.id] = _record(e, now, first or now)
                open_[e.id]["late_sent"] = _late(e)
                continue
            worse = SEVERITY_RANK[e.severity] > SEVERITY_RANK.get(rec.get("severity"), 0)
            repeat = _repeat_min(e.kind, e.severity, cfg) * 60
            due = now - float(rec.get("last_sent", 0)) >= repeat
            progress_at = (e.data or {}).get("progress_at")
            try:
                progress_at = float(progress_at) if progress_at is not None else None
            except (TypeError, ValueError):
                progress_at = None
            if progress_at is not None and (not math.isfinite(progress_at)
                                            or progress_at > now + 300):
                progress_at = None   # a broken or future time (clock skew) never mutes reminders
            if due and progress_at is not None and now - progress_at < repeat:
                due = False          # still moving (catching up, results arriving): no reminder
            late, sent = _late(e), rec.get("late_sent")
            fresh = []
            if _is_covered(e, rec, covers):
                # alert-watch holds this cause: Rex has it already. Only a late
                # event that was not late at the last message breaks through.
                due = False
                if late is not None and isinstance(sent, list):
                    fresh = sorted(set(late) - set(sent))
            if worse or due or fresh:
                sends = int(rec.get("sends", 1)) + 1
                reason = ("now worse" if worse else
                          f"newly late: event{'s' if len(fresh) > 1 else ''} {', '.join(fresh)}"
                          if fresh and not due else
                          f"nothing new for {_ago(now, progress_at)}"
                          if progress_at is not None else "")
                notices.append(Notice("reminder", e.id, e.meet, e.expected, e.evidence,
                                      e.severity, e.deadline, rec.get("first_missed"), sends,
                                      reason=reason))
                carried = rec.get("carried_from")
                open_[e.id] = _record(e, now, rec.get("first_missed"), sends)
                open_[e.id]["late_sent"] = late
                if carried:
                    open_[e.id]["carried_from"] = carried
            else:
                rec["evidence"] = e.evidence
                rec["severity"] = rec.get("severity", e.severity)
            continue
        if not rec:
            continue
        if e.status in ("unknown", "pending"):
            if e.window == "racing" and not racing_now:
                # Racing is over and it is not judged (or not due) now: close it
                # like a missed one, rather than leave it open until its id
                # changes at midnight.
                why = "not judged" if e.status == "unknown" else "not due yet"
                close(e, rec, f"racing hours are over; {why} at close, no more reminders today")
            continue                                    # not judged / not due: keep it open
        if e.status == "met":
            notices.append(Notice("resolved", e.id, e.meet, e.expected, e.evidence,
                                  rec.get("severity", e.severity), e.deadline,
                                  rec.get("first_missed"), rec.get("sends", 1)))
        else:                                           # closed / n/a / downgraded to info
            reason = e.evidence if e.status == "closed" else "no longer expected"
            notices.append(Notice("closed", e.id, e.meet, e.expected, e.evidence, e.severity,
                                  e.deadline, rec.get("first_missed"), rec.get("sends", 1),
                                  reason=reason))
        del open_[e.id]

    if not db_blind:
        for eid in [k for k in open_ if k not in seen]:
            rec = open_.pop(eid)
            notices.append(Notice("closed", eid, rec.get("meet"), rec.get("expected", ""),
                                  rec.get("evidence", ""), rec.get("severity", "warn"),
                                  rec.get("deadline"), rec.get("first_missed"),
                                  rec.get("sends", 1),
                                  reason="no longer checked (the meet finished or left the "
                                         "monitor's window)"))
    order = {"new": 0, "reminder": 1, "resolved": 2, "closed": 3}
    notices.sort(key=lambda n: (not n.id.startswith("db:"), order[n.kind],
                                -SEVERITY_RANK.get(n.severity, 0), n.id))
    if db_blind:
        # Not evaluated this run: a read failure is not a met run, so the
        # misses counted so far stand.
        pending.update({k: v for k, v in old_pending.items() if k not in seen})
    return notices, {"open": open_, "pending": pending, "closed": closed}


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------

_TITLE = {
    "db": "database not answering",
    "db:reads": "some database reads failing",
    "startlist": "start list missing",
    "writer": "live writer not running",
    "first_results": "no results since racing should have started",
    "results": "results missing",
    "schedule": "events behind the schedule",
}


def _kind_of(eid: str) -> str:
    head = eid.split(":", 1)[0]
    return {"first": "first_results"}.get(head, head)


def _ago(now: float, then: float | None) -> str:
    if then is None:
        return ""
    m = int(max(0, now - then) // 60)
    return f"{m // 60}h{m % 60:02d}" if m >= 60 else f"{m} min"


def render(notices: list[Notice], now: float) -> str:
    tz = _zone("Europe/Lisbon")
    stamp = datetime.fromtimestamp(now, tz=tz).strftime("%a %d %b %H:%M Lisbon")
    lines = [f"MeetTrack monitor, {stamp}"]
    for n in notices:
        what = _TITLE.get(n.id, _TITLE.get(_kind_of(n.id), _kind_of(n.id)))
        who = f"{n.meet}: " if n.meet else ""
        sev = "CRIT" if n.severity == "crit" else "WARN"
        if n.kind == "new":
            due = ""
            if n.deadline is not None and _kind_of(n.id) != "db":
                due = f" (due {datetime.fromtimestamp(n.deadline, tz=tz).strftime('%H:%M')})"
            lines += ["", f"[{sev}] NEW {who}{what}",
                      f"  Expected: {n.expected}{due}.",
                      f"  We see: {n.evidence}."]
        elif n.kind == "reminder":
            extra = f", {n.reason}" if n.reason else ""
            lines += ["", f"[{sev}] STILL MISSING {who}{what} "
                          f"(for {_ago(now, n.first_missed)}, reminder {n.sends - 1}{extra})",
                      f"  We see: {n.evidence}."]
        elif n.kind == "resolved":
            lines += ["", f"[OK] RESOLVED {who}{what} after {_ago(now, n.first_missed)}",
                      f"  Now: {n.evidence}."]
        else:
            lines += ["", f"[--] CLOSED {who}{what} (open {_ago(now, n.first_missed)})",
                      f"  {n.reason[:1].upper() + n.reason[1:] if n.reason else ''}.",
                      f"  Last seen: {n.evidence}."]
        if n.investigation:
            if n.investigation.get("summary"):
                lines.append(f"  Checked: {n.investigation['summary']}")
            if n.investigation.get("path"):
                lines.append(f"  Details: {n.investigation['path']}")
    return "\n".join(lines)


_KIND_OF_TITLE = {v: k for k, v in _TITLE.items() if not k.startswith("db")}
_NOTICE_LINE = re.compile(r"^\[(?:CRIT|WARN)\] (?:NEW|STILL MISSING) (?P<name>.*?) ?"
                          r"\((?P<mid>[A-Za-z0-9-]{1,64})\): (?P<what>[a-z ,]+?)(?: \(for .*)?$")


def notice_meets(text: str) -> set:
    """(kind, registry key, meet name) for each NEW / STILL MISSING meet line in
    a render() text, as alert-watch captured it. The reverse of render(); system
    checks (db) have no meet and are never muted."""
    keys = set()
    for line in (text or "").splitlines():
        m = _NOTICE_LINE.match(line.strip())
        kind = _KIND_OF_TITLE.get(m.group("what")) if m else None
        if kind:
            mid = m.group("mid")
            keys.add((kind, mid[3:] if mid.startswith("sr-") else mid, m.group("name")))
    return keys


def notice_keys(text: str) -> set:
    """(kind, registry key) for each meet alert line in a render() text."""
    return {(kind, sid) for kind, sid, _ in notice_meets(text)}


def render_short(notices: list[Notice], now: float) -> str:
    """What Rex reads on his phone: one line per notice, no evidence. The full
    render() text still reaches alert-watch (tg-send captures it), so a run sees
    every detail."""
    lines = []
    for n in notices:
        what = _TITLE.get(n.id, _TITLE.get(_kind_of(n.id), _kind_of(n.id)))
        about = f"{n.meet}, {what}" if n.meet else what
        about = about[:1].upper() + about[1:]
        if n.kind == "new":
            lines.append(f"{'Problem' if n.severity == 'crit' else 'Warning'}: {about}.")
        elif n.kind == "reminder":
            lines.append(f"Still open ({_ago(now, n.first_missed)}): {about}.")
        elif n.kind == "resolved":
            lines.append(f"Fixed after {_ago(now, n.first_missed)}: {about}.")
        else:
            why = f" {n.reason[:1].upper() + n.reason[1:]}." if n.reason else ""
            lines.append(f"Closed: {about}.{why}")
    return "\n".join(lines)
