"""Rex's Telegram messages to the MeetTrack bot become alert-watch runs.

Cron runs this every minute, under its own lock (not the dispatcher's: that lock
is held for a whole run, up to an hour). One pass:

1. Read new updates from the bot (getUpdates, no wait). The first pass ever only
   skips what is already waiting, so an old message never starts a run.
2. Keep a message only when all of these hold: a new text message (not an edit),
   from Rex's user id, in a private chat that is in watch_chats, and not older
   than reply_max_age_s. Everything else is skipped, and its text is never logged.
3. A short command is answered here, with no run (alertwatch/asks.py):
   "yes A7" puts the stored step A7 in the inbox as his "do it: <step>";
   "no A7" closes A7; "more A7" (or "more" in reply to a note) sends the details;
   "list" sends what waits on him; "help" says how to answer.
4. Any other text goes to the inbox (source "rex-telegram") with the note it replies
   to, if any. Only then does the offset move past it.
5. Tell Rex it arrived, and whether a run can start now or what it waits for.
6. Send the reminder for open asks when one is due (outside the quiet hours).

The dispatcher runs a Rex message alone, before any report, with his words as the
instruction (POLICY.md, "Messages from Rex").
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from . import asks, inbox, ledger, notes
from .config import Config, load_config

SOURCE = "rex-telegram"
STATE_FILE = "telegram-in.json"
TEXT_MAX = 4000        # Telegram's own limit is 4096
REPLY_MAX = 3000       # the quoted note


def _log(now: float, msg: str) -> None:
    print(f"[{dt.datetime.fromtimestamp(now, dt.timezone.utc):%Y-%m-%dT%H:%M:%SZ}] {msg}", flush=True)


def _token(cfg: Config) -> str:
    """The MeetTrack bot token from cfg.tg_env. Empty when there is none."""
    try:
        for line in Path(cfg.tg_env).read_text(encoding="utf-8").splitlines():
            if line.startswith("TELEGRAM_BOT_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except (OSError, TypeError):
        pass
    return ""


def telegram_get(token: str, method: str, params: dict) -> dict | None:
    """One Bot API call. None on any failure; the error never carries the URL (it
    holds the token)."""
    url = f"https://api.telegram.org/bot{token}/{method}?{urllib.parse.urlencode(params)}"
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            data = json.load(r)
    except Exception:              # noqa: BLE001 - the text may hold the URL
        return None
    return data if isinstance(data, dict) and data.get("ok") else None


def _load(state: Path) -> dict:
    try:
        d = json.loads((state / STATE_FILE).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(state: Path, d: dict) -> None:
    inbox._write_json(state / STATE_FILE, d)


def keep(update: dict, cfg: Config, now: float) -> tuple[dict | None, str]:
    """(message, "") when the update is a message alert-watch takes; else (None, why)."""
    msg = update.get("message")
    if not isinstance(msg, dict):
        return None, "not a new message"
    sender = msg.get("from") if isinstance(msg.get("from"), dict) else {}
    chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
    if str(sender.get("id", "")) != cfg.rex_user_id or sender.get("is_bot"):
        return None, "not from Rex"
    if chat.get("type") != "private" or str(chat.get("id", "")) not in cfg.watch_chats:
        return None, "not Rex's private chat"
    if not isinstance(msg.get("text"), str) or not msg["text"].strip():
        return None, "no text"
    try:
        age = now - float(msg.get("date"))
    except (TypeError, ValueError):
        return None, "no date"
    if age > cfg.reply_max_age_s:
        return None, f"older than {cfg.reply_max_age_s // 3600} h"
    return msg, ""


def entry_fields(msg: dict) -> tuple[str, dict]:
    """(Rex's text, {"reply_to": the note he replied to}). Kept apart, so the prompt
    can mark each one and neither can pose as the other."""
    text = msg["text"].strip()[:TEXT_MAX]
    reply = msg.get("reply_to_message") if isinstance(msg.get("reply_to_message"), dict) else None
    quoted = str((reply or {}).get("text") or (reply or {}).get("caption") or "")[:REPLY_MAX]
    extra = {"tg_date": int(msg["date"])}     # Telegram's own send time: the age check
    if quoted:
        extra["reply_to"] = quoted
    return text, extra


def waiting_for(cfg: Config, now: float) -> str:
    """Why a run cannot start at once, or "" when it can."""
    state = cfg.state_dir
    if (state / "PAUSED").exists():
        return "alert-watch is paused (delete ~/.local/state/alert-watch/PAUSED to start it)"
    try:
        st = json.loads((state / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = {}
    if float(st.get("limit_until") or 0) > now:
        return "the Claude usage limit (it starts after the reset)"
    if float(st.get("login_until") or 0) > now:
        return "the Claude login (on the VM run `claude`, then /login)"
    if _dispatcher_busy(state):
        return "the run that is going now (it can take up to an hour)"
    return ""


def _dispatcher_busy(state: Path) -> bool:
    """The dispatcher's cron lock is held: a pass, maybe a run, is going now."""
    import fcntl
    try:
        with open(state / "cron.lock", "a") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(fh, fcntl.LOCK_UN)
    except OSError:
        pass
    return False


def ack_text(cfg: Config, now: float, ids: list[str] | None = None) -> str:
    why = waiting_for(cfg, now)
    what = (" and ".join(ids) if ids else "")
    if why:
        return f"Got it. {what + ' waits' if what else 'It waits'} for {why}."
    if what:
        return f"Got it. {what} {'starts' if len(ids) == 1 else 'start'} soon."
    return "Got it. Working on it."


HELP = ("Reply yes A7 to approve A7, no A7 to close it, more A7 for the details, "
        "or list to see what waits on you. Any other words go to alert-watch as your instruction.")
_WORD_CMDS = {"list": "list", "status": "list", "open": "list", "asks": "list",
              "help": "help", "?": "help"}
_CMD_RE = re.compile(r"^\s*(yes|no|more)\b(.*)$", re.IGNORECASE | re.DOTALL)
_FILLER_RE = re.compile(r"\band\b|[\s,.;:!?&+]", re.IGNORECASE)


def command(text: str) -> tuple[str, list[str]] | None:
    """("yes"|"no"|"more"|"list"|"help", ["A7", ...]) for a short command, else None
    (the text is an instruction for a run). Only ids and "and" may follow the word:
    "yes A7 but first check X" is an instruction, not a yes."""
    word = text.strip().lower().rstrip(" .!?") or text.strip()
    if word in _WORD_CMDS:
        return _WORD_CMDS[word], []
    m = _CMD_RE.match(text)
    if not m:
        return None
    rest = m.group(2)
    ids = [f"A{int(n)}" for n in asks.ID_RE.findall(rest)]
    if _FILLER_RE.sub("", asks.ID_RE.sub("", rest)):
        return None
    return m.group(1).lower(), list(dict.fromkeys(ids))


def _quoted_ids(state: Path, quoted: str) -> list[str]:
    """Open asks named in the note Rex replied to."""
    open_ids = {a["id"] for a in asks.open_asks(state) if a["status"] == asks.OPEN}
    return [i for i in dict.fromkeys(f"A{int(n)}" for n in asks.ID_RE.findall(quoted or "")) if i in open_ids]


def _runs_for_note(state: Path, quoted: str, now: float) -> list[dict]:
    """The runs whose note is the one Rex replied to (same text, spaces aside)."""
    want = " ".join(str(quoted or "").split())
    if not want:
        return []
    return [rec for rec in ledger.recent_runs(state, now, 24 * 14)
            if " ".join(str(rec.get("note_text") or "").split()) == want]


def _run(state: Path, run_id: str) -> dict:
    try:
        return json.loads((state / "runs" / f"{run_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}


def answer(cfg: Config, msg: dict, uid: int, cmd: tuple[str, list[str]], now: float) -> tuple[str, int] | None:
    """(the reply for Rex, how many inbox entries it made) for one command; None when
    it is not a command after all (a bare yes or no to a note with no ask)."""
    state = cfg.state_dir
    word, ids = cmd
    quoted = str(entry_fields(msg)[1].get("reply_to") or "")
    if word == "help":
        return HELP, 0
    if word == "list":
        return asks.list_text(state), 0
    if word == "more" and not ids:
        recs = _runs_for_note(state, quoted, now)
        if len(recs) == 1:
            return notes.details_text(recs[0]), 0
        ids = [a for a in dict.fromkeys(f"A{int(n)}" for n in asks.ID_RE.findall(quoted)) if asks.get(state, a)]
        if len(recs) > 1 and not ids:
            return "More than one run sent that same note, so I cannot tell which. Send more A7 (an ask's id).", 0
        if not ids:
            return "Reply more to a note, or send more A7 (the ask's id).", 0
    if word in ("yes", "no") and not ids:
        ids = _quoted_ids(state, quoted)
        if not ids:
            return None             # a plain answer to a run's question: it goes to a run
        if len(ids) > 1:
            return f"Which one? Send {word} A7 (the ask's id). Send list to see them.", 0
    lines, made, started = [], 0, []
    for aid in ids:
        if word == "more":
            ask = asks.get(state, aid)
            if not ask:
                lines.append(f"{aid} is not an ask I know.")
            else:
                lines.append(notes.details_text(_run(state, str(ask.get("run_id"))), ask))
        elif word == "no":
            ask, why = asks.decline(state, aid, now)
            lines.append(f"OK. {ask['id']} is closed." if ask else why)
        else:
            eid = f"tg-{uid}-{aid}"
            # 1. approve (saved), 2. queue the step. A crash between them is finished
            # when this same update is read again: approved_by names this yes.
            ask, why = asks.approve(state, aid, now, eid)
            if not ask:
                lines.append(why)
                continue
            if not inbox.seen(state, eid):
                # The step exactly as Rex read it, as his own "do it".
                inbox.add_entry(state, f"do it: {ask['step']}", SOURCE, eid=eid,
                                chat_id=str(msg["chat"]["id"]),
                                extra={"tg_date": int(msg["date"]), "ask_id": ask["id"]})
                made += 1
            started.append(ask["id"])
    if started:
        lines.insert(0, ack_text(cfg, now, started))
    return "\n".join(lines), made


def poll(cfg: Config, *, now: Callable[[], float] = time.time,
         get: Callable[[str, str, dict], dict | None] = telegram_get,
         send: Callable[[Config, str], str] = notes.send) -> int:
    t = now()
    if not cfg.rex_user_id:
        _log(t, "no rex_user_id in config.toml; not reading Telegram")
        return 0
    token = _token(cfg)
    if not token:
        _log(t, "no MeetTrack bot token (tg_env); not reading Telegram")
        return 0
    state = cfg.state_dir
    inbox.ensure_dirs(state)
    st = _load(state)
    if "offset" not in st:
        # First pass: skip what is waiting, so an old message never starts a run.
        data = get(token, "getUpdates", {"offset": -1, "timeout": 0})
        if data is None:
            _log(t, "getUpdates failed; trying again next minute")
            return 0
        last = max((u.get("update_id", 0) for u in data.get("result") or []), default=-1)
        st["offset"] = last + 1 if last >= 0 else 0
        _save(state, st)
        _log(t, f"first pass: skipped what was waiting (offset {st['offset']})")
        return 0
    params = {"timeout": 0, "allowed_updates": json.dumps(["message"])}
    if st["offset"]:
        params["offset"] = st["offset"]
    data = get(token, "getUpdates", params)
    if data is None:
        _log(t, "getUpdates failed; trying again next minute")
        return 0
    taken, replies = 0, []
    for upd in sorted(data.get("result") or [], key=lambda u: u.get("update_id", 0)):
        uid = upd.get("update_id")
        if not isinstance(uid, int):
            continue
        msg, why = keep(upd, cfg, t)
        cmd = command(msg["text"]) if msg else None
        handled = answer(cfg, msg, uid, cmd, t) if cmd else None
        if handled:
            reply, made = handled
            _log(t, f"update {uid}: Rex's {cmd[0]} {' '.join(cmd[1])}".rstrip())
            if reply:
                replies.append(reply)
        elif msg:
            eid = f"tg-{uid}"
            if not inbox.seen(state, eid):
                text, extra = entry_fields(msg)
                inbox.add_entry(state, text, SOURCE, eid=eid, chat_id=str(msg["chat"]["id"]),
                                extra=extra)
                taken += 1
                _log(t, f"update {uid}: Rex's message is in the inbox as {eid}")
        else:
            _log(t, f"update {uid}: skipped ({why})")
        st["offset"] = uid + 1     # only after the entry is on disk
        _save(state, st)
    if taken:
        replies.append(ack_text(cfg, t))
    for reply in replies:
        _send(cfg, send, reply, t)   # best effort: what Rex sent is already handled
    return 0


def _send(cfg: Config, send, text: str, now: float) -> None:
    try:
        send(cfg, text)
    except Exception as exc:         # noqa: BLE001
        _log(now, f"a reply was not sent ({type(exc).__name__})")


def remind(cfg: Config, now: float, send) -> None:
    def deliver(text: str) -> str:
        try:
            return send(cfg, text)
        except Exception as exc:     # noqa: BLE001
            _log(now, f"the reminder was not sent ({type(exc).__name__})")
            return "failed"
    try:
        text = asks.reminder(cfg, now, deliver)
    except (OSError, ValueError) as exc:
        _log(now, f"reminder check failed ({type(exc).__name__})")
        return
    if text:
        _log(now, "sent the reminder for open asks")


def main(argv: list[str] | None = None) -> int:
    cfg = load_config()
    rc = poll(cfg)
    remind(cfg, time.time(), notes.send)
    return rc


if __name__ == "__main__":
    sys.exit(main())
