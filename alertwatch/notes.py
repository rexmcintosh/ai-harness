"""The Telegram notes alert-watch sends to Rex. Plain short sentences, no em dashes.

Every note goes through bin/tg-send with capture off (ALERT_INBOX_DIR=off) and
ALERT_SOURCE=alert-watch, so the watcher never reacts to its own notes.
"""
from __future__ import annotations

import datetime as dt
import os
import subprocess
from pathlib import Path

QUIET_VERDICTS = ("not_a_failure", "same_as_run")
HEAD_LINES = 3
HEAD_LINE_MAX = 120
DETAILS_MAX = 3500


def headline(note: str) -> list[str]:
    """The note's first lines only, each cut short: the long story is in `details`."""
    lines = [l.strip() for l in str(note or "").splitlines() if l.strip()][:HEAD_LINES]
    if lines and lines[0].lower().startswith("alert-watch:"):
        lines[0] = lines[0][len("alert-watch:"):].strip()
    return [l if len(l) <= HEAD_LINE_MAX else l[:HEAD_LINE_MAX - 3].rstrip() + "..." for l in lines if l]


ASKS_SHOWN = 6


def asks_block(asks: list[dict]) -> list[str]:
    from .asks import waiting_block
    if not asks:
        return []
    return ["", *waiting_block(asks[:ASKS_SHOWN], max(0, len(asks) - ASKS_SHOWN))]


def run_note(record: dict) -> str | None:
    """A short note: what happened (at most 3 lines), one line for fixes handed to
    the Chief of Staff, then what waits on Rex: the
    run's new asks and any ask he said yes to that the run did not do (open again).
    A run whose only outcome is a handoff sends just that one line, and only the
    first time its issue is filed.
    Closed asks are not listed: he only needs what still waits on him. None when the
    run found nothing new: every verdict quiet, no action, no ask, no ask closed. A
    run on Rex's own message always answers him."""
    result = record.get("result") or {}
    verdicts = [e.get("verdict") for e in result.get("entries") or [] if isinstance(e, dict)]
    asks = [a for a in (record.get("asks") or []) + (record.get("asks_again") or []) if isinstance(a, dict)]
    closed = [a for a in record.get("asks_closed") or [] if isinstance(a, dict)]
    problems = [str(p) for p in record.get("problems") or []]
    rex = any(e.get("rule") == "rex-reply" for e in record.get("entries") or [] if isinstance(e, dict))
    handed = [h for h in record.get("handoffs") or [] if isinstance(h, dict)]
    from .handoff import rex_line
    handed_line = rex_line([h for h in handed if h.get("new")])
    actions = [a for a in result.get("actions") or [] if isinstance(a, dict)]
    if (handed and not rex and all(v in QUIET_VERDICTS + ("needs_rex",) for v in verdicts)
            and verdicts.count("needs_rex") <= len(handed)
            and all(a.get("kind") == "branch_only" for a in actions)
            and not asks and not closed and not problems):
        # Only work for a Claude session: one short line the first time, then nothing.
        return handed_line
    if (not rex and all(v in QUIET_VERDICTS for v in verdicts) and not result.get("actions")
            and not asks and not closed and not problems):
        return None
    lines = headline(result.get("note"))
    lines += [f"Problem: {p[:300]}" for p in problems[:3]]
    lines += [handed_line] if handed_line else []
    lines += asks_block(asks)
    return "\n".join(lines).strip() or None


def details_text(record: dict, ask: dict | None = None) -> str:
    """What "more" sends: the ask, the run's whole note and details, and how to open it."""
    result = record.get("result") or {}
    parts = []
    if ask:
        from .asks import say
        parts.append(f"{ask['id']}  {say(ask)}\nThe exact step: {ask['step']}")
    for key in ("note", "details"):
        text = str(result.get(key) or "").strip()
        if text:
            parts.append(text)
    from .asks import STEP_MAX, _raw_step
    for item in result.get("needs_rex") or []:
        raw = _raw_step(item)
        if len(" ".join(raw.split())) > STEP_MAX:
            parts.append(f"Too long to be an ask (send it as your own words if you want it): {raw}")
    if record.get("reason") and record.get("status") != "ok":
        parts.append(f"The run ended: {record['reason']}.")
    footer = _footer(record.get("session_id"))
    text = "\n\n".join(parts)
    room = DETAILS_MAX - len(footer) - 40
    if len(text) > room:
        text = text[:room].rstrip() + "\n[cut; open the run for the rest]"
    return f"{text}\n\n{footer}"


def _footer(session_id: str | None) -> str:
    if not session_id:
        return "Open the run: no session was saved."
    return f"Open the run: claude --resume {session_id}  (in ~/projects)"


def failure_note(record: dict, failed_ids: list[str], asks_reopened: list[str] | None = None) -> str:
    lines = [f"An alert-watch run failed: {record.get('reason') or 'no reason'}."]
    if failed_ids:
        lines.append(f"{len(failed_ids)} report(s) will not be tried again. Nothing that may have acted was retried.")
    if asks_reopened:
        ids = ", ".join(asks_reopened)
        lines.append(f"{ids} did not finish. It may have done part of the step: check before you ask again.")
    lines.append(f"Reply more for details (run {record.get('run_id')}).")
    return "\n".join(lines)


def _where(state_dir) -> str:
    home, s = str(Path.home()), str(state_dir)
    return "~" + s[len(home):] if s == home or s.startswith(home + "/") else s


def broken_note(run_id: str, broken: list, state_dir) -> str:
    names = ", ".join(str(name) for name, _ in broken[:5]) + (" and more" if len(broken) > 5 else "")
    return (f"alert-watch: {len(broken)} captured report(s) could not be read and were not handled "
            f"(run {run_id}): {names}. They are in {_where(state_dir)}/failed/{run_id}/.")


def cap_note(cap: str, value: int, limit: int) -> str:
    what = {"runs_hour": "runs this hour", "runs_day": "runs in 24 hours",
            "merges_day": "merges in 24 hours"}.get(cap, cap)
    return (f"alert-watch: limit reached, {value} {what} (limit {limit}). "
            "New reports wait in the inbox until the limit resets.")


def limit_note(until_epoch: float, *, part_way: bool = False) -> str:
    when = dt.datetime.fromtimestamp(until_epoch, dt.timezone.utc).strftime("%H:%M UTC")
    if part_way:
        return (f"alert-watch: the Claude usage limit stopped a run part way. It may have acted, "
                f"so its reports will not be tried again; check the run. "
                f"New runs start again after {when}.")
    return (f"alert-watch: the Claude usage limit stopped a run. "
            f"Reports wait in the inbox. It starts again after {when}.")


def login_note(retry_s: int) -> str:
    return ("Needs you: the Claude login on the VM has expired, so alert-watch cannot run.\n"
            "Fix: on the VM run `claude`, then /login.\n"
            f"Alerts wait and run once the login works (it tries every {max(1, retry_s // 60)} minutes).")


def pause_note(reason: str, state_dir) -> str:
    return (f"alert-watch paused itself: {reason}. "
            f"Remove {_where(state_dir)}/PAUSED to start it again.")


def send(cfg, text: str) -> str:
    """accepted | failed | uncertain, from tg-send's exit code: 0 accepted; 1 (a
    definite rejection) and 126/127 (it never ran) failed, so safe to retry; anything
    else, a timeout included, may have been sent."""
    # Not captured at all (the run record keeps the text); the tag is a second guard.
    env = {**os.environ, "ALERT_SOURCE": "alert-watch", "ALERT_INBOX_DIR": "off",
           "TG_SEND_RECEIPT_OUTPUT": "1"}
    if cfg.tg_env and os.path.isfile(cfg.tg_env):
        env["TG_ENV"] = cfg.tg_env
        env.pop("TELEGRAM_BOT_TOKEN", None)  # a token in the environment would win over TG_ENV
    try:
        proc = subprocess.run([cfg.tg_send, cfg.chat_id, "-"], input=text, text=True,
                              capture_output=True, env=env, timeout=60)
    except subprocess.TimeoutExpired:
        return "uncertain"
    except OSError:
        return "failed"
    return {0: "accepted", 1: "failed", 126: "failed", 127: "failed"}.get(proc.returncode, "uncertain")
