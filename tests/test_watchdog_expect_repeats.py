"""The MeetTrack monitor's repeats (Chief of Staff alert-noise audit, 29 Nov to 6 Dec 2026).

- Two misses in a row before NEW (Coruche flapped NEW, RESOLVED, NEW within minutes).
- No next-day reopen when nothing changed since the CLOSED (Lagoa: CLOSED 22:00, NEW
  08:00 "nothing new for 14h21").
- No reminders while alert-watch holds the cause (Lagoa: ask A9 was open while three
  reminders and a CLOSED went out).
These use the production policy defaults (two misses)."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

from watchdog import expect_run as er
from watchdog.expect_alerts import POLICY_DEFAULTS, Notice, notice_keys, plan, render
from watchdog.expectations import Expectation

UTC = ZoneInfo("UTC")
LIS = ZoneInfo("Europe/Lisbon")
POLICY = dict(POLICY_DEFAULTS)            # confirm_misses 2, reminders every 60 min


def utc(day, hhmm):
    h, m = (int(x) for x in hhmm.split(":"))
    return datetime(*map(int, day.split("-")), h, m, tzinfo=UTC).timestamp()


def exp(kind, sid, day, status, city="Lagoa", severity="crit", **data):
    return Expectation(f"{kind}:{sid}:{day}", kind, f"{city} (sr-{sid})", "e", None, status,
                       severity, f"we see {status}", sr_meet_id=sid, day=day, data=data)


def replay(kind, sid, day, marks, covers=()):
    """marks: [(hh:mm UTC, 'M' missed or '.' met)] -> [(hh:mm, notice kind)]."""
    state, out = {}, []
    for hhmm, mark in marks:
        t = utc(day, hhmm)
        notices, state = plan([exp(kind, sid, day, "missed" if mark == "M" else "met")],
                              state, t, POLICY, True, covers)
        out += [(hhmm, n.kind) for n in notices]
    return out, state


def run_marks(start, marks):
    h, m = (int(x) for x in start.split(":"))
    out = []
    for i, mark in enumerate(marks):
        mm = h * 60 + m + 5 * i
        out.append((f"{mm // 60:02d}:{mm % 60:02d}", mark))
    return out


# --- two misses before NEW ---------------------------------------------------

def test_coruche_29_nov_the_one_run_blip_is_gone():
    """expect-runs.log, schedule:11850, 10:30 to 13:25 UTC. Before: NEW 10:45,
    RESOLVED 10:50, NEW 11:05, reminders, RESOLVED 13:20."""
    marks = run_marks("10:30", "...M..." + "M" * 27 + "..")
    out, _ = replay("schedule", "11850", "2026-11-29", marks)
    assert out[0] == ("11:10", "new")                    # the 10:45 / 10:50 pair is gone
    assert [k for _, k in out].count("new") == 1 and out[-1] == ("13:20", "resolved")


def test_the_new_alert_keeps_the_first_miss_as_its_start():
    out, state = replay("results", "11850", "2026-11-29", run_marks("11:15", "MM"))
    assert out == [("11:20", "new")]
    rec = state["open"]["results:11850:2026-11-29"]
    assert rec["first_missed"] == utc("2026-11-29", "11:15")


def test_6_dec_11707_still_flaps_with_two_real_gaps():
    """Known remainder, not widened here: two 4-run and 2-run misses with a 1-run
    gap between them are two incidents. Before: 4 messages; after: still 4."""
    marks = run_marks("11:10", "...MMMM.MM..")
    out, _ = replay("schedule", "11707", "2026-12-06", marks)
    assert out == [("11:30", "new"), ("11:45", "resolved"), ("11:55", "new"), ("12:00", "resolved")]


def test_a_real_problem_still_alerts_after_ten_minutes_and_reminds():
    out, _ = replay("results", "11459", "2026-12-05", run_marks("16:00", "M" * 15))
    assert out == [("16:05", "new"), ("17:05", "reminder")]


def test_the_database_check_keeps_its_own_count():
    db = Expectation("db:reachable", "db", None, "e", None, "missed", "crit", "down", window="always")
    notices, _ = plan([db], {}, utc("2026-12-05", "03:00"), POLICY, False)
    assert [n.kind for n in notices] == ["new"]          # the evaluator already waited 2 probes


# --- Lagoa, 5 and 6 Dec: the cause alert-watch already holds -----------------

D1, D2 = "2026-12-05", "2026-12-06"
LAST_WRITE = utc(D1, "17:39")
ASK = [("results", "11459", None, None)]                 # open ask A9 (any day)


def lagoa(t, day, status="missed", late=("5", "14", "32"), progress_at=LAST_WRITE):
    return [exp("results", "11459", day, status, late=list(late), progress_at=progress_at)]


def lagoa_weekend(covers_from, covers):
    """Runs every 5 min where the alert changed hands. covers apply from
    `covers_from` (UTC epoch) on. Returns [(day hh:mm, notice kind)]."""
    times = ([(D1, f"{h:02d}:{m:02d}") for h in range(16, 22) for m in range(0, 60, 5)
              if (h, m) >= (16, 35)] + [(D1, "22:00")]
             + [(D2, f"{h:02d}:{m:02d}") for h in (8, 9) for m in range(0, 60, 5)
                if (h, m) <= (9, 10)])
    state, out = {}, []
    for day, hhmm in times:
        t = utc(day, hhmm)
        racing = not (day == D1 and hhmm >= "22:00")
        status = "met" if (day, hhmm) >= (D2, "09:10") else "missed"
        notices, state = plan(lagoa(t, day, status), state, t, POLICY, racing,
                              covers if t >= covers_from else ())
        out += [(f"{day[-2:]} {hhmm}", n.kind) for n in notices]
    return out


def test_lagoa_with_the_open_ask_is_three_messages_not_eight():
    out = lagoa_weekend(utc(D1, "16:47"), ASK)
    assert out == [("05 16:40", "new"), ("05 22:00", "closed"), ("06 09:10", "resolved")]


def test_lagoa_without_alert_watch_still_reminds_and_closes_but_does_not_reopen():
    out = lagoa_weekend(float("inf"), ())
    kinds = [k for _, k in out]
    assert out[0] == ("05 16:40", "new") and kinds.count("reminder") == 5
    assert ("05 22:00", "closed") in out
    assert not any(d == "06" and k == "new" for (d, _), k in ((o[0].split(), o[1]) for o in out))
    assert ("06 09:00", "reminder") in out and out[-1] == ("06 09:10", "resolved")


def _closed_state():
    state = {}
    for hhmm in ("21:50", "21:55"):
        _, state = plan(lagoa(0, D1), state, utc(D1, hhmm), POLICY, True)
    notices, state = plan(lagoa(0, D1), state, utc(D1, "22:00"), POLICY, False)
    assert [n.kind for n in notices] == ["closed"] and "results:11459" in state["closed"]
    return state


def test_next_day_reopens_silently_and_keeps_the_first_missed_time():
    state = _closed_state()
    notices, state = plan(lagoa(0, D2), state, utc(D2, "08:00"), POLICY, True)
    assert notices == []
    rec = state["open"][f"results:11459:{D2}"]
    assert rec["first_missed"] == utc(D1, "21:50") and rec["carried_from"] == f"results:11459:{D1}"
    notices, _ = plan(lagoa(0, D2), state, utc(D2, "09:00"), POLICY, True)
    assert [n.kind for n in notices] == ["reminder"]
    assert "(for 11h10" in render(notices, utc(D2, "09:00"))


def test_next_day_with_a_new_result_since_the_close_is_a_new_alert():
    state = _closed_state()
    moved = lagoa(0, D2, progress_at=utc(D2, "07:50"))
    notices, state = plan(moved, state, utc(D2, "08:00"), POLICY, True)
    notices, state = plan(moved, state, utc(D2, "08:05"), POLICY, True)
    assert [n.kind for n in notices] == ["new"]


def test_next_day_with_a_newly_late_event_is_a_new_alert():
    state = _closed_state()
    worse = lagoa(0, D2, late=("5", "14", "32", "40"))
    _, state = plan(worse, state, utc(D2, "08:00"), POLICY, True)
    notices, _ = plan(worse, state, utc(D2, "08:05"), POLICY, True)
    assert [n.kind for n in notices] == ["new"]


def test_a_closed_memory_expires_after_36_hours():
    state = _closed_state()
    late = utc(D1, "22:00") + 37 * 3600
    _, state = plan(lagoa(0, "2026-12-07"), state, late, POLICY, True)
    assert state["closed"] == {} and state["pending"]


def test_covered_but_a_newly_late_event_still_reminds():
    state = {}
    for hhmm in ("16:35", "16:40"):
        _, state = plan(lagoa(0, D1), state, utc(D1, hhmm), POLICY, True, ASK)
    more = lagoa(0, D1, late=("5", "14", "32", "8"))
    notices, state = plan(more, state, utc(D1, "16:50"), POLICY, True, ASK)
    assert [n.kind for n in notices] == ["reminder"] and notices[0].reason == "newly late: event 8"
    notices, _ = plan(more, state, utc(D1, "18:50"), POLICY, True, ASK)
    assert notices == []                                 # told once, then held again


def test_covered_but_worse_still_reminds():
    warn = [exp("results", "11459", D1, "missed", severity="warn", late=["5"], progress_at=None)]
    crit = [exp("results", "11459", D1, "missed", severity="crit", late=["5"], progress_at=None)]
    state = {}
    for hhmm in ("16:35", "16:40"):
        _, state = plan(warn, state, utc(D1, hhmm), POLICY, True, ASK)
    notices, _ = plan(crit, state, utc(D1, "16:45"), POLICY, True, ASK)
    assert [n.kind for n in notices] == ["reminder"] and notices[0].reason == "now worse"


def test_a_diagnosis_covers_only_its_day_and_incidents_open_before_it():
    diag = [("results", "11459", D1, utc(D1, "16:47"))]
    state = {}
    for hhmm in ("16:35", "16:40"):
        _, state = plan(lagoa(0, D1), state, utc(D1, hhmm), POLICY, True, diag)
    notices, _ = plan(lagoa(0, D1), state, utc(D1, "18:45"), POLICY, True, diag)
    assert notices == []                                 # held: diagnosed after it opened
    old = [("results", "11459", D1, utc(D1, "12:00"))]   # a diagnosis of an earlier incident
    notices, _ = plan(lagoa(0, D1), state, utc(D1, "18:45"), POLICY, True, old)
    assert [n.kind for n in notices] == ["reminder"]
    other_day = [("results", "11459", "2026-12-04", None)]
    notices, _ = plan(lagoa(0, D1), state, utc(D1, "18:45"), POLICY, True, other_day)
    assert [n.kind for n in notices] == ["reminder"]


# --- reading alert-watch's records --------------------------------------------

def test_notice_keys_read_back_what_render_writes():
    t = utc(D1, "16:40")
    notices = [Notice("new", "results:11459:2026-12-05", "Lagoa (sr-11459)", "e", "x", "crit"),
               Notice("reminder", "schedule:11707:2026-12-06", "Coruche (sr-11707)", "e", "x",
                      "warn", first_missed=t - 3600, sends=2),
               Notice("new", "first:sp-abc:2026-12-06", "Faro (sp-abc)", "e", "x", "warn"),
               Notice("resolved", "writer:1:d", "X (sr-1)", "e", "x", "crit"),
               Notice("new", "db:reachable", None, "e", "x", "crit")]
    assert notice_keys(render(notices, t)) == {("results", "11459"), ("schedule", "11707"),
                                              ("first_results", "sp-abc")}


def _aw_state(tmp_path, verdict, status="open", ended=None):
    state = tmp_path / "aw"
    run_id, eid = "20261205T164201Z-17308d", "20261205T164003.069757Z-80ae84f3"
    ended = ended or utc(D1, "16:47")
    (state / "runs").mkdir(parents=True)
    (state / "done" / run_id).mkdir(parents=True)
    (state / "runs" / f"{run_id}.json").write_text(json.dumps({
        "run_id": run_id, "status": "ok", "dest": "done", "started_at": ended - 300,
        "ended_at": ended, "entries": [{"id": eid}],
        "result": {"entries": [{"id": eid, "verdict": verdict}], "note": "a note"}}))
    text = render([Notice("new", "results:11459:2026-12-05", "Lagoa (sr-11459)", "e", "x",
                          "crit")], utc(D1, "16:40"))
    (state / "done" / run_id / f"{eid}.json").write_text(json.dumps({"id": eid, "text": text}))
    (state / "asks.json").write_text(json.dumps({"next": 10, "asks": [
        {"id": "A9", "status": status, "run_id": run_id, "about": "Lagoa start lists",
         "created_at": ended}]}))
    return state


def test_an_open_ask_and_its_diagnosis_cover_the_meet(tmp_path):
    state = _aw_state(tmp_path, "needs_rex")
    covers = er.alertwatch_covers(utc(D1, "19:40"), state)
    assert ("results", "11459", None, utc(D1, "16:47")) in covers
    assert ("results", "11459", D1, utc(D1, "16:47")) in covers


def test_a_closed_ask_still_leaves_the_same_day_diagnosis_only(tmp_path):
    state = _aw_state(tmp_path, "needs_rex", status="done")
    assert er.alertwatch_covers(utc(D1, "19:40"), state) == [("results", "11459", D1, utc(D1, "16:47"))]
    assert er.alertwatch_covers(utc(D2, "18:00"), state) == []       # over a day old


def test_a_fixed_verdict_never_mutes(tmp_path):
    state = _aw_state(tmp_path, "fixed", status="done")
    assert er.alertwatch_covers(utc(D1, "19:40"), state) == []


def test_damaged_alert_watch_records_mute_nothing(tmp_path):
    state = tmp_path / "aw"
    (state / "runs").mkdir(parents=True)
    (state / "runs" / "a.json").write_text("{broken")
    (state / "asks.json").write_text('{"asks": "nope"}')
    assert er.alertwatch_covers(utc(D1, "19:40"), state) == []
    assert er.alertwatch_covers(utc(D1, "19:40"), tmp_path / "missing") == []


def test_an_ask_covers_only_the_meet_it_names(tmp_path):
    """One run can look at two meets' alerts and ask about one of them."""
    state = _aw_state(tmp_path, "needs_rex")
    run_id, eid = "20261205T164201Z-17308d", "20261205T164003.069757Z-80ae84f3"
    path = state / "done" / run_id / f"{eid}.json"
    both = render([Notice("new", "results:11459:2026-12-05", "Lagoa (sr-11459)", "e", "x", "crit"),
                   Notice("new", "schedule:11707:2026-12-05", "Coruche (sr-11707)", "e", "x", "warn")],
                  utc(D1, "16:40"))
    path.write_text(json.dumps({"id": eid, "text": both}))
    asks = [c for c in er.alertwatch_covers(utc(D1, "19:40"), state) if c[2] is None]
    assert asks == [("results", "11459", None, utc(D1, "16:47"))]
    (state / "asks.json").write_text(json.dumps({"asks": [
        {"id": "A9", "status": "open", "run_id": run_id, "about": "some other topic",
         "created_at": utc(D1, "16:47")}]}))
    assert [c for c in er.alertwatch_covers(utc(D1, "19:40"), state) if c[2] is None] == []


def test_a_damaged_run_file_beside_a_good_one_loses_only_itself(tmp_path):
    state = _aw_state(tmp_path, "needs_rex")
    (state / "runs" / "20261205T170000Z-broken.json").write_text("{half a record")
    covers = er.alertwatch_covers(utc(D1, "19:40"), state)
    assert ("results", "11459", None, utc(D1, "16:47")) in covers


def test_a_time_scoped_cover_never_mutes_an_incident_without_a_start_time():
    state = {"open": {f"results:11459:{D1}": {"severity": "crit", "last_sent": utc(D1, "16:40"),
                                               "sends": 1, "late_sent": ["5"]}}}
    diag = [("results", "11459", D1, utc(D1, "16:47"))]
    notices, _ = plan(lagoa(0, D1, progress_at=None), state, utc(D1, "18:45"), POLICY, True, diag)
    assert [n.kind for n in notices] == ["reminder"]


def test_malformed_asks_and_run_records_mute_nothing_and_never_raise(tmp_path):
    state = _aw_state(tmp_path, "needs_rex")
    (state / "asks.json").write_text(json.dumps({"asks": [
        {"id": "A1", "status": "open", "run_id": ["not", "a", "string"]},
        {"id": "A2", "status": "open", "run_id": {"x": 1}}]}))
    run_file = next((state / "runs").glob("*.json"))
    rec = json.loads(run_file.read_text())
    rec["entries"], rec["result"]["entries"] = 7, "nope"
    run_file.write_text(json.dumps(rec))
    assert er.alertwatch_covers(utc(D1, "19:40"), state) == []


def test_next_day_more_severe_than_at_the_close_is_a_new_alert():
    state = {}
    warn = [exp("results", "11459", D1, "missed", severity="warn", late=["5"], progress_at=LAST_WRITE)]
    for hhmm in ("21:50", "21:55"):
        _, state = plan(warn, state, utc(D1, hhmm), POLICY, True)
    _, state = plan(warn, state, utc(D1, "22:00"), POLICY, False)
    crit = [exp("results", "11459", D2, "missed", severity="crit", late=["5"], progress_at=LAST_WRITE)]
    _, state = plan(crit, state, utc(D2, "08:00"), POLICY, True)
    notices, _ = plan(crit, state, utc(D2, "08:05"), POLICY, True)
    assert [n.kind for n in notices] == ["new"]


def test_a_close_while_not_judged_leaves_no_baseline_for_tomorrow():
    state = {}
    for hhmm in ("21:50", "21:55"):
        _, state = plan(lagoa(0, D1), state, utc(D1, hhmm), POLICY, True)
    unknown = [exp("results", "11459", D1, "unknown", progress_at=None)]
    notices, state = plan(unknown, state, utc(D1, "22:00"), POLICY, False)
    assert [n.kind for n in notices] == ["closed"] and state["closed"] == {}


def test_a_read_failure_between_two_misses_does_not_reset_the_count():
    db_down = Expectation("db:reachable", "db", None, "e", None, "missed", "crit", "down",
                          window="always")
    _, state = plan(lagoa(0, D1), {}, utc(D1, "16:35"), POLICY, True)
    _, state = plan([db_down], state, utc(D1, "16:40"), POLICY, True)
    assert f"results:11459:{D1}" in state["pending"]
    db_up = Expectation("db:reachable", "db", None, "e", None, "met", "crit", "up", window="always")
    notices, _ = plan([db_up, *lagoa(0, D1)], state, utc(D1, "16:45"), POLICY, True)
    assert [(n.kind, n.id) for n in notices if n.id.startswith("results")] == \
        [("new", f"results:11459:{D1}")]


def test_a_diagnosis_of_a_two_meet_message_covers_neither(tmp_path):
    state = _aw_state(tmp_path, "not_a_failure", status="done")
    run_id, eid = "20261205T164201Z-17308d", "20261205T164003.069757Z-80ae84f3"
    both = render([Notice("new", "results:11459:2026-12-05", "Lagoa (sr-11459)", "e", "x", "crit"),
                   Notice("new", "schedule:11707:2026-12-05", "Coruche (sr-11707)", "e", "x", "warn")],
                  utc(D1, "16:40"))
    (state / "done" / run_id / f"{eid}.json").write_text(json.dumps({"id": eid, "text": both}))
    assert er.alertwatch_covers(utc(D1, "19:40"), state) == []


def test_an_open_ask_does_not_cover_a_later_incident():
    ask = [("results", "11459", None, utc(D1, "16:47"))]
    state = {}
    for hhmm in ("18:00", "18:05"):                     # opened after the ask was made
        _, state = plan(lagoa(0, D1, progress_at=None), state, utc(D1, hhmm), POLICY, True, ask)
    notices, _ = plan(lagoa(0, D1, progress_at=None), state, utc(D1, "19:10"), POLICY, True, ask)
    assert [n.kind for n in notices] == ["reminder"]


def test_an_ask_without_a_time_covers_nothing(tmp_path):
    state = _aw_state(tmp_path, "needs_rex")
    data = json.loads((state / "asks.json").read_text())
    del data["asks"][0]["created_at"]
    (state / "asks.json").write_text(json.dumps(data))
    assert [c for c in er.alertwatch_covers(utc(D1, "19:40"), state) if c[2] is None] == []


def test_a_diagnosis_of_a_message_with_other_lines_covers_nothing(tmp_path):
    state = _aw_state(tmp_path, "not_a_failure", status="done")
    run_id, eid = "20261205T164201Z-17308d", "20261205T164003.069757Z-80ae84f3"
    mixed = render([Notice("new", "results:11459:2026-12-05", "Lagoa (sr-11459)", "e", "x", "crit"),
                    Notice("new", "db:reads", None, "e", "x", "warn")], utc(D1, "16:40"))
    (state / "done" / run_id / f"{eid}.json").write_text(json.dumps({"id": eid, "text": mixed}))
    assert er.alertwatch_covers(utc(D1, "19:40"), state) == []


def test_next_day_without_a_progress_time_is_a_new_alert():
    state = _closed_state()
    blind = lagoa(0, D2, progress_at=None)
    _, state = plan(blind, state, utc(D2, "08:00"), POLICY, True)
    notices, _ = plan(blind, state, utc(D2, "08:05"), POLICY, True)
    assert [n.kind for n in notices] == ["new"]
