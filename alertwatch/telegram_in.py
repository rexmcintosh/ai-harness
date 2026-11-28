"""Rex's Telegram messages to the MeetTrack bot become alert-watch runs.

Cron runs this every minute, under its own lock (not the dispatcher's: that lock
is held for a whole run, up to an hour). One pass:

1. Read new updates from the bot (getUpdates, no wait). The first pass ever only
   skips what is already waiting, so an old message never starts a run.
2. Keep a message only when all of these hold: a new text message (not an edit),
   from Rex's user id, in a private chat that is in watch_chats, and not older
   than reply_max_age_s. Everything else is skipped, and its text is never logged.
3. Write each kept message to the inbox (source "rex-telegram"), with the note it
   replies to, if any. Only then move the offset past it.
4. Tell Rex it arrived, and whether a run can start now or what it waits for.

The dispatcher runs a Rex message alone, before any report, with his words as the
instruction (POLICY.md, "Messages from Rex").
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from . import inbox, notes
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


def ack_text(cfg: Config, now: float) -> str:
    why = waiting_for(cfg, now)
    if why:
        return f"alert-watch: got your message. It waits for {why}."
    return "alert-watch: got your message. A run starts on it soon, usually within 2 minutes."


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
    taken = 0
    for upd in sorted(data.get("result") or [], key=lambda u: u.get("update_id", 0)):
        uid = upd.get("update_id")
        if not isinstance(uid, int):
            continue
        msg, why = keep(upd, cfg, t)
        if msg:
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
        try:
            send(cfg, ack_text(cfg, t))   # best effort: the message is already in the inbox
        except Exception as exc:         # noqa: BLE001
            _log(t, f"the ack was not sent ({type(exc).__name__})")
    return 0


def main(argv: list[str] | None = None) -> int:
    return poll(load_config())


if __name__ == "__main__":
    sys.exit(main())
