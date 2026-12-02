"""The watchdog's checks on two production-writing jobs: the btmm catalogue and the ads pull."""
import json
from datetime import datetime

from watchdog import run
from watchdog.triage import check_ads_pull, check_btmm_catalogue

NOW = 1_800_000_000.0
DAY = 86400


def state(status, started, finished=None, detail=""):
    return json.dumps({"status": status, "started": started, "finished": finished, "detail": detail})


# --- btmm catalogue ---------------------------------------------------------

def test_btmm_good_run_is_ok():
    s = check_btmm_catalogue(state("ok", NOW - 3 * DAY, NOW - 3 * DAY + 3600), NOW)
    assert s.level == "ok"


def test_btmm_failed_run_is_crit_with_the_reason():
    s = check_btmm_catalogue(state("failed", NOW - DAY, NOW - DAY + 5,
                                   "Production upload requires a clean checkout of main"), NOW)
    assert s.level == "crit" and "clean checkout" in s.summary


def test_btmm_running_is_ok_until_it_is_stuck():
    assert check_btmm_catalogue(state("running", NOW - 3600), NOW).level == "ok"
    stuck = check_btmm_catalogue(state("running", NOW - 15 * 3600), NOW)
    assert stuck.level == "crit" and "never finished" in stuck.summary


def test_btmm_no_run_for_a_month_warns():
    s = check_btmm_catalogue(state("ok", NOW - 40 * DAY, NOW - 40 * DAY + 60), NOW)
    assert s.level == "warn" and "40 days" in s.summary


def test_btmm_unreadable_state_warns():
    for text in (None, "garbage", json.dumps({"status": "ok"}), json.dumps([1]),
                 json.dumps({"status": "ok", "started": "nan", "finished": None})):
        assert check_btmm_catalogue(text, NOW).level == "warn"


# --- ads pull ---------------------------------------------------------------

def to_epoch(stamp):
    return datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").timestamp()


def stamp(epoch):
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")


def log(*lines):
    return "\n".join(f"{stamp(t)} {msg}" if t is not None else msg for t, msg in lines) + "\n"


def test_ads_pushed_today_is_ok():
    text = log((NOW - 3 * 3600, "pull start"), (None, "hint: some git noise"),
               (NOW - 2.5 * 3600, "pull done"), (NOW - 2.5 * 3600, "pushed 2c90679e"))
    assert check_ads_pull(text, NOW, to_epoch=to_epoch).level == "ok"


def test_ads_no_data_changes_counts_as_good():
    text = log((NOW - 3600, "pull start"), (NOW - 3500, "pull done"), (NOW - 3500, "no data changes"))
    assert check_ads_pull(text, NOW, to_epoch=to_epoch).level == "ok"


def test_ads_failure_lines_are_crit():
    for bad in ("ABORT: unexpected changes outside ads data:", "rebase failed", "push failed after retries"):
        text = log((NOW - DAY, "pull start"), (NOW - DAY + 60, "pushed aaa"),
                   (NOW - 3600, "pull start"), (NOW - 3000, bad))
        s = check_ads_pull(text, NOW, to_epoch=to_epoch)
        assert s.level == "crit" and bad.split(":")[0] in s.summary


def test_ads_crash_without_end_line_is_crit_after_two_hours():
    base = [(NOW - DAY, "pull start"), (NOW - DAY + 60, "pushed aaa")]
    running = log(*base, (NOW - 1800, "pull start"))
    assert check_ads_pull(running, NOW, to_epoch=to_epoch).level == "ok"
    crashed = log(*base, (NOW - 3 * 3600, "pull start"), (None, "Traceback (most recent call last):"))
    s = check_ads_pull(crashed, NOW, to_epoch=to_epoch)
    assert s.level == "crit" and "without finishing" in s.summary


def test_ads_no_good_run_for_a_day_warns():
    text = log((NOW - 2 * DAY, "pull start"), (NOW - 2 * DAY + 60, "pushed aaa"))
    s = check_ads_pull(text, NOW, to_epoch=to_epoch)
    assert s.level == "warn" and "48 h" in s.summary


def test_ads_empty_log_warns():
    assert check_ads_pull("", NOW, to_epoch=to_epoch).level == "warn"


# --- wiring -----------------------------------------------------------------

def installed(monkeypatch, btmm=True, ads=True):
    monkeypatch.setattr(run, "_btmm_installed", lambda: btmm)
    monkeypatch.setattr(run, "_ads_pull_installed", lambda: ads)


def test_collect_skips_both_where_the_jobs_are_not_installed(tmp_path, monkeypatch):
    installed(monkeypatch, btmm=False, ads=False)
    monkeypatch.setattr(run, "BTMM_CATALOGUE_STATE", tmp_path / "absent.json")
    monkeypatch.setattr(run, "ADS_PULL_LOG", tmp_path / "absent.log")
    statuses, _ = run.collect(int(NOW))
    assert not [s for s in statuses if s.name in ("btmm-catalogue", "ads-pull")]


def test_collect_warns_when_an_installed_job_lost_its_file(tmp_path, monkeypatch):
    installed(monkeypatch)
    monkeypatch.setattr(run, "BTMM_CATALOGUE_STATE", tmp_path / "absent.json")
    monkeypatch.setattr(run, "ADS_PULL_LOG", tmp_path / "absent.log")
    statuses, _ = run.collect(int(NOW))
    by = {s.name: s for s in statuses}
    assert by["btmm-catalogue"].level == by["ads-pull"].level == "warn"
    assert "missing or unreadable" in by["btmm-catalogue"].summary


def test_collect_reads_both_files(tmp_path, monkeypatch):
    installed(monkeypatch)
    btmm = tmp_path / "last-run.json"
    btmm.write_text(state("failed", NOW - 60, NOW - 50, "boom"))
    ads = tmp_path / "ads-pull.log"
    ads.write_text(log((NOW - 3600, "pull start"), (NOW - 3000, "pushed abc")))
    monkeypatch.setattr(run, "BTMM_CATALOGUE_STATE", btmm)
    monkeypatch.setattr(run, "ADS_PULL_LOG", ads)
    statuses, _ = run.collect(int(NOW))
    by = {s.name: s.level for s in statuses}
    assert by["btmm-catalogue"] == "crit" and by["ads-pull"] == "ok"


def test_collect_warns_when_the_ads_log_cannot_be_read(tmp_path, monkeypatch):
    installed(monkeypatch, btmm=False)
    ads = tmp_path / "ads-pull.log"
    ads.write_text("x")
    monkeypatch.setattr(run, "ADS_PULL_LOG", ads)
    real_read = run._read
    monkeypatch.setattr(run, "_read", lambda p: None if p == ads else real_read(p))
    statuses, _ = run.collect(int(NOW))
    ads_status = [s for s in statuses if s.name == "ads-pull"]
    assert ads_status and ads_status[0].level == "warn" and "unreadable" in ads_status[0].summary


def test_btmm_installed_state_is_ok_until_a_run_is_overdue():
    fresh = json.dumps({"status": "installed", "started": NOW - 3 * DAY, "finished": None})
    old = json.dumps({"status": "installed", "started": NOW - 40 * DAY, "finished": None})
    assert check_btmm_catalogue(fresh, NOW).level == "ok"
    s = check_btmm_catalogue(old, NOW)
    assert s.level == "warn" and "was due on" in s.summary


def test_btmm_installed_warns_the_day_after_a_missed_first_run():
    from datetime import timezone
    installed_at = datetime(2026, 12, 2, 14, 0, tzinfo=timezone.utc).timestamp()
    st = json.dumps({"status": "installed", "started": installed_at, "finished": None})
    on_the_day = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc).timestamp()
    next_day = datetime(2026, 12, 6, 0, 0, tzinfo=timezone.utc).timestamp()
    assert check_btmm_catalogue(st, on_the_day).level == "ok"
    late = check_btmm_catalogue(st, next_day)
    assert late.level == "warn" and "2026-12-05" in late.summary


def test_next_monthly_run_rolls_over_the_year():
    from datetime import timezone
    from watchdog.triage import _next_monthly_run
    after = datetime(2026, 12, 20, tzinfo=timezone.utc).timestamp()
    assert _next_monthly_run(after) == datetime(2027, 1, 5, 4, tzinfo=timezone.utc).timestamp()


def test_btmm_out_of_range_time_warns_instead_of_raising():
    s = check_btmm_catalogue(json.dumps({"status": "ok", "started": 1e20, "finished": 1e20}), NOW)
    assert s.level == "warn"


def test_ads_out_of_range_time_is_skipped_not_raised():
    def boom(stamp):
        raise OverflowError
    text = "2026-12-01 15:15:02 pull start\n"
    assert check_ads_pull(text, NOW, to_epoch=boom).level == "warn"


def test_ads_lock_skip_does_not_mark_the_running_or_last_run():
    text = log((NOW - 3600, "pull start"), (NOW - 1800, "skipped: another ads pull is running"),
               (NOW - 1700, "pull done"), (NOW - 1700, "pushed abc"))
    assert check_ads_pull(text, NOW, to_epoch=to_epoch).level == "ok"


def test_ads_counts_as_installed_when_the_crontab_cannot_be_read(monkeypatch):
    monkeypatch.setattr(run, "_cmd", lambda args: "")
    assert run._ads_pull_installed() is True
    monkeypatch.setattr(run, "_cmd", lambda args: "0 1 * * * something-else\n")
    assert run._ads_pull_installed() is False


def test_local_epoch_reads_server_local_time():
    t = 1_800_000_000
    assert run._local_epoch(stamp(t)) == t
