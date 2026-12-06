"""Alert noise (2026-12-06): Rex got about 100 Telegram messages in a week that
needed nothing from him.

1. A fix that touches a denied path became a phone ask ("reply yes A4"). His yes
   could never merge it, the ask was reminded again and again, then expired with the
   fix still on a branch. Now such a fix goes to the Chief of Staff issues folder and
   Rex gets one short line. Reminders are one combined message a day. An expired ask
   files an issue. A reopened ask starts its reminder count again.
2. One failed alert-watch run became three messages: the dispatcher's failure note,
   a watchdog page that the newest run failed, and a new alert-watch run on that
   page. Now the watchdog pages only for a long pause, a stale inbox, a stuck run or
   a lost note, and alert-watch ignores a watchdog page that is only about itself.
"""
import dataclasses
import datetime as dt
import json
import subprocess
import time
from pathlib import Path

import pytest

from alertwatch import asks, dispatch, handoff, inbox, ledger, notes, rules
from alertwatch.config import load_config
from tests.test_alertwatch_dispatch import env, go, report, runs, sent  # noqa: F401  (fixture)


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def make_repo(projects: Path, name: str, branch: str, path: str) -> str:
    """A repo with origin/main and a local branch that changes `path`. Returns its SHA."""
    origin = projects / f"{name}.git"
    _git(projects, "init", "-q", "--bare", "-b", "main", str(origin))
    repo = projects / name
    _git(projects, "clone", "-q", str(origin), str(repo))
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    _git(repo, "checkout", "-q", "-b", "main")
    (repo / "README").write_text("x\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", "-b", branch)
    f = repo / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("fix\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "fix")
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    return sha


@pytest.fixture
def cfg(tmp_path):
    c = load_config(env={"ALERT_WATCH_STATE": str(tmp_path / "state")})
    return dataclasses.replace(c, projects_dir=tmp_path)


def issues(cfg):
    d = cfg.issues_dir
    return sorted(d.glob("*.md")) if d.exists() else []


DENIED_STEP = ("In a Claude session, merge local branch alertwatch/20261205T190201Z-quiet-note into "
               "ai-harness main and push; it touches alertwatch/, a denied path.")


# --- the issues folder is never the real one in tests ----------------------------------

def test_tests_never_write_the_real_issues_folder(tmp_path):
    c = load_config(env={})
    assert c.issues_dir == tmp_path / "cos-issues"


# --- 1a. a denied-path fix is a handoff, not a phone ask --------------------------------

def test_a_branch_that_touches_a_denied_path_is_a_handoff(cfg):
    sha = make_repo(cfg.projects_dir, "ai-harness", "alertwatch/20261205T190201Z-quiet-note",
                    "alertwatch/result.py")
    item = {"ask": "Put the blank note fix live", "step": DENIED_STEP, "about": "alert-watch blank note",
            "changes": ["code"], "tests": "full suite 2731 passed"}
    phone, handed = handoff.split(cfg, [item])
    assert phone == []
    (h,) = handed
    assert h["repo"] == "ai-harness" and h["branch"] == "alertwatch/20261205T190201Z-quiet-note"
    assert h["sha"] == sha and h["denied"] == ["alertwatch/result.py"]


def test_an_alertwatch_branch_that_touches_no_denied_path_stays_a_phone_ask(cfg):
    # A2 on 29 Nov: every alert-watch branch is named alertwatch/..., so the words alone
    # prove nothing. Its diff touched only the reader, so Rex's yes could merge it.
    make_repo(cfg.projects_dir, "splash_poller", "alertwatch/20261129T192401Z-81188b-sex-column",
              "readers/coruche.py")
    item = {"ask": "Put the Coruche gender fix live",
            "step": "Merge branch alertwatch/20261129T192401Z-81188b-sex-column into splash_poller main, "
                    "then restart the 4 live writers, Coruche first.",
            "about": "Coruche reader", "changes": ["code", "restart"]}
    phone, handed = handoff.split(cfg, [item])
    assert phone == [item] and handed == []


def test_a_step_with_no_branch_stays_a_phone_ask(cfg):
    item = {"ask": "Delete old heats", "step": "Delete 93 old heats of meet 11459.", "about": "Lagoa",
            "changes": ["database"]}
    assert handoff.split(cfg, [item, "Old style plain line"]) == ([item, "Old style plain line"], [])


def test_a_wrong_sha_cannot_hide_a_denied_branch(cfg):
    make_repo(cfg.projects_dir, "ai-harness", "alertwatch/r1-x", "watchdog/run.py")
    clean = _git(cfg.projects_dir / "ai-harness", "rev-parse", "origin/main")
    item = {"ask": "x", "step": "Merge branch alertwatch/r1-x into ai-harness main.", "about": "x",
            "sha": clean}
    phone, (h,) = handoff.split(cfg, [item])
    assert phone == [] and h["denied"] == ["watchdog/run.py"]


def test_the_run_may_mark_a_handoff_itself(cfg):
    # The branch is gone (or git cannot read it): the run's own mark still counts.
    item = {"ask": "Put the banner fix live", "step": DENIED_STEP, "about": "banner",
            "changes": ["code"], "session": True, "repo": "ai-harness", "branch": "alertwatch/x",
            "sha": "a" * 40}
    phone, (h,) = handoff.split(cfg, [item])
    assert phone == [] and h["sha"] == "a" * 40


def test_a_branch_that_cannot_be_checked_is_a_handoff(cfg):
    # No repository on disk (or the branch is gone): never a phone ask that may loop.
    item = {"ask": "Put the fix live", "step": "Merge branch alertwatch/r9-x into ai-harness main.",
            "about": "x", "changes": ["code"]}
    phone, (h,) = handoff.split(cfg, [item])
    assert phone == [] and h["unchecked"].startswith("git could not read the branch")
    path, _ = handoff.file(cfg, h, "r9", time.time())
    assert "could not check" in path.read_text()


def test_an_alertwatch_branch_with_no_known_repo_is_a_handoff(cfg):
    item = {"ask": "x", "step": "Merge branch alertwatch/r9-x into main.", "about": "x"}
    phone, (h,) = handoff.split(cfg, [item])
    assert phone == [] and "no repository" in h["unchecked"]


def test_the_handoff_issue_follows_the_template(cfg):
    sha = make_repo(cfg.projects_dir, "ai-harness", "alertwatch/r1-quiet-note", "alertwatch/result.py")
    item = {"ask": "Put the blank note fix live",
            "step": "Merge branch alertwatch/r1-quiet-note into ai-harness main.",
            "about": "alert-watch blank note", "changes": ["code"], "tests": "full suite 2731 passed"}
    _, (h,) = handoff.split(cfg, [item])
    path, created = handoff.file(cfg, h, "r1", time.time())
    assert created and path.parent == cfg.issues_dir
    text = path.read_text()
    assert text.startswith("# ")
    for part in ("Status: new", "Found: ", "Where: ", "## What is wrong", "## Evidence",
                 "## Suggested fix", "## If we leave it"):
        assert part in text
    assert "alertwatch/r1-quiet-note" in text and sha in text and "full suite 2731 passed" in text
    assert "alertwatch/result.py" in text and "runs/r1.json" in text


def test_the_same_topic_updates_one_issue_and_is_not_new(cfg):
    sha = make_repo(cfg.projects_dir, "ai-harness", "alertwatch/r1-quiet-note", "alertwatch/result.py")
    item = {"ask": "x", "step": "Merge branch alertwatch/r1-quiet-note into ai-harness main.",
            "about": "alert-watch blank note", "changes": ["code"]}
    _, (h,) = handoff.split(cfg, [item])
    first, created = handoff.file(cfg, h, "r1", time.time())
    assert created and sha in first.read_text()
    before = first.read_text()
    again, created = handoff.file(cfg, h, "r1", time.time())          # a replay: no change
    assert again == first and not created and first.read_text() == before
    newer = dict(h, sha="b" * 40, branch="alertwatch/r2-quiet-note")
    path, created = handoff.file(cfg, newer, "r2", time.time() + 86400 * 3)
    assert path == first and not created and "b" * 40 in path.read_text()
    assert len(issues(cfg)) == 1


def test_a_handoff_in_a_run_files_an_issue_and_makes_no_ask(env, monkeypatch):
    cfg = env["cfg"]
    sha = make_repo(cfg.projects_dir, "ai-harness", "alertwatch/r1-quiet-note", "alertwatch/result.py")
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "asks")
    monkeypatch.setenv("FAKE_NEEDS", json.dumps([
        {"ask": "Put the blank note fix live", "about": "alert-watch blank note", "changes": ["code"],
         "step": "In a session, merge ai-harness branch alertwatch/r1-quiet-note into main and push.",
         "tests": "full suite passed"}]))
    report(env)
    go(env)
    assert asks.open_asks(env["state"]) == []
    (path,) = issues(cfg)
    assert sha in path.read_text()
    (note,) = sent(env)
    assert note["text"] == "Sent to the Chief of Staff for a session: Put the blank note fix live."
    assert "yes" not in note["text"].lower()
    (rec,) = runs(env)
    assert rec["handoffs"][0]["issue"] == str(path) and rec["handoffs"][0]["new"] is True


def test_a_second_run_on_the_same_handoff_sends_nothing(env, monkeypatch):
    cfg = env["cfg"]
    make_repo(cfg.projects_dir, "ai-harness", "alertwatch/r1-quiet-note", "alertwatch/result.py")
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "asks")
    monkeypatch.setenv("FAKE_NEEDS", json.dumps([
        {"ask": "Put the blank note fix live", "about": "alert-watch blank note", "changes": ["code"],
         "step": "Merge branch alertwatch/r1-quiet-note into ai-harness main."}]))
    report(env)
    go(env)
    report(env, "[CRIT] results:11539 event 7 still has 0 of 48 results")
    go(env)
    assert len(sent(env)) == 1 and len(issues(cfg)) == 1


def test_a_handoff_next_to_a_phone_ask_adds_one_line(env, monkeypatch):
    cfg = env["cfg"]
    make_repo(cfg.projects_dir, "ai-harness", "alertwatch/r1-quiet-note", "alertwatch/result.py")
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "asks")
    monkeypatch.setenv("FAKE_NEEDS", json.dumps([
        {"ask": "Put the blank note fix live", "about": "alert-watch blank note", "changes": ["code"],
         "step": "Merge branch alertwatch/r1-quiet-note into ai-harness main."},
        {"ask": "Set events 1-5 back to MIXED", "about": "Coruche", "changes": ["database"],
         "step": "Set events 1-5 of meet 11850 back to MIXED."}]))
    report(env)
    go(env)
    (note,) = sent(env)
    lines = note["text"].splitlines()
    assert lines[0] == "Coruche labels are wrong"
    assert lines.count("Sent to the Chief of Staff for a session: Put the blank note fix live.") == 1
    assert "A1  Set events 1-5 back to MIXED (database change)." in lines
    assert [a["about"] for a in asks.open_asks(env["state"])] == ["Coruche"]


def test_a_yes_run_that_ends_in_a_handoff_closes_the_ask(env, monkeypatch):
    # 3 Dec: Rex said yes to A4 and A5; the runs could not merge them, so the asks
    # opened again and were reminded for two more days.
    cfg = env["cfg"]
    make_repo(cfg.projects_dir, "ai-harness", "alertwatch/r1-quiet-note", "alertwatch/result.py")
    (a,) = asks.add(env["state"], [{"ask": "Put the blank note fix live", "about": "alert-watch blank note",
                                    "step": "Merge branch alertwatch/r1-quiet-note into ai-harness main.",
                                    "changes": ["code"]}], "r0", time.time())
    with asks.locked(env["state"]) as data:
        asks.find(data, a["id"]).update(status="approved", approved_at=time.time())
    inbox.ensure_dirs(env["state"])
    inbox.add_entry(env["state"], f"do it: {a['step']}", dispatch.REX_SOURCE, eid=f"tg-9-{a['id']}",
                    chat_id="7735693897", extra={"tg_date": int(time.time()), "ask_id": a["id"]})
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "asks")
    monkeypatch.setenv("FAKE_NEEDS", json.dumps([
        {"ask": "Put the blank note fix live", "about": "alert-watch blank note", "changes": ["code"],
         "step": "In a session, merge branch alertwatch/r1-quiet-note into ai-harness main."}]))
    go(env, mode="act")
    assert asks.get(env["state"], a["id"])["status"] == "handed_off"
    assert asks.open_asks(env["state"]) == []
    assert "Waiting on you" not in sent(env)[0]["text"]


def test_a_long_topic_yes_run_that_ends_in_a_handoff_closes_the_ask(env, monkeypatch):
    cfg = env["cfg"]
    make_repo(cfg.projects_dir, "ai-harness", "alertwatch/r1-quiet-note", "alertwatch/result.py")
    about = "alert-watch quiet runs with a blank note are counted as failed runs"   # over 40 characters
    (a,) = asks.add(env["state"], [{"ask": "Put it live", "about": about, "changes": ["code"],
                                    "step": "Merge branch alertwatch/r1-quiet-note into ai-harness main."}],
                    "r0", time.time())
    with asks.locked(env["state"]) as data:
        asks.find(data, a["id"]).update(status="approved", approved_at=time.time())
    inbox.ensure_dirs(env["state"])
    inbox.add_entry(env["state"], f"do it: {a['step']}", dispatch.REX_SOURCE, eid=f"tg-9-{a['id']}",
                    chat_id="7735693897", extra={"tg_date": int(time.time()), "ask_id": a["id"]})
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "asks")
    monkeypatch.setenv("FAKE_NEEDS", json.dumps([
        {"ask": "Put it live", "about": about, "changes": ["code"],
         "step": "Merge branch alertwatch/r1-quiet-note into ai-harness main."}]))
    go(env, mode="act")
    assert asks.get(env["state"], a["id"])["status"] == "handed_off"


def test_a_plain_string_naming_a_denied_branch_is_a_handoff(cfg):
    make_repo(cfg.projects_dir, "ai-harness", "alertwatch/r1-x", "watchdog/run.py")
    phone, (h,) = handoff.split(cfg, ["Merge branch alertwatch/r1-x into ai-harness main."])
    assert phone == [] and h["denied"] == ["watchdog/run.py"]


def test_a_second_report_with_its_own_story_keeps_the_note():
    # Two reports: one ended in a handoff already filed, the other needs Rex but asks
    # nothing (a blocker explained in the note). The note must still go out.
    rec = {"result": {"note": "The meet site is down; nothing to do until it is back.",
                      "entries": [{"id": "1", "verdict": "needs_rex"}, {"id": "2", "verdict": "needs_rex"}]},
           "handoffs": [{"ask": "x", "about": "y", "issue": "/p", "new": False}]}
    assert notes.run_note(rec) == "The meet site is down; nothing to do until it is back."


def test_the_daily_reminder_names_up_to_twenty_asks(cfg):
    made = [asks.add(cfg.state_dir, [{"ask": f"Ask {i}", "about": f"t{i}", "step": f"Step {i}."}], "r",
                     _lisbon(3, 8))[0] for i in range(12)]
    text = rem(cfg, _lisbon(3, 11))
    assert all(a["id"] in text for a in made) and "more: reply list" not in text


def test_an_open_phone_ask_on_the_handed_off_topic_closes(cfg):
    (a,) = asks.add(cfg.state_dir, [{"ask": "x", "about": "alert-watch blank note", "step": "Merge it."}],
                    "r0", time.time())
    closed = asks.hand_off(cfg.state_dir, ["alert-watch blank note"], [], "r1", time.time())
    assert [c["id"] for c in closed] == [a["id"]]
    assert asks.get(cfg.state_dir, a["id"])["status"] == "handed_off"
    assert "Chief of Staff" in asks.state_words(asks.get(cfg.state_dir, a["id"]))


def test_a_phone_ask_the_same_run_made_on_the_topic_stays_open(cfg):
    (a,) = asks.add(cfg.state_dir, [{"ask": "x", "about": "disk", "step": "Delete old logs."}],
                    "r1", time.time())
    assert asks.hand_off(cfg.state_dir, ["disk"], [], "r1", time.time()) == []
    assert asks.get(cfg.state_dir, a["id"])["status"] == "open"


def test_a_broken_retry_record_is_logged_and_dropped(env, capsys):
    inbox.ensure_dirs(env["state"])
    st = {"unfiled_handoffs": [{"nope": 1}]}
    dispatch.retry_handoffs(env["cfg"], st, time.time())
    assert "unfiled_handoffs" not in st
    assert "dropped an unreadable handoff retry record" in capsys.readouterr().out


def test_a_failed_issue_write_is_tried_again_and_never_becomes_an_ask(env, monkeypatch):
    cfg = env["cfg"]
    make_repo(cfg.projects_dir, "ai-harness", "alertwatch/r1-quiet-note", "alertwatch/result.py")
    cfg.issues_dir.parent.mkdir(parents=True, exist_ok=True)
    cfg.issues_dir.write_text("not a folder")                       # the write fails
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "asks")
    monkeypatch.setenv("FAKE_NEEDS", json.dumps([
        {"ask": "Put the blank note fix live", "about": "alert-watch blank note", "changes": ["code"],
         "step": "Merge branch alertwatch/r1-quiet-note into ai-harness main."}]))
    report(env)
    go(env)
    assert asks.open_asks(env["state"]) == []
    assert "could not be filed for the Chief of Staff yet" in sent(env)[0]["text"]
    (old,) = asks.add(env["state"], [{"ask": "x", "about": "alert-watch blank note", "step": "Merge it."}],
                      "earlier-run", time.time())
    cfg.issues_dir.unlink()
    go(env)                                                         # the next pass files it
    assert len(issues(cfg)) == 1
    assert asks.get(env["state"], old["id"])["status"] == "handed_off"


# --- 1b. reminders: one combined message a day --------------------------------------------

def _lisbon(day, h, m=0):
    return dt.datetime(2026, 12, day, h, m, tzinfo=asks.TZ).timestamp()


def rem(cfg, t, status="accepted"):
    return asks.reminder(cfg, t, lambda text: status)


def test_at_most_one_reminder_a_day_with_every_open_ask(cfg):
    a = asks.add(cfg.state_dir, [{"ask": "One", "about": "a", "step": "Step one."}], "r1", _lisbon(3, 9))[0]
    b = asks.add(cfg.state_dir, [{"ask": "Two", "about": "b", "step": "Step two."}], "r2", _lisbon(3, 10))[0]
    first = rem(cfg, _lisbon(3, 11))
    assert first.startswith("Reminder.\nWaiting on you:") and a["id"] in first and b["id"] in first
    for h in (12, 15, 18, 21):
        assert rem(cfg, _lisbon(3, h)) is None                     # the same day: nothing more
    assert rem(cfg, _lisbon(4, 7)) is None                          # quiet hours
    nxt = rem(cfg, _lisbon(4, 8, 1))
    assert a["id"] in nxt and b["id"] in nxt


def test_a_new_ask_waits_for_tomorrow_once_today_is_used(cfg):
    asks.add(cfg.state_dir, [{"ask": "One", "about": "a", "step": "Step one."}], "r1", _lisbon(3, 8))
    assert rem(cfg, _lisbon(3, 10))
    late = asks.add(cfg.state_dir, [{"ask": "Two", "about": "b", "step": "Step two."}], "r2", _lisbon(3, 11))[0]
    assert rem(cfg, _lisbon(3, 14)) is None
    assert late["id"] in rem(cfg, _lisbon(4, 9))


def test_every_open_ask_is_listed_with_a_count_for_the_rest(cfg):
    made = [asks.add(cfg.state_dir, [{"ask": f"Ask {i}", "about": f"t{i}", "step": f"Step {i}."}], "r",
                     _lisbon(3, 8))[0] for i in range(asks.REMINDER_MAX + 2)]
    text = rem(cfg, _lisbon(3, 11))
    assert made[0]["id"] in text and "and 2 more: reply list." in text
    assert rem(cfg, _lisbon(3, 11, 1)) is None


def test_news_in_the_daily_message_also_lists_what_waits(cfg):
    old = asks.add(cfg.state_dir, [{"ask": "Old", "about": "o", "step": "Old step."}], "r0", _lisbon(1, 9))[0]
    new = asks.add(cfg.state_dir, [{"ask": "New", "about": "n", "step": "New step."}], "r1", _lisbon(3, 9))[0]
    asks.shown(cfg.state_dir, f"{new['id']}", _lisbon(3, 9, 30))
    text = rem(cfg, _lisbon(3, 10))                     # the old ask expired: news, so it goes out
    assert f"Closed with no answer: {old['id']}" in text and new["id"] in text


def test_a_failed_reminder_does_not_use_up_the_day(cfg):
    a = asks.add(cfg.state_dir, [{"ask": "One", "about": "a", "step": "Step one."}], "r1", _lisbon(3, 8))[0]
    assert rem(cfg, _lisbon(3, 10), "failed") is None
    assert a["id"] in rem(cfg, _lisbon(3, 10, 1))


def test_an_ask_named_in_a_note_today_waits(cfg):
    a = asks.add(cfg.state_dir, [{"ask": "One", "about": "a", "step": "Step one."}], "r1", _lisbon(3, 9))[0]
    asks.shown(cfg.state_dir, f"Waiting on you: {a['id']}", _lisbon(3, 9))
    assert rem(cfg, _lisbon(3, 10)) is None                         # shown an hour ago
    assert a["id"] in rem(cfg, _lisbon(3, 11, 30))


# --- 1c. an expired ask files an issue ---------------------------------------------------

def test_an_expired_ask_files_an_issue_and_says_so_once(cfg):
    a = asks.add(cfg.state_dir, [{"ask": "Free some disk", "about": "server disk",
                                  "step": "Remove old worktrees."}], "r1", _lisbon(3, 9))[0]
    rem(cfg, _lisbon(3, 11))
    text = rem(cfg, _lisbon(5, 12))                                 # past 48 h
    assert asks.get(cfg.state_dir, a["id"])["status"] == "expired"
    assert f"Closed with no answer: {a['id']}. Sent to the Chief of Staff." in text
    (path,) = issues(cfg)
    body = path.read_text()
    assert a["id"] in body and "Remove old worktrees." in body and "Status: new" in body
    rem(cfg, _lisbon(6, 12))
    assert len(issues(cfg)) == 1


def test_an_expired_ask_on_a_handed_off_topic_updates_that_issue(cfg):
    h = {"ask": "Free some disk", "step": "Merge branch alertwatch/x into ai-harness main.",
         "about": "server disk", "topic": "server disk", "repo": "ai-harness", "branch": "alertwatch/x",
         "sha": "c" * 40, "denied": ["watchdog/run.py"], "tests": ""}
    path, _ = handoff.file(cfg, h, "r0", _lisbon(3, 8))
    a = asks.add(cfg.state_dir, [{"ask": "Free some disk", "about": "server disk",
                                  "step": "Remove old worktrees."}], "r1", _lisbon(3, 9))[0]
    rem(cfg, _lisbon(5, 12))
    assert issues(cfg) == [path] and a["id"] in path.read_text()


# --- 1d. a reopened ask starts its count again --------------------------------------------

def test_a_reopened_ask_resets_its_reminder_count_and_age(cfg):
    a = asks.add(cfg.state_dir, [{"ask": "One", "about": "a", "step": "Step one."}], "r1", _lisbon(3, 9))[0]
    with asks.locked(cfg.state_dir) as data:
        asks.find(data, a["id"]).update(reminders=5, status="approved", approved_at=_lisbon(4, 9))
    asks.reopen(cfg.state_dir, [a["id"]], _lisbon(4, 10))
    got = asks.get(cfg.state_dir, a["id"])
    assert got["status"] == "open" and got["reminders"] == 0 and got["created_at"] == _lisbon(4, 10)
    rem(cfg, _lisbon(5, 12))                                        # 48 h from the first ask, not from now
    assert asks.get(cfg.state_dir, a["id"])["status"] == "open"


# --- 2. one failed alert-watch run is one message ----------------------------------------

from watchdog.triage import check_alertwatch  # noqa: E402


def test_the_watchdog_does_not_page_about_one_failed_run():
    assert check_alertwatch(None, paused=False, newest_run_status="failed").level == "ok"


def test_the_watchdog_still_pages_for_a_stale_inbox_a_long_pause_and_a_stuck_run():
    assert check_alertwatch(1500.0, paused=False, newest_run_status="failed").level == "warn"
    assert check_alertwatch(None, paused=True, newest_run_status=None,
                            paused_age_s=7 * 3600).level == "warn"
    stuck = check_alertwatch(None, paused=False, newest_run_status="stuck")
    assert stuck.level == "warn" and "~/.local/state/alert-watch/runs/" in stuck.summary


def test_watchdog_texts_name_the_real_runs_folder():
    lost = check_alertwatch(None, paused=False, newest_run_status=None, note_status="failed")
    assert "~/.local/state/alert-watch/runs/" in lost.summary
    for s in (lost, check_alertwatch(None, paused=False, newest_run_status="stuck")):
        assert "ai-harness/alertwatch/runs" not in s.summary
    prompt = (Path(__file__).resolve().parents[1] / "watchdog" / "prompts" / "investigate.md").read_text()
    assert "~/.local/state/alert-watch/runs/" in prompt


def test_a_stuck_run_reaches_the_check_as_stuck(tmp_path, monkeypatch):
    from watchdog import run
    state = tmp_path / "state"
    monkeypatch.setenv("ALERT_WATCH_STATE", str(state))
    inbox.ensure_dirs(state)
    (state / "ENABLED").write_text("")
    now = time.time()
    ledger.write_run(state, {"run_id": "a", "started_at": now - 2 * 3600, "status": "running"})
    s = run.alertwatch_status(now)
    assert s.level == "warn" and "stuck" in s.summary


def test_a_failed_newest_run_is_quiet_in_the_watchdog(tmp_path, monkeypatch):
    from watchdog import run
    state = tmp_path / "state"
    monkeypatch.setenv("ALERT_WATCH_STATE", str(state))
    inbox.ensure_dirs(state)
    (state / "ENABLED").write_text("")
    now = time.time()
    ledger.write_run(state, {"run_id": "a", "started_at": now - 60, "status": "failed"})
    assert run.alertwatch_status(now).level == "ok"


WATCHDOG_SRC = "timeout < bash run-watchdog.sh < bash run-watchdog.sh"
NARRATIVE = ("\U0001f527 Watchdog — 1 issue(s)\n"
             "⚠️ alertwatch: a report has waited 25 min in the inbox.\n"
             "  → cause: unknown.\n"
             "  → fix: open the newest file in ~/.local/state/alert-watch/runs/.")
DIRECT = ("Watchdog alert (Saturday 2026-12-05 22:00 WET)\n"
          "[WARN] alertwatch: alert-watch: a report has waited 25 min in the inbox\n\n"
          "(sent without the AI investigator; a diagnosis may follow)")
MIXED = ("\U0001f527 Watchdog — 2 issue(s)\n"
         "⚠️ alertwatch: a report has waited 25 min in the inbox.\n"
         "  → fix: check it.\n"
         "⚠️ cron:discover: 3 error marker(s) in recent discover log\n"
         "  → fix: read the log.")


@pytest.mark.parametrize("text", [NARRATIVE, DIRECT])
def test_alert_watch_ignores_a_watchdog_page_only_about_itself(text):
    assert rules.classify({"source": WATCHDOG_SRC, "text": text}, rules.load_rules()) == (
        "ignore", "watchdog-about-alert-watch")


def test_a_watchdog_page_with_another_problem_is_still_looked_at():
    action, _ = rules.classify({"source": WATCHDOG_SRC, "text": MIXED}, rules.load_rules())
    assert action == "look"


def test_the_same_words_from_another_sender_are_looked_at():
    action, _ = rules.classify({"source": "bash run-expect.sh", "text": DIRECT}, rules.load_rules())
    assert action == "look"
