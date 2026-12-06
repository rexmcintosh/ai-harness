import time

from alertwatch import inbox, ledger
from watchdog import run
from watchdog.triage import check_alertwatch


def test_stale_inbox_warns():
    s = check_alertwatch(1500.0, paused=False, newest_run_status="ok")
    assert s.name == "alertwatch" and s.level == "warn" and "25 min" in s.summary


def test_fresh_inbox_is_ok():
    assert check_alertwatch(300.0, paused=False, newest_run_status="ok").level == "ok"
    assert check_alertwatch(None, paused=False, newest_run_status=None).level == "ok"


def test_paused_with_stale_inbox_is_ok():
    s = check_alertwatch(99999.0, paused=True, newest_run_status="failed")
    assert s.level == "ok" and "paused" in s.summary


def test_short_pause_is_ok():
    assert check_alertwatch(None, paused=True, newest_run_status=None, paused_age_s=3600).level == "ok"


def test_long_pause_warns():
    s = check_alertwatch(None, paused=True, newest_run_status="failed", paused_age_s=6 * 86400)
    assert s.level == "warn" and "144 h" in s.summary and "PAUSED" in s.summary


def test_status_warns_on_old_pause_file(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setenv("ALERT_WATCH_STATE", str(state))
    inbox.ensure_dirs(state)
    (state / "ENABLED").write_text("")
    pause = state / "PAUSED"
    pause.write_text("paused\n")
    old = time.time() - 7 * 3600
    import os
    os.utime(pause, (old, old))
    s = run.alertwatch_status(time.time())
    assert s is not None and s.level == "warn" and "7 h" in s.summary


def test_failed_newest_run_is_ok():
    # The dispatcher sends its own failure note; a page here made it three messages.
    assert check_alertwatch(None, paused=False, newest_run_status="failed").level == "ok"


def test_limit_newest_run_is_ok():
    assert check_alertwatch(None, paused=False, newest_run_status="limit").level == "ok"


def test_missing_state_dir_adds_no_check(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_WATCH_STATE", str(tmp_path / "missing"))
    assert run.alertwatch_status(time.time()) is None


def test_status_reads_inbox_and_runs(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setenv("ALERT_WATCH_STATE", str(state))
    inbox.ensure_dirs(state)
    (state / "ENABLED").write_text("")
    now = time.time()
    ledger.write_run(state, {"run_id": "a", "started_at": now - 60, "status": "failed"})
    ledger.write_run(state, {"run_id": "b", "started_at": now - 30, "status": "skipped"})
    assert run.alertwatch_status(now).level == "ok"   # a failed run is the dispatcher's to report


def test_status_with_paused_file(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setenv("ALERT_WATCH_STATE", str(state))
    inbox.ensure_dirs(state)
    (state / "ENABLED").write_text("")
    (state / "PAUSED").write_text("x")
    assert run.alertwatch_status(time.time()).level == "ok"


def test_capture_only_stage_adds_no_check(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setenv("ALERT_WATCH_STATE", str(state))
    inbox.ensure_dirs(state)
    inbox.add_entry(state, "old report", "job")
    assert run.alertwatch_status(time.time() + 99999) is None


def test_a_note_that_may_not_have_arrived_warns():
    for status in ("failed", "uncertain"):
        s = check_alertwatch(None, paused=False, newest_run_status="ok", note_status=status)
        assert s.level == "warn" and status in s.summary
    assert check_alertwatch(None, paused=False, newest_run_status="ok", note_status="accepted").level == "ok"


def test_a_dropped_note_warns_for_a_day(tmp_path, monkeypatch):
    import json
    state = tmp_path / "state"
    monkeypatch.setenv("ALERT_WATCH_STATE", str(state))
    inbox.ensure_dirs(state)
    (state / "ENABLED").write_text("")
    now = time.time()
    (state / "state.json").write_text(json.dumps({"note_dropped_at": now - 3600}))
    assert run.alertwatch_status(now).level == "warn"
    assert run.alertwatch_status(now + 90000).level == "ok"


def test_a_lost_pause_note_warns_even_while_paused():
    s = check_alertwatch(None, paused=True, newest_run_status="failed", note_status="failed")
    assert s.level == "warn" and "paused" in s.summary


def test_an_unsure_note_on_an_earlier_run_still_warns(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setenv("ALERT_WATCH_STATE", str(state))
    inbox.ensure_dirs(state)
    (state / "ENABLED").write_text("")
    now = time.time()
    ledger.write_run(state, {"run_id": "a", "started_at": now - 600, "status": "ok", "note_status": "uncertain"})
    ledger.write_run(state, {"run_id": "b", "started_at": now - 60, "status": "ok", "note_status": "accepted"})
    assert run.alertwatch_status(now).level == "warn"


def test_a_run_stuck_in_running_warns(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setenv("ALERT_WATCH_STATE", str(state))
    inbox.ensure_dirs(state)
    (state / "ENABLED").write_text("")
    now = time.time()
    ledger.write_run(state, {"run_id": "a", "started_at": now - 2 * 3600, "status": "running"})
    assert run.alertwatch_status(now).level == "warn"
    ledger.write_run(state, {"run_id": "b", "started_at": now - 60, "status": "running"})
    assert run.alertwatch_status(now).level == "ok"


def test_expired_login_is_named_plainly():
    s = check_alertwatch(1500.0, paused=False, newest_run_status="login")
    assert s.level == "warn" and "Claude login" in s.summary and "/login" in s.summary
