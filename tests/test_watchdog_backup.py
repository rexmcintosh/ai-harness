"""The watchdog's off-site backup check."""
import json
import os
import time
from datetime import datetime, timezone

from watchdog import run
from watchdog.triage import check_backup, triage

NOW = 1_800_000_000.0


def record(hours_ago, verified=True):
    when = datetime.fromtimestamp(NOW - hours_ago * 3600, timezone.utc).isoformat()
    return json.dumps({"status": "ok", "verified": verified, "verified_at": when})


def test_fresh_backup_is_ok():
    s = check_backup(record(5), NOW)
    assert s.level == "ok" and "5 h" in s.summary


def test_missed_day_warns_then_crit():
    assert check_backup(record(31), NOW).level == "warn"
    assert check_backup(record(60), NOW).level == "crit"


def test_unverified_or_missing_or_bad_record_warns():
    assert check_backup(record(1, verified=False), NOW).level == "warn"
    assert check_backup(None, NOW).level == "warn"
    assert check_backup("{not json", NOW).level == "warn"
    assert check_backup(json.dumps({"verified": True}), NOW).level == "warn"


def test_collect_reads_the_backup_state(tmp_path, monkeypatch):
    state = tmp_path / "restic-offsite"
    state.mkdir()
    (state / "last-success.json").write_text(record(40))
    monkeypatch.setenv("RESTIC_OFFSITE_STATE", str(state))
    statuses, _ = run.collect(int(NOW))
    backup = [s for s in statuses if s.name == "backup"]
    assert len(backup) == 1 and backup[0].level == "warn"


def test_collect_skips_backup_where_not_installed(tmp_path, monkeypatch):
    monkeypatch.setenv("RESTIC_OFFSITE_STATE", str(tmp_path / "absent"))
    statuses, _ = run.collect(int(time.time()))
    assert not [s for s in statuses if s.name == "backup"]


# --- the last run itself (2026-12-27: it failed at 07:26 and the watchdog said "all checks ok",
# because the previous good backup was only 24 h old) ---

def last_run(hours_ago=1.0, **fields):
    when = datetime.fromtimestamp(NOW - hours_ago * 3600, timezone.utc).isoformat()
    return json.dumps({"started_at": when, **fields})


FAILED = dict(status="failed", stage="backup", failed_stage="backup", verified=False,
              restic_exit_code=3)


def test_failed_run_warns_while_the_last_good_backup_is_still_fresh():
    s = check_backup(record(24), NOW, run_text=last_run(**FAILED), unit_state="failed")
    assert s.level == "warn"
    assert "failed" in s.summary and "stage: backup" in s.summary and "restic exit code 3" in s.summary
    assert "24 h" in s.summary
    fired = triage([s], {}, int(NOW))
    assert fired["escalate"]


def test_failed_run_warns_even_when_the_service_state_is_unknown():
    assert check_backup(record(24), NOW, run_text=last_run(**FAILED), unit_state="").level == "warn"


def test_failed_run_keeps_an_old_backup_critical():
    s = check_backup(record(60), NOW, run_text=last_run(**FAILED), unit_state="failed")
    assert s.level == "crit" and "60 h" in s.summary and "stage: backup" in s.summary


def test_unverified_snapshot_warns_and_says_so():
    s = check_backup(record(24), NOW, unit_state="failed", run_text=last_run(
        status="failed", stage="verification", failed_stage="verification", verified=False,
        snapshot_id="abcdef0123456789"))
    assert s.level == "warn" and "abcdef01" in s.summary and "not verified" in s.summary
    s = check_backup(record(24), NOW, unit_state="inactive",
                     run_text=last_run(status="ok", verified=False))
    assert s.level == "warn" and "not verified" in s.summary


def test_failure_after_verification_does_not_call_the_snapshot_unverified():
    s = check_backup(record(1), NOW, unit_state="failed", run_text=last_run(
        status="failed", stage="retention", failed_stage="retention", verified=True,
        snapshot_id="abcdef0123456789"))
    assert s.level == "warn" and "stage: retention" in s.summary and "not verified" not in s.summary


def test_backup_that_never_ran_warns():
    # Never at all, and a timer that stopped: the last run is good but too old.
    assert check_backup(None, NOW, run_text=None, unit_state="inactive").level == "warn"
    old = last_run(35, status="ok", verified=True)
    assert check_backup(record(31), NOW, run_text=old, unit_state="inactive").level == "warn"


def test_run_that_died_without_a_result_warns():
    # A restart leaves "running" on disk and no service.
    running = last_run(2, status="running", stage="backup", verified=False)
    for unit in ("inactive", "failed"):
        s = check_backup(record(24), NOW, run_text=running, unit_state=unit)
        assert s.level == "warn" and "without a result" in s.summary
    # Killed in its first minutes: a failed service gets no grace.
    early = last_run(0.05, status="running", stage="sqlite", verified=False)
    assert check_backup(record(24), NOW, run_text=early, unit_state="failed").level == "warn"
    # The service failed before the runner could write anything: the record is yesterday's.
    s = check_backup(record(24), NOW, run_text=last_run(28, status="ok", verified=True), unit_state="failed")
    assert s.level == "warn" and "failed" in s.summary
    assert check_backup(record(24), NOW, run_text=None, unit_state="failed").level == "warn"
    # `restic-offsite status` may have marked it already.
    s = check_backup(record(24), NOW, run_text=last_run(status="interrupted", stage="sqlite"), unit_state="inactive")
    assert s.level == "warn"


def test_a_run_in_progress_is_not_a_failure():
    running = last_run(2, status="running", stage="backup", verified=False)
    assert check_backup(record(24), NOW, run_text=running, unit_state="activating").level == "ok"
    # A retry that has not written its record yet still shows the last failure on disk.
    assert check_backup(record(24), NOW, run_text=last_run(**FAILED), unit_state="activating").level == "ok"
    # It started between the two reads.
    just_now = last_run(0.01, status="running", stage="sqlite", verified=False)
    assert check_backup(record(24), NOW, run_text=just_now, unit_state="inactive").level == "ok"
    # No answer from systemd: a run inside the 12-hour service limit gets the benefit of the doubt.
    assert check_backup(record(24), NOW, run_text=running, unit_state="").level == "ok"
    stuck = last_run(13, status="running", stage="backup", verified=False)
    assert check_backup(record(24), NOW, run_text=stuck, unit_state="").level == "warn"


def test_good_run_stays_ok():
    good = last_run(5, status="ok", stage="complete", verified=True)
    for unit in ("inactive", ""):
        s = check_backup(record(1), NOW, run_text=good, unit_state=unit)
        assert s.level == "ok" and s.summary == "off-site backup verified 1 h ago"


def test_unreadable_run_record_warns():
    for text in ("{not json", "[]", json.dumps({"status": "running"}), json.dumps({"status": "new-word"}), "{}"):
        s = check_backup(record(1), NOW, run_text=text, unit_state="inactive")
        assert s.level == "warn", text


def test_collect_reports_the_failed_run(tmp_path, monkeypatch):
    state = tmp_path / "restic-offsite"
    state.mkdir()
    (state / "last-success.json").write_text(record(24))
    (state / "status.json").write_text(last_run(**FAILED))
    monkeypatch.setenv("RESTIC_OFFSITE_STATE", str(state))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)     # as under cron
    seen, real = [], run.subprocess.run

    def fake_run(args, **kw):
        if "restic-offsite.service" in args:
            seen.append((list(args), (kw.get("env") or {}).get("XDG_RUNTIME_DIR")))
            return real(["echo", "failed"], **kw)
        return real(args, **kw)
    monkeypatch.setattr(run.subprocess, "run", fake_run)
    statuses, _ = run.collect(int(NOW))
    backup = [s for s in statuses if s.name == "backup"]
    assert len(backup) == 1 and backup[0].level == "warn" and "stage: backup" in backup[0].summary
    assert seen == [(["systemctl", "--user", "is-active", "restic-offsite.service"],
                     f"/run/user/{os.getuid()}")]


def test_collect_warns_when_the_run_record_is_missing(tmp_path, monkeypatch):
    state = tmp_path / "restic-offsite"
    state.mkdir()
    (state / "last-success.json").write_text(record(1))
    monkeypatch.setenv("RESTIC_OFFSITE_STATE", str(state))
    monkeypatch.setattr(run, "_user_unit_state", lambda unit: "inactive")
    statuses, _ = run.collect(int(NOW))
    backup = [s for s in statuses if s.name == "backup"]
    assert backup[0].level == "warn" and "run record is unreadable" in backup[0].summary
