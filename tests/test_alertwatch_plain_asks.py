"""Plain asks (30 Nov 2026): Rex found the first Telegram exchange confusing. A
branch name as the ask, a chain of asks on one topic, "A1 was not done, open
again" beside "Closed: A1", his "Yes A1 and yes A2" not read as a yes, and a
reminder half an hour after a note that named the ask. These tests hold each fix,
and the last one replays that exchange."""
import datetime as dt
import json
import time

import pytest

from alertwatch import asks, dispatch, notes, telegram_in as ti
from alertwatch.config import load_config

REX = 7735693897


@pytest.fixture
def cfg(tmp_path):
    tok = tmp_path / "telegram.env"
    tok.write_text("TELEGRAM_BOT_TOKEN=123:abc\n")
    c = load_config(env={"ALERT_WATCH_STATE": str(tmp_path / "state"), "ALERT_WATCH_TG_ENV": str(tok)})
    (c.state_dir / "inbox").mkdir(parents=True)
    (c.state_dir / "runs").mkdir()
    return c


def _msg(text, when):
    return {"message_id": 9, "date": int(when), "text": text, "from": {"id": REX, "is_bot": False},
            "chat": {"id": REX, "type": "private"}}


# --- what Rex reads ---------------------------------------------------------------

def test_rex_reads_the_plain_line_and_more_shows_the_step(cfg):
    (a,) = asks.add(cfg.state_dir, [{"ask": "Put the Coruche gender fix live",
                                     "step": "Merge branch alertwatch/r1-sex into splash_poller main.",
                                     "about": "Coruche reader", "changes": ["code"]}], "r1", time.time())
    assert asks.line(a) == f"{a['id']}  Put the Coruche gender fix live (code change)."
    assert a["step"] == "Merge branch alertwatch/r1-sex into splash_poller main."
    assert f"The exact step: {a['step']}" in notes.details_text({}, a)


@pytest.mark.parametrize("say", [
    "Merge branch alertwatch/20261129T192401Z-81188b-sex-column into main",
    "Fix parser.py", "Revert 1a2b3c4d", "Run `restart 11850`", "x" * 101, "",
    "Merge branch hotfix into main", "Fix worker.ts", "Restart the pid"])
def test_a_plain_line_that_looks_like_code_is_replaced(say):
    assert asks.say_line(say, "do it", "Coruche reader") == "Approve the next Coruche reader step."


def test_plain_words_and_numbers_stay():
    assert asks.say_line("Set events 1-5 of meet 11850 back to MIXED", "x", "t") == \
        "Set events 1-5 of meet 11850 back to MIXED."


def test_a_new_ask_that_does_not_name_its_changes_says_so(cfg):
    (a,) = asks.add(cfg.state_dir, [{"ask": "Tidy up", "step": "Do the thing.", "about": "t"}], "r1",
                    time.time())
    assert a["say"] == "Tidy up (other change)."
    (b,) = asks.add(cfg.state_dir, [{"ask": "Look again", "step": "Look again.", "about": "u",
                                     "changes": []}], "r1", time.time())
    assert b["say"] == "Look again."


def test_database_words_in_the_step_get_the_tag():
    assert asks.say_line("Merge the copies", "Merge the 9 Coruche stub swimmers.", "t", []) == \
        "Merge the copies (database change)."
    assert asks.say_line("Backfill", "Backfill Tabuaco 11708 results.", "t", []) == "Backfill (database change)."


@pytest.mark.parametrize("step", [
    "Make the result header match need a whole Masc or Fem word.",
    "Make a 0-row result list an error so the tick retries it.",
    "Run df -h / and report the top folders, delete nothing."])
def test_code_and_read_only_steps_get_no_database_tag(step):
    assert "database" not in asks.say_line("Do it", step, "t", [])


@pytest.mark.parametrize("say", ["Rank boys/girls apart in the main pool", "Check the 50m/100m results"])
def test_plain_english_with_a_slash_or_main_stays(say):
    assert asks.say_line(say, "x", "t", []) == say + "."


def test_tags_name_every_kind_of_change():
    step = "Merge the fix branch into main, restart the 11850 writer, then merge the 9 stub swimmers."
    assert asks.say_line("Put the fix live", step, "t") == \
        "Put the fix live (code change, restart, database change)."
    assert asks.say_line("Fix the labels", "Set events 1-5 to MIXED.", "t", ["database"]) == \
        "Fix the labels (database change)."
    assert asks.say_line("Fix the labels", "Set events 1-5 to MIXED.", "t", "database") == \
        "Fix the labels (database change)."
    assert asks.say_line("Fix it", "Do it.", "t", ["dns"]) == "Fix it (other change)."


def test_an_ask_saved_before_plain_lines_still_shows(cfg):
    old = {"id": "A2", "step": "Merge branch alertwatch/x into main, then restart the 4 live writers.",
           "about": "Coruche reader", "status": "open"}
    assert asks.line(old) == "A2  Approve the next Coruche reader step (code change, restart)."


# --- one open ask per topic -----------------------------------------------------------

def test_a_new_ask_replaces_the_open_ask_on_its_topic(cfg):
    st, now = cfg.state_dir, time.time()
    (a,) = asks.add(st, [{"ask": "Merge the fix.", "about": "Coruche reader"}], "r1", now)
    (b,) = asks.add(st, [{"ask": "Move the stray files, then merge the fix.", "about": "coruche READER"}],
                    "r2", now)
    assert asks.get(st, a["id"])["status"] == "replaced"
    assert [x["id"] for x in asks.open_asks(st)] == [b["id"]]
    assert asks.state_words(asks.get(st, a["id"])) == f"{b['id']} replaced it"


def test_two_asks_on_one_topic_in_one_run_leave_one(cfg):
    made = asks.add(cfg.state_dir, [{"ask": "First.", "about": "t"}, {"ask": "Second.", "about": "t"}],
                    "r1", time.time())
    assert [a["step"] for a in made] == ["Second."]
    assert [a["step"] for a in asks.open_asks(cfg.state_dir)] == ["Second."]


def test_an_approved_ask_is_not_replaced_by_a_new_ask(cfg):
    st, now = cfg.state_dir, time.time()
    (a,) = asks.add(st, [{"ask": "Merge the fix.", "about": "t"}], "r1", now)
    asks.approve(st, a["id"], now, "tg-1")
    asks.add(st, [{"ask": "Something else.", "about": "t"}], "r2", now)
    assert asks.get(st, a["id"])["status"] == "approved"


def test_asks_with_no_topic_never_replace_each_other(cfg):
    asks.add(cfg.state_dir, ["One.", "Two."], "r1", time.time())
    assert len(asks.open_asks(cfg.state_dir)) == 2


def test_a_crashed_run_gives_back_the_ask_its_new_ask_replaced(cfg):
    st, now = cfg.state_dir, time.time()
    (a,) = asks.add(st, [{"ask": "Merge the fix.", "about": "t"}], "r1", now)
    asks.add(st, [{"ask": "Other.", "about": "t"}], "dead", now)
    asks.drop_run(st, "dead", now)
    back = asks.get(st, a["id"])
    assert back["status"] == "open" and not back.get("replaced_by")
    assert [x["id"] for x in asks.open_asks(st)] == [a["id"]]


def test_a_yes_run_that_asks_again_on_the_topic_replaces_the_old_ask(cfg):
    st, now = cfg.state_dir, time.time()
    (a,) = asks.add(st, [{"ask": "Fix the reader.", "about": "Coruche reader"}], "r0", now)
    asks.approve(st, a["id"], now, "tg-1-A1")
    rec = {"run_id": "r1", "status": "ok", "yes": {a["id"]: "tg-1-A1"},
           "result": {"note": "Fix ready, not live.", "entries": [{"id": "tg-1-A1", "verdict": "needs_rex"}]}}
    rec["asks"] = asks.add(st, [{"ask": "Put it live", "step": "Merge it.", "about": "Coruche reader"}], "r1", now)
    rec["asks_kept"] = dispatch._yes_not_done(rec)
    rec["asks_again"] = asks.kept_for_note(st, rec["asks_kept"])
    text = notes.run_note(rec)
    dispatch._settle_asks(st, rec, now)
    assert rec["asks_again"] == [] and a["id"] not in text
    assert asks.get(st, a["id"])["status"] == "replaced"
    assert [x["id"] for x in asks.open_asks(st)] == [rec["asks"][0]["id"]]


def test_a_yes_run_that_stops_short_with_no_new_ask_shows_the_ask_again(cfg):
    st, now = cfg.state_dir, time.time()
    (a,) = asks.add(st, [{"ask": "Fix the reader.", "about": "Coruche reader"}], "r0", now)
    asks.approve(st, a["id"], now, "tg-1-A1")
    rec = {"run_id": "r1", "status": "ok", "yes": {a["id"]: "tg-1-A1"}, "asks": [],
           "result": {"note": "Could not do it.", "entries": [{"id": "tg-1-A1", "verdict": "needs_rex"}]}}
    rec["asks_again"] = asks.kept_for_note(st, dispatch._yes_not_done(rec))
    assert notes.run_note(rec) == (f"Could not do it.\n\nWaiting on you:\n{a['id']}  Fix the reader.\n"
                                   f"Reply yes {a['id']} or no {a['id']}. Reply more {a['id']} for details.")
    dispatch._settle_asks(st, rec, now)
    assert asks.get(st, a["id"])["status"] == "open"


# --- several answers in one message -------------------------------------------------

@pytest.mark.parametrize("text,want", [
    ("Yes A1 and yes A2", ("yes", ["A1", "A2"])),
    ("yes to A2", ("yes", ["A2"])),
    ("Yes to both A1 and A2", ("yes", ["A1", "A2"])),
    ("yes A1, no A2", [("yes", ["A1"]), ("no", ["A2"])]),
    ("yes A1. more A2", [("yes", ["A1"]), ("more", ["A2"])]),
    ("yes A1 no A1", None),
    ("yes A1 and yes", None),
    ("no thanks", None),
    ("yes, A1 looks fine", None),
    ("yes A1 & A2!", ("yes", ["A1", "A2"])),
    ("yes, no A2", None),               # a bare word among several: not clear
    ("yes A1 and no", None),
])
def test_one_message_may_hold_several_answers(text, want):
    assert ti.command(text) == want


def test_yes_to_two_asks_starts_both(cfg):
    st, now = cfg.state_dir, time.time()
    made = asks.add(st, [{"ask": "One.", "about": "a"}, {"ask": "Two.", "about": "b"}], "r1", now)
    reply, n = ti.answer(cfg, _msg("Yes A1 and yes A2", now), 5, ti.command("Yes A1 and yes A2"), now)
    assert n == 2 and reply == "Got it. A1 and A2 start soon."
    assert {a["id"]: a["status"] for a in asks.open_asks(st)} == {m["id"]: "approved" for m in made}


def test_a_yes_and_a_no_in_one_message(cfg):
    st, now = cfg.state_dir, time.time()
    asks.add(st, [{"ask": "One.", "about": "a"}, {"ask": "Two.", "about": "b"}], "r1", now)
    reply, n = ti.answer(cfg, _msg("yes A1, no A2", now), 5, ti.command("yes A1, no A2"), now)
    assert n == 1 and reply == "Got it. A1 starts soon.\nOK. A2 is closed."
    assert asks.get(st, "A2")["status"] == "declined"


# --- no reminder right after a message that named the ask ------------------------------

def _lisbon(h):
    return dt.datetime(2026, 11, 30, h, 0, tzinfo=asks.TZ).timestamp()


def test_a_note_that_names_an_ask_restarts_its_reminder_clock(cfg):
    t0 = _lisbon(9)
    (a,) = asks.add(cfg.state_dir, [{"ask": "One.", "about": "a"}], "r1", t0)
    asks.shown(cfg.state_dir, f"Say yes {a['id']} again.", t0 + 7000)
    assert asks.reminder(cfg, t0 + 7200, lambda t: "accepted") is None
    assert a["id"] in asks.reminder(cfg, t0 + 7000 + 7200, lambda t: "accepted")


def test_a_bot_reply_that_names_an_ask_counts_as_shown(cfg):
    t0 = time.time()
    (a,) = asks.add(cfg.state_dir, [{"ask": "One.", "about": "a"}], "r1", t0 - 7000)
    ti._send(cfg, lambda c, t: "accepted", asks.list_text(cfg.state_dir), t0)
    assert asks.get(cfg.state_dir, a["id"])["last_reminded_at"] == t0


def test_a_failed_send_does_not_count_as_shown(cfg):
    t0 = time.time()
    (a,) = asks.add(cfg.state_dir, [{"ask": "One.", "about": "a"}], "r1", t0 - 7000)
    ti._send(cfg, lambda c, t: "failed", asks.list_text(cfg.state_dir), t0)
    assert asks.get(cfg.state_dir, a["id"])["last_reminded_at"] is None


# --- the 29 Nov exchange, replayed ----------------------------------------------------

def test_replay_of_the_29_nov_exchange(cfg):
    st = cfg.state_dir
    T = lambda h, m: dt.datetime(2026, 11, 29, h, m, tzinfo=dt.timezone.utc).timestamp()  # noqa: E731
    asks.add(st, [{"ask": "Save Coruche ResultList_12.pdf as a test file, then fix the PDF reader so the "
                          "M or F letter after a name is read as gender, not part of the name.",
                   "about": "Coruche reader"}], "manual-20261129", T(19, 12))
    asks.approve(st, "A1", T(19, 22), "tg-1-A1")
    # The 19:24 run's real result: A1 not done (the merge was refused) and a new ask.
    rec = {"run_id": "r1924", "status": "ok", "yes": {"A1": "tg-1-A1"},
           "result": {"note": "Coruche reader fix is ready and tested, but not live.",
                      "entries": [{"id": "tg-1-A1", "verdict": "needs_rex"}]}}
    rec["asks"] = asks.add(st, [{"ask": "Merge branch alertwatch/20261129T192401Z-81188b-sex-column into "
                                        "splash_poller main, then restart the 4 live writers, Coruche first.",
                                 "about": "Coruche reader"}], "r1924", T(19, 40))
    rec["asks_again"] = asks.kept_for_note(st, dispatch._yes_not_done(rec))
    note = notes.run_note(rec)
    asks.shown(st, note, T(19, 40))
    dispatch._settle_asks(st, rec, T(19, 40))
    assert note == ("Coruche reader fix is ready and tested, but not live.\n\n"
                    "Waiting on you:\n"
                    "A2  Approve the next Coruche reader step (code change, restart).\n"
                    "Reply yes A2 or no A2. Reply more A2 for details.")
    assert "alertwatch/" not in note and "A1" not in note and "Closed" not in note
    assert [a["id"] for a in asks.open_asks(st)] == ["A2"]
    text = "Yes A1 and yes A2"
    reply, made = ti.answer(cfg, _msg(text, T(21, 14)), 485829358, ti.command(text), T(21, 14))
    assert made == 1 and reply == "Got it. A2 starts soon.\nA1 is not open (A2 replaced it)."
    (entry,) = [json.loads(p.read_text()) for p in (st / "inbox").glob("*.json")]
    assert entry["ask_id"] == "A2" and entry["text"].startswith("do it: Merge branch alertwatch/")
    assert asks.reminder(cfg, T(21, 51), lambda t: "accepted") is None      # answered: no reminder


def test_long_topics_that_share_the_shown_start_are_different_topics(cfg):
    st, now = cfg.state_dir, time.time()
    base = "Coruche 11850 reader and labels and the stub swimmers"
    asks.add(st, [{"ask": "One.", "about": base + " part one"}], "r1", now)
    asks.add(st, [{"ask": "Two.", "about": base + " part two"}], "r1", now)
    assert len(asks.open_asks(st)) == 2


def test_a_crash_while_adding_changes_nothing(cfg, monkeypatch):
    st, now = cfg.state_dir, time.time()
    (a,) = asks.add(st, [{"ask": "One.", "about": "t"}], "r1", now)

    def boom(*args, **kw):
        raise RuntimeError("crash")
    monkeypatch.setattr(asks, "_prune", boom)
    with pytest.raises(RuntimeError):
        asks.add(st, [{"ask": "Two.", "about": "t"}], "r2", now)
    assert [x["id"] for x in asks.open_asks(st)] == [a["id"]]


def test_a_note_that_was_not_delivered_does_not_restart_the_clock(cfg, monkeypatch):
    t0 = time.time()
    (a,) = asks.add(cfg.state_dir, [{"ask": "One.", "about": "a"}], "r1", t0 - 7000)
    monkeypatch.setattr(dispatch.notes, "send", lambda c, t: "failed")
    st = {"unsent_notes": []}
    item = {"run_id": None, "text": f"Say yes {a['id']}.", "state": "queued"}
    st["unsent_notes"].append(item)
    dispatch._deliver(cfg, st, item, t0)
    assert asks.get(cfg.state_dir, a["id"])["last_reminded_at"] is None
    monkeypatch.setattr(dispatch.notes, "send", lambda c, t: "accepted")
    dispatch._deliver(cfg, st, item, t0)
    assert asks.get(cfg.state_dir, a["id"])["last_reminded_at"] == t0


def test_the_same_step_on_two_long_topics_is_two_asks(cfg):
    st, now = cfg.state_dir, time.time()
    base = "Coruche 11850 reader and labels and the stub swimmers"
    asks.add(st, [{"ask": "Same step.", "about": base + " one"}], "r1", now)
    asks.add(st, [{"ask": "Same step.", "about": base + " two"}], "r1", now)
    assert len(asks.open_asks(st)) == 2
