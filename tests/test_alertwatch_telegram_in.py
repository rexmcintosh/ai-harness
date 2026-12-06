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
    assert sent == ["Got it. Working on it."]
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
    assert ti.ack_text(cfg, time.time()) == "Got it. Working on it."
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
    assert len(inbox_entries(cfg)) == 1 and "reply was not sent" in capsys.readouterr().out



# --- asks: yes / no / more / list, and the reminder ---------------------------

from alertwatch import asks, ledger, notes  # noqa: E402


def started(cfg, bot_updates):
    """The first pass (skips what waits), then a pass that reads bot_updates."""
    run(cfg, Bot([msg(1, "old")]))
    return Bot(bot_updates)


def add_ask(cfg, step="Set events 1-5 of meet 11850 back to MIXED.", run_id="r1", now=None, about=None):
    # One open ask per topic: each step gets its own topic unless the test names one.
    return asks.add(cfg.state_dir, [{"ask": step, "about": about or step[:40]}], run_id, now or time.time())[0]


@pytest.mark.parametrize("text,want", [
    ("yes A7", ("yes", ["A7"])), ("yes A7?", ("yes", ["A7"])), ("?", ("help", [])), ("Yes a7 and A8", ("yes", ["A7", "A8"])), ("no A7.", ("no", ["A7"])),
    ("more A7", ("more", ["A7"])), ("more", ("more", [])), ("yes", ("yes", [])), ("List", ("list", [])),
    ("help", ("help", [])), ("yes A7 but check the logs first", None), ("no, leave it", None),
    ("do it: restart 11002", None), ("what is running now?", None)])
def test_commands(text, want):
    assert ti.command(text) == want


def test_yes_puts_the_exact_step_in_the_inbox_as_rex_do_it(cfg):
    a = add_ask(cfg)
    sent = run(cfg, started(cfg, [msg(2, f"yes {a['id'].lower()}")]))
    (e,) = inbox_entries(cfg)
    assert e["text"] == "do it: Set events 1-5 of meet 11850 back to MIXED."
    assert e["source"] == ti.SOURCE and e["ask_id"] == a["id"] and e["tg_date"]
    assert asks.get(cfg.state_dir, a["id"])["status"] == "approved"
    assert sent == [f"Got it. {a['id']} starts soon."]
    from alertwatch.dispatch import rex_may_write
    assert rex_may_write(e)


def test_yes_to_an_ask_that_is_not_open_starts_nothing(cfg):
    a = add_ask(cfg)
    asks.decline(cfg.state_dir, a["id"], time.time())
    sent = run(cfg, started(cfg, [msg(2, f"yes {a['id']}"), msg(3, "yes A99")]))
    assert inbox_entries(cfg) == []
    assert sent == [f"{a['id']} is not open (you said no).", "A99 is not an ask I know."]


def test_the_same_yes_read_twice_makes_one_entry(cfg):
    a = add_ask(cfg)
    bot = started(cfg, [msg(2, f"yes {a['id']}")])
    run(cfg, bot)
    st = json.loads((cfg.state_dir / ti.STATE_FILE).read_text())
    st["offset"] = 2                              # as if the pass died before saving
    (cfg.state_dir / ti.STATE_FILE).write_text(json.dumps(st))
    run(cfg, bot)
    assert len(inbox_entries(cfg)) == 1


def test_no_closes_and_bare_yes_uses_the_one_ask_in_the_note(cfg):
    a, b = add_ask(cfg), add_ask(cfg, "Merge the 9 Coruche stub swimmers.")
    note = f"x\n\n{a['id']}  step\n\nReply: yes {a['id']}"
    sent = run(cfg, started(cfg, [msg(2, f"no {b['id']}"), msg(3, "yes", reply=note)]))
    assert sent[0] == f"OK. {b['id']} is closed." and sent[1] == f"Got it. {a['id']} starts soon."
    assert asks.get(cfg.state_dir, b["id"])["status"] == "declined"


def test_bare_yes_with_two_asks_in_the_note_asks_which(cfg):
    a, b = add_ask(cfg), add_ask(cfg, "other")
    sent = run(cfg, started(cfg, [msg(2, "yes", reply=f"{a['id']} x\n{b['id']} y")]))
    assert sent == ["Which one? Send yes A7 (the ask's id). Send list to see them."]
    assert inbox_entries(cfg) == []


def test_more_sends_the_details_of_an_ask_and_of_a_note(cfg):
    rec = {"run_id": "r1", "started_at": time.time(), "status": "ok", "session_id": "s1",
           "result": {"note": "short", "details": "Saw: the whole story."}, "note_text": "short\n\nA1  x"}
    (cfg.state_dir / "runs").mkdir(parents=True, exist_ok=True)
    ledger.write_run(cfg.state_dir, rec)
    a = add_ask(cfg, run_id="r1")
    sent = run(cfg, started(cfg, [msg(2, f"more {a['id']}"), msg(3, "more", reply="short\n\nA1 x")]))
    assert sent[0].startswith(f"{a['id']}  Set events") and "Saw: the whole story." in sent[0]
    assert "claude --resume s1" in sent[1] and "Saw: the whole story." in sent[1]
    assert inbox_entries(cfg) == []


def test_list_shows_what_waits(cfg):
    a = add_ask(cfg)
    assert run(cfg, started(cfg, [msg(2, "list")])) == [
        f"Waiting on you:\n{a['id']}  Set events 1-5 of meet 11850 back to MIXED.\n"
        f"Reply yes {a['id']} or no {a['id']}. Reply more {a['id']} for details."]


def rem(cfg, t, status="accepted"):
    return asks.reminder(cfg, t, lambda text: status)


def _lisbon(h):
    import datetime as dt
    return dt.datetime(2026, 11, 30, h, 0, tzinfo=asks.TZ).timestamp()


def test_reminder_timing_quiet_hours_and_expiry(cfg):
    t0 = _lisbon(9)
    a = add_ask(cfg, now=t0)
    assert rem(cfg, t0 + 3600) is None                    # not yet 2 h
    text = rem(cfg, t0 + 7200)
    assert text.startswith("Reminder.\nWaiting on you:\n" + a["id"])
    assert rem(cfg, t0 + 7200 + 3600 * 6) is None         # one a day (2026-12-06)
    assert rem(cfg, _lisbon(23)) is None                  # quiet hours, though due
    assert rem(cfg, _lisbon(9) + 86400).startswith("Reminder.\nWaiting on you:")
    closed = rem(cfg, t0 + cfg.ask_max_age_s + 3600 * 3)
    assert closed.endswith(f"Closed with no answer: {a['id']}. Sent to the Chief of Staff.")
    assert asks.get(cfg.state_dir, a["id"])["status"] == "expired"


def test_the_same_open_step_is_not_asked_again(cfg):
    add_ask(cfg, about="Coruche")
    step = "Set events 1-5 of meet 11850 back to MIXED."
    assert asks.add(cfg.state_dir, [{"ask": step, "about": "Coruche"}], "r2", time.time()) == []
    assert len(asks.open_asks(cfg.state_dir)) == 1


def test_old_plain_needs_lines_lose_their_send_do_it_wrapper():
    assert asks.normalize("Urgent: the labels are wrong. Send: do it: set events 1-5 to MIXED") == (
        "set events 1-5 to MIXED", "")


def test_an_approved_ask_whose_run_vanished_is_uncertain_not_unanswered(cfg):
    t0 = _lisbon(9)
    a = add_ask(cfg, now=t0)
    asks.approve(cfg.state_dir, a["id"], t0, "tg-1-A1")
    assert rem(cfg, t0 + 7200) is None                    # approved: no reminder
    text = rem(cfg, t0 + cfg.ask_max_age_s + 3600 * 3)
    assert "no answer" not in text and text.startswith(f"{a['id']} did not finish")
    assert asks.get(cfg.state_dir, a["id"])["status"] == "uncertain"
    asks.finish(cfg.state_dir, [a["id"]], True, "late-run", t0)   # a late result still counts
    assert asks.get(cfg.state_dir, a["id"])["status"] == "done"


def test_a_yes_that_never_started_is_taken_back_and_opened_again(cfg):
    t0 = time.time()
    a = add_ask(cfg, now=t0)
    run(cfg, started(cfg, [msg(2, f"yes {a['id']}")]))
    assert len(inbox_entries(cfg)) == 1                    # waiting: alert-watch is down
    later = t0 + cfg.ask_max_age_s + 3600
    if asks.quiet(cfg, later):
        later += 12 * 3600
    text = rem(cfg, later)
    assert inbox_entries(cfg) == []
    assert asks.get(cfg.state_dir, a["id"])["status"] == "open"
    assert f"{a['id']} never started because alert-watch was down" in text


def test_a_reminder_that_was_not_sent_is_tried_again(cfg):
    t0 = _lisbon(9)
    a = add_ask(cfg, now=t0)
    assert rem(cfg, t0 + 7200, "failed") is None
    assert rem(cfg, t0 + 7260).startswith("Reminder.\nWaiting on you:\n" + a["id"])


def test_open_asks_share_one_reminder(cfg):
    # Until 2026-12-06 each ask had its own clock, so two asks meant two reminders.
    t0 = _lisbon(9)
    a = add_ask(cfg, now=t0)
    b = add_ask(cfg, "Merge the 9 Coruche stub swimmers.", now=t0 + 3600)
    first = rem(cfg, t0 + 7200)
    assert a["id"] in first and b["id"] in first
    assert rem(cfg, t0 + 3600 + 7200) is None


def test_more_on_a_note_two_runs_sent_does_not_guess(cfg):
    (cfg.state_dir / "runs").mkdir(parents=True, exist_ok=True)
    for rid in ("r1", "r2"):
        ledger.write_run(cfg.state_dir, {"run_id": rid, "started_at": time.time(), "status": "ok",
                                         "result": {"note": "same"}, "note_text": "same"})
    sent = run(cfg, started(cfg, [msg(2, "more", reply="same")]))
    assert sent == ["More than one run sent that same note, so I cannot tell which. Send more A7 (an ask's id)."]


def test_a_crash_between_the_yes_and_its_entry_is_finished_on_replay(cfg, monkeypatch):
    a = add_ask(cfg)
    bot = started(cfg, [msg(2, f"yes {a['id']}")])
    real = inbox.add_entry

    def crash(*args, **kw):
        raise KeyboardInterrupt
    monkeypatch.setattr(inbox, "add_entry", crash)
    with pytest.raises(KeyboardInterrupt):
        run(cfg, bot)
    assert asks.get(cfg.state_dir, a["id"])["status"] == "approved" and inbox_entries(cfg) == []
    monkeypatch.setattr(inbox, "add_entry", real)
    sent = run(cfg, bot)                                   # the offset was not saved: read again
    (e,) = inbox_entries(cfg)
    assert e["ask_id"] == a["id"] and sent == [f"Got it. {a['id']} starts soon."]


def test_a_yes_from_another_message_does_not_reuse_an_approved_ask(cfg):
    a = add_ask(cfg)
    run(cfg, started(cfg, [msg(2, f"yes {a['id']}")]))
    sent = run(cfg, Bot([msg(3, f"yes {a['id']}")]))
    assert len(inbox_entries(cfg)) == 1
    assert sent == [f"{a['id']} is not open (you said yes; a run is on it)."]


def test_an_ask_expires_at_night_and_is_told_in_the_morning(cfg):
    t0 = _lisbon(21) - cfg.ask_max_age_s
    a = add_ask(cfg, now=t0)
    with asks.locked(cfg.state_dir) as data:                     # already reminded
        asks.find(data, a["id"]).update(reminders=3, last_reminded_at=_lisbon(21))
    assert rem(cfg, _lisbon(23)) is None
    assert asks.get(cfg.state_dir, a["id"])["status"] == "expired"
    assert rem(cfg, _lisbon(9) + 86400) == f"Closed with no answer: {a['id']}. Sent to the Chief of Staff."
    assert rem(cfg, _lisbon(10) + 86400) is None


def test_long_details_keep_the_resume_line():
    rec = {"session_id": "s1", "result": {"note": "n", "details": "x" * 9000}}
    text = notes.details_text(rec)
    assert len(text) <= notes.DETAILS_MAX and text.endswith("claude --resume s1  (in ~/projects)")



def test_a_step_too_long_is_refused_not_cut():
    assert asks.normalize("x" * (asks.STEP_MAX + 1)) is None
    assert asks.too_long(["x" * (asks.STEP_MAX + 1), "fine"]) == 1


def test_a_long_reminder_counts_the_rest_instead_of_a_second_message(cfg):
    t0 = _lisbon(9)
    made = [add_ask(cfg, f"step {i}", now=t0) for i in range(asks.REMINDER_MAX + 2)]
    first = rem(cfg, t0 + 7200)
    assert made[-1]["id"] not in first and "and 2 more: reply list." in first
    assert rem(cfg, t0 + 7260) is None


def test_a_crashed_run_gives_back_the_asks_it_closed(cfg):
    a = add_ask(cfg)
    asks.close(cfg.state_dir, [{"id": a["id"], "why": "replaced"}], "dead", time.time())
    asks.drop_run(cfg.state_dir, "dead", time.time())
    assert asks.get(cfg.state_dir, a["id"])["status"] == "open"


def test_a_bare_yes_to_a_note_with_no_ask_goes_to_a_run(cfg):
    sent = run(cfg, started(cfg, [msg(2, "yes", reply="Should I restart 11002 now?")]))
    (e,) = inbox_entries(cfg)
    assert e["text"] == "yes" and e["reply_to"] == "Should I restart 11002 now?"
    assert sent == ["Got it. Working on it."]
