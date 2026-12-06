"""Two watchdog false alarms from the 29 Nov to 6 Dec 2026 audit.

1. An entry-list or start-list PDF that answers 404 before the meet is normal: the
   host has not posted it yet. On 2 Dec the ingest log's 404 lines and the
   "pre-seed incomplete ... will retry" summary paged Rex twice. Before the meet's
   start date those lines are info (kept in the log, never paged).
2. rate:splits paged +60,366 rows/hr on 29 Nov. The count is the planner's
   estimate: it sat still for 15 days and then caught up in one step, and the check
   divided that step by the 30-minute poll. The rate now divides by the time since
   the estimate last moved."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import watchdog.run as run
from watchdog.triage import check_cron_log, quiet_premeet_lines

LIS = ZoneInfo("Europe/Lisbon")
# 2 Dec 2026, 17:00 Lisbon: Lagoa (11459) starts on 5 Dec.
NOW = datetime(2026, 12, 2, 17, 0, tzinfo=LIS).timestamp()

URL = "https://live.swimrankings.net"
# The 2 Dec block, as the ingest log printed it (URLs and counts as there).
BLOCK = "\n".join([
    "[2026-12-02T16:50:01+00:00] [entry_ingestion] code 47a469f /home/dev/projects/splash_poller",
    f"=== ENTRYLIST INGEST: 19 events from {URL}/11459/ ===",
    *[f"  [warn] EntryList_{n}: 404 Client Error: Not Found for url: "
      f"{URL}/meets/11/459/docs/EntryList_{n}.pdf/" for n in range(16, 19)],
    "  [error] EntryList_19: dated 2026-11-29 ('Some club', 'Some town'), outside the meet's "
    "dates 2026-12-05..2026-12-06: another meet's file; rejected, nothing written for it",
    *[f"  [warn] EntryList_{n}: 404 Client Error: Not Found for url: "
      f"{URL}/meets/11/459/docs/EntryList_{n}.pdf/" for n in range(20, 35)],
    f"  no readable EntryList at {URL}/11459/; nothing written",
    "  [entries error] sr-11459: EntryList pre-seed incomplete: read 0 of 19 (failed 18, "
    "rejected 1, write errors 0); will retry",
    "  entries: sr-11459 no StartList yet, will retry",
    *[f"  [ingest warn] {URL}/11459/StartList_{n}.pdf: 404 Client Error: Not Found for url: "
      f"{URL}/meets/11/459/docs/StartList_{n}.pdf/" for n in range(1, 5)],
    "[entry_ingestion] candidates=0 auto=0 ingested=0 waiting=2 throttled=2",
])


def _status(text, starts, today):
    quiet, n = quiet_premeet_lines(text, starts, today)
    return check_cron_log("meettrack-ingest", quiet), n


def test_the_2_dec_block_before_the_meet_is_not_paged():
    assert check_cron_log("meettrack-ingest", BLOCK).level == "warn"      # the old page
    s, n = _status(BLOCK, {"11459": "2026-12-05"}, "2026-12-02")
    assert s.level == "ok" and n == 24


def test_the_same_block_on_the_meet_day_still_pages():
    s, n = _status(BLOCK, {"11459": "2026-12-05"}, "2026-12-05")
    assert s.level == "warn" and n == 0


def test_an_unknown_meet_date_still_pages():
    s, n = _status(BLOCK, {}, "2026-12-02")
    # Only the rejected-file line carries its own dates; every other line still counts.
    assert s.level == "warn" and n == 1


def test_a_real_error_next_to_the_404s_still_pages():
    text = BLOCK + "\nTraceback (most recent call last):\n  File \"x.py\", line 1\nKeyError: 'id'"
    s, _ = _status(text, {"11459": "2026-12-05"}, "2026-12-02")
    assert s.level == "warn" and "Traceback" in s.evidence


def test_write_errors_and_other_status_codes_still_page_before_the_meet():
    lines = [
        "  [entries error] sr-11459: EntryList pre-seed incomplete: read 3 of 19 (failed 0, "
        "rejected 0, write errors 2); will retry",
        f"  [ingest warn] {URL}/11459/StartList_1.pdf: 500 Server Error: x for url: {URL}/x",
    ]
    for line in lines:
        s, n = _status(line, {"11459": "2026-12-05"}, "2026-12-02")
        assert s.level == "warn" and n == 0, line


def test_collect_reads_start_dates_only_for_meets_named_in_the_log(monkeypatch, tmp_path):
    log = tmp_path / "ingest_entries.cron.log"
    log.write_text(BLOCK + "\n")
    asked = []

    def rows(url, key, path, error=None):
        asked.append(path)
        return [{"sr_meet_id": "11459", "start_date": "2026-12-05"}]
    monkeypatch.setattr(run, "_load_monitors", lambda: {"supabase": {"url": "https://db", "key_env": "K"}})
    monkeypatch.setenv("K", "test-key")
    monkeypatch.setattr(run, "_supabase_rows", rows)
    s = run.ingest_log_status(log.read_text(), NOW)
    assert s.level == "ok"
    assert asked == ["meet_registry?select=sr_meet_id,start_date&sr_meet_id=in.(11459)"]


def test_collect_pages_as_before_when_the_registry_cannot_be_read(monkeypatch):
    monkeypatch.setattr(run, "_load_monitors", lambda: {"supabase": {"url": "https://db", "key_env": "K"}})
    monkeypatch.setenv("K", "test-key")
    monkeypatch.setattr(run, "_supabase_rows", lambda *a, **k: None)
    assert run.ingest_log_status(BLOCK, NOW).level == "warn"
    monkeypatch.delenv("K")
    assert run.ingest_log_status(BLOCK, NOW).level == "warn"


# --- rate: divide by the time since the estimate last moved -------------------

HOUR = 3600
FIFTEEN_DAYS = 15 * 24 * HOUR


def _rates(monkeypatch, readings, step_s=HOUR // 2):
    """Run collect_metrics over successive splits estimates; returns the levels."""
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "test-key")
    monkeypatch.setattr(run, "_load_monitors", lambda: {"supabase": {
        "url": "https://db", "warn_per_hour": 20000, "crit_per_hour": 100000, "tables": ["splits"]}})
    levels, prior, t = [], {}, 1_790_000_000
    for value in readings:
        monkeypatch.setattr(run, "_supabase_count", lambda url, key, table, v=value: v)
        out, prior = run.collect_metrics(t, prior)
        levels.append(next(s.level for s in out if s.name == "rate:splits"))
        t += step_s
    return levels, prior


def test_an_estimate_that_catches_up_after_15_flat_days_is_not_a_spike(monkeypatch):
    flat = [300_491] * (FIFTEEN_DAYS // (HOUR // 2))
    levels, prior = _rates(monkeypatch, flat + [330_674])
    assert levels[-1] == "ok"                       # was +60,366 rows/hr, a page
    assert prior["sb:splits"]["value"] == 330_674


def test_a_real_burst_pages_on_the_estimates_next_move(monkeypatch):
    """The known limit: a burst after a long flat stretch is diluted on the first
    move, and seen on the next one (the planner re-estimates as the rows keep coming)."""
    flat = [300_000] * 48                           # one flat day
    levels, _ = _rates(monkeypatch, flat + [340_000, 380_000])
    assert levels[-2] == "ok" and levels[-1] == "warn"


def test_old_metrics_without_a_since_time_still_work(monkeypatch):
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "test-key")
    monkeypatch.setattr(run, "_load_monitors", lambda: {"supabase": {
        "url": "https://db", "warn_per_hour": 20000, "crit_per_hour": 100000, "tables": ["splits"]}})
    monkeypatch.setattr(run, "_supabase_count", lambda *a, **k: 320_000)
    out, new = run.collect_metrics(1_790_001_800, {"sb:splits": {"value": 300_000, "ts": 1_790_000_000}})
    assert next(s for s in out if s.name == "rate:splits").level == "warn"   # 40k/hr over 30 min
    assert new["sb:splits"] == {"value": 320_000, "ts": 1_790_001_800, "since": 1_790_001_800}


def test_quieting_never_pulls_an_older_error_into_the_window(monkeypatch):
    """The rule reads the last 50 lines. Taking 404 lines out must not let an
    older, already-ended error back in."""
    old = "  [entries error] 10987: 400 Client Error: Bad Request for url: x"
    later = [f"[entry_ingestion] candidates=0 auto=0 ingested=0 waiting=2 throttled={i}" for i in range(30)]
    text = "\n".join([old, *later, BLOCK])
    monkeypatch.setattr(run, "_start_dates", lambda sids: {"11459": "2026-12-05"})
    assert run.ingest_log_status(text, NOW).level == "ok"


def test_a_pre_seed_summary_with_more_failures_than_404s_still_pages():
    """Only 3 of its 18 failed reads are 404 lines here: the rest failed some
    other way (or their lines left the window), so the summary pages."""
    text = "\n".join([
        *[f"  [warn] EntryList_{n}: 404 Client Error: Not Found for url: "
          f"{URL}/meets/11/459/docs/EntryList_{n}.pdf/" for n in range(16, 19)],
        "  [entries error] sr-11459: EntryList pre-seed incomplete: read 0 of 19 (failed 18, "
        "rejected 1, write errors 0); will retry",
    ])
    s, n = _status(text, {"11459": "2026-12-05"}, "2026-12-02")
    assert s.level == "warn" and "pre-seed incomplete" in s.evidence and n == 3
