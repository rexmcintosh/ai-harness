"""alertwatch/telegram_in.py with a fake Bot API. No network, no Telegram."""
import dataclasses
import json
import time

import pytest

from alertwatch import inbox, telegram_in as ti
from alertwatch.config import load_config

REX = 7735693897


@pytest.fixture
def cfg(tmp_path):
    tok = tmp_path / "telegram.env"
    tok.write_text("TELEGRAM_BOT_TOKEN=123:abc\n")
    c = load_config(env={"ALERT_WATCH_STATE": str(tmp_path / "state"), "ALERT_WATCH_TG_ENV": str(tok)})
    return c


def msg(uid, text="do it: restart 11002", *, sender=REX, chat=REX, chat_type="private",
        age=60, reply=None, key="message"):
    m = {"message_id": uid, "date": int(time.time() - age), "text": text,
         "from": {"id": sender, "is_bot": False}, "chat": {"id": chat, "type": chat_type}}
    if reply is not None:
        m["reply_to_message"] = {"message_id": 1, "text": reply}
    return {"update_id": uid, key: m}


class Bot:
    def __init__(self, updates):
        self.updates, self.calls = updates, []

    def __call__(self, token, method, params):
        self.calls.append((method, dict(params)))
        off = params.get("offset")
        if off == -1:
            return {"ok": True, "result": self.updates[-1:]}
        return {"ok": True, "result": [u for u in self.updates if off is None or u["update_id"] >= off]}


def run(cfg, bot, sent=None):
    sent = [] if sent is None else sent
    ti.poll(cfg, get=bot, send=lambda c, t: sent.append(t) or "accepted")
    return sent


def inbox_entries(cfg):
    return [json.loads(p.read_text()) for p in sorted((cfg.state_dir / "inbox").glob("*.json"))]


def test_first_pass_skips_what_is_waiting(cfg):
    bot = Bot([msg(5, "an old do it")])
    assert run(cfg, bot) == []
    assert inbox_entries(cfg) == []
    assert json.loads((cfg.state_dir / ti.STATE_FILE).read_text())["offset"] == 6


def test_rex_reply_lands_in_the_inbox_with_the_note_and_is_acked(cfg):
    run(cfg, Bot([]))                                   # first pass, nothing waiting
    bot = Bot([msg(7, "do it: merge it", reply="alert-watch: Mealhada relay\nOpen the run: claude --resume s1")])
    sent = run(cfg, bot)
    (e,) = inbox_entries(cfg)
    assert e["id"] == "tg-7" and e["source"] == "rex-telegram" and e["chat_id"] == str(REX)
    assert e["text"] == "do it: merge it"
    assert e["reply_to"].startswith("alert-watch: Mealhada relay")
    assert sent == ["alert-watch: got your message. A run starts on it soon, usually within 2 minutes."]
    assert abs(e["tg_date"] - time.time()) < 120
    assert json.loads((cfg.state_dir / ti.STATE_FILE).read_text())["offset"] == 8
    sent = run(cfg, bot)                                # the same update again: no copy
    assert len(inbox_entries(cfg)) == 1


@pytest.mark.parametrize("update,why", [
    (msg(9, sender=111), "not from Rex"),
    (msg(9, chat=-100123, chat_type="group"), "not Rex's private chat"),
    (msg(9, chat=222), "not Rex's private chat"),
    (msg(9, age=7 * 3600), "older than"),
    (msg(9, key="edited_message"), "not a new message"),
    (msg(9, text="   "), "no text"),
])
def test_everything_else_is_skipped_and_its_text_never_logged(cfg, capsys, update, why):
    run(cfg, Bot([]))
    m = update["message" if "message" in update else "edited_message"]
    if m["text"].strip():
        m["text"] += " SECRET-WORDS"
    sent = run(cfg, Bot([update]))
    assert inbox_entries(cfg) == [] and sent == []
    out = capsys.readouterr().out
    assert why in out and "SECRET-WORDS" not in out
    assert json.loads((cfg.state_dir / ti.STATE_FILE).read_text())["offset"] == 10


def test_a_bot_from_rexs_id_is_still_skipped(cfg):
    run(cfg, Bot([]))
    u = msg(3)
    u["message"]["from"]["is_bot"] = True
    run(cfg, Bot([u]))
    assert inbox_entries(cfg) == []


def test_a_failed_read_moves_nothing(cfg):
    run(cfg, Bot([]))
    ti.poll(cfg, get=lambda *a: None, send=lambda c, t: "accepted")
    assert json.loads((cfg.state_dir / ti.STATE_FILE).read_text())["offset"] == 0


def test_ack_says_what_the_message_waits_for(cfg):
    inbox.ensure_dirs(cfg.state_dir)
    (cfg.state_dir / "PAUSED").write_text("x")
    assert "paused" in ti.ack_text(cfg, time.time())
    (cfg.state_dir / "PAUSED").unlink()
    (cfg.state_dir / "batch" / "r1").mkdir(parents=True)   # a leftover batch is no proof
    assert "usually within 2 minutes" in ti.ack_text(cfg, time.time())
    import fcntl
    with open(cfg.state_dir / "cron.lock", "w") as fh:     # the dispatcher holds its lock
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert "run that is going now" in ti.ack_text(cfg, time.time())


def test_no_token_or_no_rex_id_reads_nothing(cfg, tmp_path):
    bot = Bot([msg(1)])
    ti.poll(dataclasses.replace(cfg, tg_env=str(tmp_path / "missing")), get=bot, send=lambda c, t: "x")
    ti.poll(dataclasses.replace(cfg, rex_user_id=""), get=bot, send=lambda c, t: "x")
    assert bot.calls == []


def test_the_api_error_never_shows_the_token(monkeypatch):
    def boom(url, timeout):
        raise OSError(f"cannot open {url}")
    monkeypatch.setattr(ti.urllib.request, "urlopen", boom)
    assert ti.telegram_get("123:SECRET", "getUpdates", {}) is None


def test_a_failed_ack_does_not_crash_the_pass(cfg, capsys):
    run(cfg, Bot([]))
    def boom(c, t):
        raise OSError("no tg-send")
    ti.poll(cfg, get=Bot([msg(4)]), send=boom)
    assert len(inbox_entries(cfg)) == 1 and "ack was not sent" in capsys.readouterr().out
