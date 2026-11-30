import json
import os
from pathlib import Path

from alertwatch import notes
from alertwatch.config import load_config


def record(result, session="sess-1"):
    return {"run_id": "r1", "session_id": session, "result": result,
            "entries": [{"id": "a", "first_line": "results missing"}]}


def quiet():
    return {"note": "nothing to do", "entries": [{"id": "a", "verdict": "not_a_failure"},
                                                 {"id": "b", "verdict": "same_as_run"}],
            "actions": [], "needs_rex": [], "merges": [], "pending_checks": []}


def test_no_note_for_nothing_real():
    assert notes.run_note(record(quiet())) is None


def test_note_is_a_short_headline_then_the_asks_with_ids():
    result = quiet() | {"note": "alert-watch: Coruche labels fixed\nStill waiting on events 13-16.\n"
                                "Saw: a long story.\nDid: more of it.",
                        "needs_rex": [{"ask": "Set events 1-5 of meet 11850 back to MIXED.", "about": "Coruche"}]}
    rec = record(result) | {"asks": [{"id": "A7", "step": "Set events 1-5 of meet 11850 back to MIXED."},
                                     {"id": "A8", "step": "Merge the 9 Coruche stub swimmers."}]}
    assert notes.run_note(rec) == (
        "Coruche labels fixed\nStill waiting on events 13-16.\nSaw: a long story.\n\n"
        "Waiting on you:\n"
        "A7  Set events 1-5 of meet 11850 back to MIXED.\n"
        "A8  Merge the 9 Coruche stub swimmers (database change).\n"
        "Reply yes or no with the id, like yes A7. Reply more A7 for details.")


def test_note_lines_are_capped():
    result = quiet() | {"note": "\n".join(["x" * 500] * 6)}
    rec = record(result) | {"asks": [{"id": "A1", "step": "s"}]}
    head = notes.run_note(rec).split("\n\n")[0].splitlines()
    assert len(head) == 3 and all(len(l) <= notes.HEAD_LINE_MAX for l in head)


def test_closed_asks_make_a_note_but_are_not_listed():
    rec = record(quiet() | {"note": "Coruche event 4 came in"}) | {
        "asks_closed": [{"id": "A5", "status": "done"}, {"id": "A6", "status": "replaced"}]}
    assert notes.run_note(rec) == "Coruche event 4 came in"


def test_details_hold_the_story_and_the_resume_line():
    result = quiet() | {"note": "short", "details": "Saw: x. Did: y. Checked: z."}
    text = notes.details_text(record(result), {"id": "A7", "say": "Do it.", "step": "do the thing"})
    assert text.startswith("A7  Do it.\nThe exact step: do the thing") and "Saw: x." in text
    assert text.endswith("claude --resume sess-1  (in ~/projects)")


def test_action_makes_a_note():
    result = quiet() | {"actions": [{"kind": "restart", "what": "writer 11539", "checked": "ok"}]}
    assert notes.run_note(record(result)) is not None


def test_failure_note_is_short_and_says_how_to_get_more():
    text = notes.failure_note({"run_id": "r1", "reason": "timed out after 3600 s",
                               "session_id": "s9"}, ["a", "b"], ["A7"])
    assert text == ("An alert-watch run failed: timed out after 3600 s.\n"
                    "2 report(s) will not be tried again. Nothing that may have acted was retried.\n"
                    "A7 did not finish. It may have done part of the step: check before you ask again.\n"
                    "Reply more for details (run r1).")


def test_pause_note_exact_copy():
    assert notes.pause_note("3 failed runs in a row", Path.home() / ".local/state/alert-watch") == (
        "alert-watch paused itself: 3 failed runs in a row. "
        "Remove ~/.local/state/alert-watch/PAUSED to start it again.")


def test_notes_name_the_configured_state_folder():
    assert "Remove /srv/aw/PAUSED" in notes.pause_note("x", Path("/srv/aw"))
    assert "/srv/aw/failed/r1/" in notes.broken_note("r1", [("a.json", "bad")], Path("/srv/aw"))


def test_notes_have_no_em_dash():
    texts = [
        notes.run_note(record(quiet()) | {"asks": [{"id": "A1", "step": "x"}]}),
        notes.failure_note({"run_id": "r", "reason": "x", "session_id": ""}, []),
        notes.cap_note("runs_hour", 6, 6),
        notes.limit_note(1794738000.0),
        notes.pause_note("x", Path("/srv/aw")),
        notes.login_note(900),
        notes.broken_note("r", [("a.json", "bad")], Path("/srv/aw")),
    ]
    assert all("\u2014" not in t for t in texts)


def test_send_tags_its_own_source(tmp_path):
    log = tmp_path / "sent.jsonl"
    fake = tmp_path / "tg-send"
    fake.write_text("#!/usr/bin/env python3\nimport json, os, sys\n"
                    f"open({str(log)!r}, 'a').write(json.dumps({{'argv': sys.argv[1:], "
                    "'source': os.environ.get('ALERT_SOURCE'), 'text': sys.stdin.read()}) + '\\n')\n")
    fake.chmod(0o755)
    cfg = load_config(env={"ALERT_WATCH_TG_SEND": str(fake), "ALERT_WATCH_STATE": str(tmp_path)})
    assert notes.send(cfg, "hello") == "accepted"
    (sent,) = [json.loads(l) for l in log.read_text().splitlines()]
    assert sent == {"argv": ["7735693897", "-"], "source": "alert-watch", "text": "hello"}


def test_send_reports_failure_and_uncertain(tmp_path):
    for rc, want in ((1, "failed"), (127, "failed"), (3, "uncertain"), (124, "uncertain")):
        fake = tmp_path / f"tg-{rc}"
        fake.write_text(f"#!/usr/bin/env bash\ncat >/dev/null\nexit {rc}\n")
        fake.chmod(0o755)
        cfg = load_config(env={"ALERT_WATCH_TG_SEND": str(fake)})
        assert notes.send(cfg, "x") == want


def test_send_missing_sender_is_failed(tmp_path):
    cfg = load_config(env={"ALERT_WATCH_TG_SEND": str(tmp_path / "nope")})
    assert notes.send(cfg, "x") == "failed"


def test_send_turns_capture_off(tmp_path):
    log = tmp_path / "env.txt"
    fake = tmp_path / "tg-send"
    fake.write_text(f"#!/usr/bin/env bash\ncat >/dev/null\necho \"$ALERT_INBOX_DIR\" > '{log}'\n")
    fake.chmod(0o755)
    cfg = load_config(env={"ALERT_WATCH_TG_SEND": str(fake)})
    notes.send(cfg, "x")
    assert log.read_text().strip() == "off"


def test_limit_note_part_way_says_no_retry():
    text = notes.limit_note(1794738000.0, part_way=True)
    assert "part way" in text and "will not be tried again" in text and "\u2014" not in text


def _env_probe(tmp_path):
    log = tmp_path / "env.txt"
    fake = tmp_path / "tg-send"
    fake.write_text(f"#!/usr/bin/env bash\ncat >/dev/null\n"
                    f"echo \"${{TG_ENV:-none}} ${{TELEGRAM_BOT_TOKEN:-none}}\" > '{log}'\n")
    fake.chmod(0o755)
    return fake, log


def test_send_uses_the_meettrack_bot_file(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "inherited")
    fake, log = _env_probe(tmp_path)
    bot = tmp_path / "telegram.env"
    bot.write_text("TELEGRAM_BOT_TOKEN=x\n")
    cfg = load_config(env={"ALERT_WATCH_TG_SEND": str(fake), "ALERT_WATCH_TG_ENV": str(bot)})
    assert notes.send(cfg, "x") == "accepted"
    assert log.read_text().split() == [str(bot), "none"]


def test_a_missing_bot_file_leaves_the_bot_choice_as_before(tmp_path, monkeypatch):
    monkeypatch.setenv("TG_ENV", "/inherited.env")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "inherited")
    fake, log = _env_probe(tmp_path)
    cfg = load_config(env={"ALERT_WATCH_TG_SEND": str(fake),
                           "ALERT_WATCH_TG_ENV": str(tmp_path / "missing.env")})
    assert notes.send(cfg, "x") == "accepted"
    assert log.read_text().split() == ["/inherited.env", "inherited"]



def test_a_note_shows_at_most_six_asks():
    rec = record(quiet() | {"note": "n"}) | {"asks": [{"id": f"A{i}", "step": "s"} for i in range(1, 10)]}
    text = notes.run_note(rec)
    assert "A6  s." in text and "A7  s." not in text and "and 3 more: reply list." in text
