"""The watchdog owns the server disk alert, and carries alert-watch's diagnosis.

3 Dec 2026: the watchdog said "cause unknown" four times after alert-watch had named
the cause. Now a disk alert carries alert-watch's newest note on a disk alert, and
any open ask about the disk."""
import json

from watchdog import alertwatch_read, run
from watchdog.triage import CheckStatus

NOW = 1_796_300_000.0


def _aw(tmp_path, runs=(), asks=()):
    state = tmp_path / "alert-watch"
    (state / "runs").mkdir(parents=True)
    for i, (run_id, ended, status, text, note) in enumerate(runs):
        eid = f"20261203T1130{i:02d}.000000Z-e{i}"
        (state / "runs" / f"{run_id}.json").write_text(json.dumps({
            "run_id": run_id, "started_at": ended - 60, "ended_at": ended, "status": status,
            "dest": "done", "entries": [{"id": eid, "first_line": text.splitlines()[0]}],
            "result": {"entries": [{"id": eid, "verdict": "needs_rex"}], "note": note}}))
        (state / "done" / run_id).mkdir(parents=True)
        (state / "done" / run_id / f"{eid}.json").write_text(json.dumps({"id": eid, "text": text}))
    (state / "asks.json").write_text(json.dumps({"next": 9, "asks": list(asks)}))
    return state


DISK_PAGE = "🔧 Watchdog — 1 issue(s)\n⚠️ disk: root filesystem is 86% full\n  → cause: unknown"


def test_disk_alert_carries_the_newest_alert_watch_diagnosis_and_open_ask(tmp_path, monkeypatch):
    state = _aw(tmp_path, runs=[
        ("20261203T113201Z-aaaaaa", NOW - 3600, "ok", DISK_PAGE,
         "Disk is 87% full.\nA batch job fills it about 4 GB an hour."),
        ("20261203T123201Z-bbbbbb", NOW - 600, "ok", "MeetTrack monitor\n[CRIT] NEW x", "not about the disk"),
        ("20261203T090201Z-cccccc", NOW - 9000, "ok", DISK_PAGE, "an older disk note"),
    ], asks=[{"id": "A7", "status": "open", "about": "server disk space",
              "say": "Delete old work copies to free 4 GB (code change)."},
             {"id": "A6", "status": "done", "about": "disk space", "say": "done already"}])
    monkeypatch.setenv("ALERT_WATCH_STATE", str(state))
    s = run.with_disk_diagnosis(CheckStatus("disk", "warn", "root filesystem 86% full"), NOW)
    assert s.level == "warn" and s.summary == "root filesystem 86% full"
    lines = s.evidence.splitlines()
    assert lines[0].startswith("alert-watch diagnosis (") and "run 20261203T113201Z-aaaaaa" in lines[0]
    assert lines[0].endswith("Disk is 87% full. / A batch job fills it about 4 GB an hour.")
    assert lines[1] == "alert-watch open ask A7 (open): Delete old work copies to free 4 GB (code change)."
    assert len(lines) == 2
    # It reaches the investigator's briefing and the direct path (the report lines).
    assert "| alert-watch diagnosis" in run.format_report([s])


def test_no_diagnosis_leaves_the_disk_alert_as_it_was(tmp_path, monkeypatch):
    state = _aw(tmp_path, runs=[("20261202T113201Z-aaaaaa", NOW - 13 * 3600, "ok", DISK_PAGE, "too old"),
                                ("20261203T113201Z-bbbbbb", NOW - 600, "failed", DISK_PAGE, "a failed run")])
    monkeypatch.setenv("ALERT_WATCH_STATE", str(state))
    s = CheckStatus("disk", "crit", "root filesystem 96% full")
    assert run.with_disk_diagnosis(s, NOW) == s


def test_ok_disk_is_never_touched_and_broken_state_fails_open(tmp_path, monkeypatch):
    ok = CheckStatus("disk", "ok", "root filesystem 40% full")
    monkeypatch.setenv("ALERT_WATCH_STATE", str(tmp_path / "missing"))
    assert run.with_disk_diagnosis(ok, NOW) is ok
    warn = CheckStatus("disk", "warn", "root filesystem 86% full")
    assert run.with_disk_diagnosis(warn, NOW) == warn
    state = tmp_path / "aw"
    (state / "runs").mkdir(parents=True)
    (state / "runs" / "x.json").write_text("{not json")
    (state / "runs" / "y.json").write_text(json.dumps({"run_id": "../../etc", "status": "ok",
                                                       "ended_at": NOW, "result": {"note": "disk"}}))
    (state / "asks.json").write_text("[]")
    monkeypatch.setenv("ALERT_WATCH_STATE", str(state))
    assert run.with_disk_diagnosis(warn, NOW) == warn

    def boom(*a, **k):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(alertwatch_read, "recent_runs", boom)
    assert run.with_disk_diagnosis(warn, NOW) == warn


def test_entry_ids_cannot_leave_the_state_folder(tmp_path):
    state = tmp_path / "aw"
    (state / "runs").mkdir(parents=True)
    (state / "runs" / "r.json").write_text(json.dumps({
        "run_id": "20261203T113201Z-aaaaaa", "status": "ok", "ended_at": NOW, "dest": "done",
        "entries": [{"id": "../../secret"}], "result": {"note": "n"}}))
    (tmp_path / "secret.json").write_text(json.dumps({"text": "disk"}))
    runs = alertwatch_read.recent_runs(NOW - 60, state)
    assert len(runs) == 1 and runs[0].texts == {}


def test_a_run_that_also_looked_at_other_alerts_is_not_a_disk_diagnosis(tmp_path, monkeypatch):
    state = _aw(tmp_path, runs=[("20261203T113201Z-aaaaaa", NOW - 600, "ok", DISK_PAGE, "about the disk")])
    run_dir = state / "done" / "20261203T113201Z-aaaaaa"
    (run_dir / "other.json").write_text(json.dumps({"id": "other", "text": "MeetTrack monitor\n[CRIT] NEW x"}))
    rec_path = state / "runs" / "20261203T113201Z-aaaaaa.json"
    rec = json.loads(rec_path.read_text())
    rec["entries"].append({"id": "other"})
    rec_path.write_text(json.dumps(rec))
    monkeypatch.setenv("ALERT_WATCH_STATE", str(state))
    s = CheckStatus("disk", "warn", "root filesystem 86% full")
    assert run.with_disk_diagnosis(s, NOW) == s


def test_the_word_disk_in_another_alert_is_not_the_disk_check(tmp_path, monkeypatch):
    other = "🔧 Watchdog — 1 issue(s)\n🟡 backup: restic could not lock the disk cache"
    state = _aw(tmp_path, runs=[("20261203T113201Z-aaaaaa", NOW - 600, "ok", other, "about backups")])
    monkeypatch.setenv("ALERT_WATCH_STATE", str(state))
    s = CheckStatus("disk", "warn", "root filesystem 86% full")
    assert run.with_disk_diagnosis(s, NOW) == s


def test_an_ask_about_the_mac_disk_is_not_attached_to_the_server_disk(tmp_path, monkeypatch):
    state = _aw(tmp_path, asks=[{"id": "A3", "status": "open", "about": "Mac mini disk",
                                 "say": "Clear Mac caches"}])
    monkeypatch.setenv("ALERT_WATCH_STATE", str(state))
    s = CheckStatus("disk", "warn", "root filesystem 86% full")
    assert run.with_disk_diagnosis(s, NOW) == s


def test_a_two_issue_watchdog_message_is_not_a_disk_diagnosis(tmp_path, monkeypatch):
    two = "🔧 Watchdog — 2 issues\n🔴 disk: root filesystem 95% full\n🟡 alertwatch: run failed"
    direct = "[CRIT] disk: root filesystem 95% full\n[WARN] alertwatch: the newest run failed"
    for i, text in enumerate((two, direct)):
        state = _aw(tmp_path / str(i), runs=[("20261203T150201Z-aaaaaa", NOW - 600, "ok", text, "a note")])
        monkeypatch.setenv("ALERT_WATCH_STATE", str(state))
        s = CheckStatus("disk", "crit", "root filesystem 95% full")
        assert run.with_disk_diagnosis(s, NOW) == s, text


def test_a_run_with_an_unreadable_entry_is_not_a_disk_diagnosis(tmp_path, monkeypatch):
    state = _aw(tmp_path, runs=[("20261203T113201Z-aaaaaa", NOW - 600, "ok", DISK_PAGE, "a note")])
    rec_path = state / "runs" / "20261203T113201Z-aaaaaa.json"
    rec = json.loads(rec_path.read_text())
    rec["entries"].append({"id": "gone"})             # no text file for it
    rec_path.write_text(json.dumps(rec))
    monkeypatch.setenv("ALERT_WATCH_STATE", str(state))
    s = CheckStatus("disk", "warn", "root filesystem 86% full")
    assert run.with_disk_diagnosis(s, NOW) == s


def test_the_direct_path_disk_only_report_is_a_disk_diagnosis(tmp_path, monkeypatch):
    state = _aw(tmp_path, runs=[("20261203T113201Z-aaaaaa", NOW - 600, "ok",
                                 "[WARN] disk: root filesystem 86% full", "the cause")])
    monkeypatch.setenv("ALERT_WATCH_STATE", str(state))
    s = run.with_disk_diagnosis(CheckStatus("disk", "warn", "root filesystem 86% full"), NOW)
    assert s.evidence.endswith("the cause")
