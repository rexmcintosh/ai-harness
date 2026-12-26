"""One council command end to end on the plans: what the report and the log say, what exits non-zero,
and what happens when a plan is out. The child runner is faked; everything above it is the real code."""
import functools
import io
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from council import cli, plans, sweep
from council.config import Settings, load_panels
from council.engine import run_panel
from council.models import Member, Panel
from council.plans import PlanClient, PlanConfig, RunClient
from tests.test_council_plans_client import FakeRun, _alive, agy_stream, claude_stream, codex_stream

REPO = Path(__file__).parents[1]
CHAIR_REPLY = {"recommendation": "ship it", "confidence": 8}
SEAT_REPLY = {"stance": "approve", "headline": "fine", "findings": [], "suggestions": []}
VOTE_REPLY = {"pick": "a.py", "ranking": ["a.py", "b.py"], "rationale": "shorter"}
COMPARE_CHAIR_REPLY = {"winner": "a.py", "rationale": "shorter", "ranking": ["a.py", "b.py"], "confidence": 7}

ROUTES = [
    {"match": "codex-chair", "tool": "codex", "model": "gpt-chair",
     "fallback": {"tool": "claude", "model": "claude-chair"}},
    {"match": "claude-", "tool": "claude", "model": "claude-seat",
     "fallback": {"tool": "codex", "model": "gpt-seat"}},
    {"match": "*", "tool": "codex", "model": "gpt-seat",
     "fallback": {"tool": "claude", "model": "claude-seat"}},
]
PANEL = Panel("code-review", "review", [Member("Eng Manager", "codex-seat", "you are eng"),
                                        Member("Inversion Founder", "claude-seat", "you are founder"),
                                        Member("Adversary", "codex-seat", "you are adversary")],
              chair_model="codex-chair")
SETTINGS = Settings(default_panel="code-review", router_model="router", chair_model="codex-chair",
                    plans={"routes": ROUTES})


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    (h / ".codex").mkdir(parents=True)
    (h / ".codex" / "auth.json").write_text(json.dumps({"auth_mode": "chatgpt", "OPENAI_API_KEY": None}))
    return h


def chair_or_seat(call, *, seat=SEAT_REPLY, chair=CHAIR_REPLY, compare_chair=None):
    """What the fake tools answer: the chair for a chair's model, a seat for the rest."""
    chair_model = "gpt-chair" in call.argv or "claude-chair" in call.argv
    text = json.dumps((compare_chair or chair) if chair_model else seat)
    return SimpleNamespace(returncode=0, stdout=stream_for(call, text), stderr="")


def stream_for(call, text):
    if _tool(call) == "agy":
        return agy_stream(text, model=call.argv[call.argv.index("--model") + 1])
    return claude_stream(text) if _tool(call) == "claude" else codex_stream(text)


def _tool(call):
    return Path(call.argv[0]).name


def tool_run(**kw):
    return FakeRun(on_exec=lambda call: chair_or_seat(call, **kw))


def with_limit(*out):
    """The named tools answer with their plan-limit error; the other one works."""
    def on_exec(call):
        if _tool(call) not in out:
            return chair_or_seat(call)
        stream = (claude_stream("Claude AI usage limit reached|1794196800", is_error=True, subtype="error")
                  if _tool(call) == "claude" else codex_stream(failed="You've hit your usage limit."))
        return SimpleNamespace(returncode=1, stdout=stream, stderr="")
    return FakeRun(on_exec=on_exec)


def make_run(home, *, run=None, find=None, command="review", environ=None, routes=ROUTES, google_ok=False):
    run = run or tool_run()
    env = {"PATH": "/usr/bin", "HOME": str(home), "LANG": "C.UTF-8", **(environ or {})}
    client = PlanClient(PlanConfig(routes=routes), environ=env, run=run, google_ok=google_ok,
                        find=find or (lambda name, environ: f"/opt/{name}"))
    return RunClient(client, command=command), run


def run_cli(args, client, capsys, *, panel=PANEL):
    rc = cli.main(args, _settings=SETTINGS, _panels={panel.name: panel}, _client=client)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def ask(fmt="md"):
    return ["ask", "should we ship?", "--panel", "code-review", "--format", fmt]


def banner_of(out):
    return out[:out.index("## Council")]


# --- the report -------------------------------------------------------------------------------

@pytest.mark.parametrize("fmt", ["md", "term"])
def test_banner_is_the_very_first_thing_in_both_formats(home, capsys, fmt):
    client, _ = make_run(home)
    rc, out, err = run_cli(ask(fmt), client, capsys)
    assert (rc, err) == (0, "")
    assert "Council run" in out.splitlines()[0]
    banner = banner_of(out)
    assert "Model families that answered: 2 (OpenAI, Claude)" in banner
    assert "It counts as a council review" in banner
    assert "REDUCED" not in banner and "INCOMPLETE" not in banner
    assert "Eng Manager: codex/gpt-seat" in banner
    assert "Inversion Founder: claude/claude-seat" in banner
    assert "Adversary: codex/gpt-seat" in banner
    assert "Chair: codex/gpt-chair" in banner


def test_the_family_count_leaves_out_failed_calls_and_the_router(home, capsys):
    def only_codex_answers(call):
        if _tool(call) == "claude":
            return SimpleNamespace(returncode=1, stdout="", stderr="claude is down")
        return chair_or_seat(call, seat={**SEAT_REPLY, "panel": "code-review"})
    client, _ = make_run(home, run=FakeRun(on_exec=only_codex_answers))
    rc, out, _ = run_cli(ask(), client, capsys)
    assert rc == 0
    assert "Model families that answered: 1 (OpenAI)" in banner_of(out)


def test_raw_panel_and_the_chair_see_the_model_that_really_answered(home, capsys):
    client, run = make_run(home)
    _, out, _ = run_cli(ask(), client, capsys)
    assert "#### Eng Manager · codex/gpt-seat" in out
    chair_call = [c for c in run.execs() if "gpt-chair" in c.argv][0]
    assert "Eng Manager (codex/gpt-seat)" in chair_call.input


def test_router_row_appears_when_the_router_ran(home, capsys):
    client, _ = make_run(home, run=tool_run(seat={**SEAT_REPLY, "panel": "code-review"}))
    rc, out, _ = run_cli(["ask", "q", "--format", "md"], client, capsys)
    assert rc == 0
    assert "Router: codex/gpt-seat" in banner_of(out)


# --- a plan is out ----------------------------------------------------------------------------

@pytest.mark.parametrize("out_tool,other,chair", [("codex", "claude/claude-seat", "claude/claude-chair"),
                                                  ("claude", "codex/gpt-seat", "codex/gpt-chair")])
def test_a_plan_at_its_limit_gives_a_complete_run_marked_as_reduced(home, capsys, out_tool, other, chair):
    client, run = make_run(home, run=with_limit(out_tool))
    rc, out, err = run_cli(ask(), client, capsys)
    assert (rc, err) == (0, "")
    assert "COUNCIL RUN, REDUCED PANEL" in out.splitlines()[0]
    banner = banner_of(out)
    assert f"Out: {out_tool}: plan limit reached" in banner
    assert "Model families that answered: 1" in banner
    assert "It counts as a council review" in banner
    for seat in ("Eng Manager", "Inversion Founder", "Adversary"):
        assert f"{seat}: {other}" in banner
    assert f"Chair: {chair}" in banner
    chair_call = [c for c in run.execs() if chair.split("/")[1] in c.argv][-1]
    assert f"Adversary ({other})" in chair_call.input          # the chair knows who really spoke
    assert _log_rows()[-1]["out"] == [out_tool]


def test_a_limit_that_lands_mid_run_keeps_the_answers_already_given(home, capsys, monkeypatch):
    seen = {"codex": 0}
    def second_call_hits_the_limit(call):
        if _tool(call) == "codex":
            seen["codex"] += 1
            if seen["codex"] > 1:
                return SimpleNamespace(returncode=1, stdout=codex_stream(failed="usage_limit_reached"), stderr="")
        return chair_or_seat(call)
    monkeypatch.setattr(cli, "run_panel",
                        lambda panel, context, c, **kw: run_panel(panel, context, c, **{**kw, "max_workers": 1}))
    client, _ = make_run(home, run=FakeRun(on_exec=second_call_hits_the_limit))
    rc, out, _ = run_cli(ask(), client, capsys)
    banner = banner_of(out)
    assert rc == 0 and "REDUCED PANEL" in banner
    assert "Eng Manager: codex/gpt-seat" in banner
    assert "Adversary: claude/claude-seat" in banner
    assert "Chair: claude/claude-chair" in banner


def test_both_plans_out_is_never_a_pass(home, capsys):
    client, _ = make_run(home, run=with_limit("claude", "codex"))
    rc, out, err = run_cli(ask(), client, capsys)
    assert rc == plans.EXIT_INCOMPLETE
    assert "INCOMPLETE" in out.splitlines()[0]
    assert "all 3 seats failed" in err and "not a passed review" in err


# --- the Google seat --------------------------------------------------------------------------

NEON_ROUTES = [{"match": "neon-seat", "tool": "agy", "model": "gemini-seat", "timeout": 200,
                "fallback": {"tool": "codex", "model": "gpt-seat",
                             "fallback": {"tool": "claude", "model": "claude-seat"}}}, *ROUTES]
NEON_PANEL = Panel("code-review", "review", [Member("Eng Manager", "codex-seat", "you are eng"),
                                             Member("Security Officer", "neon-seat", "you are security"),
                                             Member("Adversary", "codex-seat", "you are adversary")],
                   chair_model="codex-chair")


def agy_answers(**kw):
    """agy gives this reply (a string is a crash, "slow" is our own time limit); the others work."""
    def on_exec(call):
        if _tool(call) != "agy":
            return chair_or_seat(call)
        if kw.get("slow"):
            raise subprocess.TimeoutExpired(call.argv, call.timeout)
        return SimpleNamespace(returncode=kw.get("rc", 0), stderr=kw.get("stderr", ""),
                               stdout=kw["stdout"] if "stdout" in kw else agy_stream(json.dumps(SEAT_REPLY)))
    return FakeRun(on_exec=on_exec)


def neon_run(home, run, *, google_ok=True):
    return make_run(home, run=run, routes=NEON_ROUTES, google_ok=google_ok)


def test_three_families_answer_when_google_may_be_used(home, capsys):
    client, _ = neon_run(home, agy_answers())
    rc, out, _ = run_cli(ask(), client, capsys, panel=NEON_PANEL)
    banner = banner_of(out)
    assert rc == 0 and "Council run" in out.splitlines()[0]
    assert "Security Officer: agy/gemini-seat" in banner
    assert "Model families that answered: 2 (OpenAI, Google)" in banner


SIGNED_OUT = {"rc": 1, "stdout": json.dumps({"event": "result", "result": {
    "status": "ERROR", "error": "authentication failed or timed out"}}), "stderr": "authentication required. Run 'agy' to log in"}
AT_LIMIT = {"rc": 1, "stdout": agy_stream("", status="ERROR", error="429 weekly quota exhausted")}


@pytest.mark.parametrize("reply,why,out_tools", [
    (SIGNED_OUT, "Out: agy: not logged in", ["agy"]),
    (AT_LIMIT, "Out: agy: plan limit reached", ["agy"]),
    ({"slow": True}, "One call moved: agy: timed out after 200s", []),
    ({"stdout": agy_stream("half", finished_reason="print_timeout")}, "One call moved: agy: timed out after 185s", []),
    ({"rc": 3, "stdout": agy_stream("", status="ERROR", error="blocked by content safety filters")},
     "One call moved: agy: blocked by content safety filters", []),
])
def test_a_google_seat_that_cannot_answer_is_replaced_and_marked(home, capsys, reply, why, out_tools):
    client, _ = neon_run(home, agy_answers(**reply))
    rc, out, err = run_cli(ask(), client, capsys, panel=NEON_PANEL)
    assert rc == 0 and (err == "" or reply.get("slow"))      # then no session name is known to delete
    banner = banner_of(out)
    assert "COUNCIL RUN, REDUCED PANEL" in out.splitlines()[0]
    assert why in banner and "It counts as a council review" in banner
    assert "Security Officer: codex/gpt-seat" in banner and "(failed)" not in banner
    assert "#### Security Officer · codex/gpt-seat" in out
    assert _log_rows()[-1]["out"] == out_tools


def test_where_google_may_not_be_used_it_never_starts_and_the_run_is_a_normal_one(home, capsys):
    client, run = neon_run(home, agy_answers(), google_ok=False)
    rc, out, _ = run_cli(ask(), client, capsys, panel=NEON_PANEL)
    banner = banner_of(out)
    assert rc == 0 and not run.execs("agy")
    assert "Council run" in out.splitlines()[0]                 # a choice, not a plan that is out
    assert "Google was not used: this repository is not on the list" in banner
    assert "Security Officer: codex/gpt-seat" in banner


def test_without_google_and_with_codex_out_claude_still_answers(home, capsys):
    client, _ = neon_run(home, with_limit("codex"), google_ok=False)
    rc, out, _ = run_cli(ask(), client, capsys, panel=NEON_PANEL)
    assert rc == 0 and "Security Officer: claude/claude-seat" in banner_of(out)


def test_agy_alone_cannot_hold_a_run(home, capsys):
    client, run = make_run(home, routes=NEON_ROUTES, google_ok=True,
                           find=lambda name, environ: "/opt/agy" if name == "agy" else None)
    assert run_cli(ask(), client, capsys, panel=NEON_PANEL)[0] == plans.EXIT_INCOMPLETE
    assert run.calls == []


@pytest.fixture
def repos(tmp_path):
    for name in ("open", "private"):
        (tmp_path / name).mkdir()
        subprocess.run(["git", "init", "-q", str(tmp_path / name)], check=True)
        (tmp_path / name / "f.py").write_text("x")
        subprocess.run(["git", "-C", str(tmp_path / name), "add", "."], check=True)
    (tmp_path / "loose.diff").write_text("x")
    return tmp_path


@pytest.mark.parametrize("cwd,paths,allowed", [
    ("open", [], True),
    ("open", ["open/f.py"], True),
    ("private", [], False),
    ("open", ["private/f.py"], False),              # from an allowed folder, someone else's file
    ("private", ["open/f.py"], False),
    ("open", ["open/f.py", "private/f.py"], False),
    ("open", ["loose.diff"], False),                # nothing says whose it is
    (".", [], False),                               # not a repository
])
def test_work_goes_to_google_only_from_a_listed_repository(repos, monkeypatch, cwd, paths, allowed):
    monkeypatch.setenv("HOME", str(repos))
    config = PlanConfig(google_repos=["open"])
    assert plans.google_allowed_for(config, repos / cwd, [repos / p for p in paths]) is allowed


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          check=True, capture_output=True, text=True).stdout


@pytest.fixture
def two_diffs(repos):
    """For each repository a diff of a changed file, and one of a new file. All committed."""
    diffs = {}
    for name in ("open", "private"):
        repo = repos / name
        (repo / "f.py").write_text(f"first {name}\n")
        _git(repo, "add", "."); _git(repo, "commit", "-qm", "one")
        (repo / "new.py").write_text(f"new {name}\n")
        _git(repo, "add", "."); _git(repo, "commit", "-qm", "two")
        (repo / "f.py").write_text(f"second {name}\n")
        _git(repo, "add", "."); _git(repo, "commit", "-qm", "three")
        diffs[name] = (_git(repo, "diff", "HEAD~1..HEAD"), _git(repo, "diff", "HEAD~2..HEAD~1"))
    return diffs


def test_a_diff_is_known_by_the_repository_that_holds_its_files(repos, two_diffs):
    changed, added = two_diffs["open"]
    assert plans.diff_is_from(repos / "open", changed) and plans.diff_is_from(repos / "open", added)
    for foreign in two_diffs["private"]:
        assert not plans.diff_is_from(repos / "open", foreign)
        assert not plans.diff_is_from(repos / "open", changed + foreign)     # one foreign file is enough
    assert not plans.diff_is_from(repos / "open", "just some notes")
    assert not plans.diff_is_from(repos / "open", "private notes first\n" + changed)
    assert not plans.diff_is_from(repos / "open", changed + "private notes last\n")
    assert not plans.diff_is_from(repos / "open", changed + re.sub(r"(?m)^index .*\n", "", two_diffs["private"][0]))
    assert not plans.diff_is_from(repos / "open", "")
    assert not plans.diff_is_from(repos, changed)                             # not a repository


def test_a_private_fork_that_shares_the_old_file_is_refused(repos, two_diffs):
    _git(repos, "clone", "-q", str(repos / "open"), str(repos / "fork"))
    (repos / "fork" / "f.py").write_text("private work\n")
    assert not plans.diff_is_from(repos / "open", _git(repos / "fork", "diff"))
    (repos / "private" / "empty.py").write_text(""); (repos / "open" / "empty.py").write_text("")
    for name in ("open", "private"):
        _git(repos / name, "add", "."); _git(repos / name, "commit", "-qm", "empty")
    (repos / "private" / "empty.py").write_text("private work\n")
    assert not plans.diff_is_from(repos / "open", _git(repos / "private", "diff"))


def test_a_diff_that_was_changed_by_hand_is_refused(repos, two_diffs):
    changed, _ = two_diffs["open"]
    assert "+second open\n" in changed
    for edited in (changed + "+private work\n", changed + "-private work\n", changed + " private work\n",
                   changed.replace("@@\n", "@@ private work\n"), changed.replace("second open", "private work"),
                   changed.replace("--- a/f.py", "similarity index private work\n--- a/f.py")):
        assert edited != changed and not plans.diff_is_from(repos / "open", edited)


def test_ordinary_diffs_pass_and_those_with_nothing_to_check_do_not(repos, two_diffs):
    repo = repos / "open"
    body = "def one():\n    a = 1\n\n\n    b = 2\n    c = 3\n    d = 4\n    return b"          # no newline at the end
    (repo / "g.py").write_text(body)
    _git(repo, "add", "."); _git(repo, "commit", "-qm", "g")
    (repo / "g.py").write_bytes(body.replace("return b", "return c\r\n\n\u00e9").encode())
    _git(repo, "mv", "new.py", "renamed.py"); (repo / "renamed.py").write_text("new open\nand more\n")
    _git(repo, "rm", "-q", "f.py"); _git(repo, "add", "."); _git(repo, "commit", "-qm", "all")
    diff = _git(repo, "diff", "-M10", "HEAD~1..HEAD")
    assert "No newline at end" in diff and "rename to" in diff and "@@ def one" in diff and "deleted file" in diff
    assert plans.diff_is_from(repo, diff)
    _git(repo, "mv", "renamed.py", "again.py"); _git(repo, "commit", "-qm", "bare rename")
    assert not plans.diff_is_from(repo, _git(repo, "diff", "-M", "HEAD~1..HEAD"))


@pytest.mark.parametrize("source,used", [("open", True), ("private", False)])
def test_a_piped_diff_goes_to_google_only_from_its_own_repository(home, capsys, monkeypatch, repos, two_diffs, source, used):
    monkeypatch.chdir(repos / "open")
    monkeypatch.setattr("sys.stdin", io.StringIO(two_diffs[source][0]))
    client, run = neon_run(home, agy_answers())
    rc, out, _ = run_cli(["review", "-", "--format", "md"], client, capsys, panel=NEON_PANEL)
    assert rc == 0 and bool(run.execs("agy")) is used
    assert ("Google was not used: the text on stdin is not a git diff" in out) is not used


def test_a_question_with_piped_text_never_goes_to_google(home, capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("notes"))
    client, run = neon_run(home, agy_answers())
    assert run_cli([*ask(), "--file", "-"], client, capsys, panel=NEON_PANEL)[0] == 0
    assert run.execs("codex") and not run.execs("agy")


@pytest.mark.parametrize("name,folder_allowed", [("state.json", False), (".hidden", True), ("__pycache__/f.pyc", True)])
def test_a_file_that_git_does_not_track_keeps_its_folder_away_from_google(repos, name, folder_allowed):
    folder = repos / "open"
    (folder / ".gitignore").write_text("state.json\n__pycache__/\n")
    (folder / name).parent.mkdir(exist_ok=True)
    (folder / name).write_text("private state")
    config = PlanConfig(google_repos=["open"])
    assert plans.google_allowed_for(config, folder, [folder]) is folder_allowed
    assert not plans.google_allowed_for(config, folder, [folder / name])       # `ask --file` reads any file
    assert plans.google_allowed_for(config, folder, [folder / "f.py"])


def test_the_owners_own_file_adds_a_repository(repos, monkeypatch):
    monkeypatch.setenv("HOME", str(repos))
    assert not plans.google_allowed(PlanConfig(), "private")
    (repos / ".config" / "council").mkdir(parents=True)
    (repos / ".config" / "council" / "google-repos.txt").write_text("# mine\nprivate\n")
    assert plans.google_allowed(PlanConfig(), "private")
    assert not plans.google_allowed(PlanConfig(), "other") and not plans.google_allowed(PlanConfig(), None)


@pytest.mark.parametrize("argv,seen", [
    (["review", "a.py"], ["a.py"]), (["review", "-"], []), (["review", "--diff"], []), (["sweep", "src"], ["src"]),
    (["ask", "q", "--file", "a.py", "--file", "-"], ["a.py"]), (["compare", "--task", "t", "a.py", "b.py"], ["a.py", "b.py"]),
])
def test_every_file_a_command_names_is_checked_before_a_client_exists(monkeypatch, argv, seen):
    asked = []
    monkeypatch.setattr(cli, "_build_client", lambda cmd, settings, paths=(): asked.extend(paths))
    monkeypatch.setattr(cli, "_dispatch", lambda *a: 0)
    assert cli.main(argv) == 0
    assert asked == seen


# --- exit codes -------------------------------------------------------------------------------

def failing(kind):
    """A tool run where `kind` of the calls fail: all, chair, two (of three seats), one."""
    count = {"seat": 0}
    def on_exec(call):
        is_chair = "gpt-chair" in call.argv or "claude-chair" in call.argv
        bad = SimpleNamespace(returncode=1, stdout="", stderr="tool exploded")
        if kind == "chair" and is_chair:
            return bad
        if not is_chair:
            count["seat"] += 1
            if kind == "seats" or (kind == "two" and count["seat"] <= 2) or (kind == "one" and count["seat"] == 1):
                return bad
        return chair_or_seat(call)
    return FakeRun(on_exec=on_exec)


@pytest.mark.parametrize("kind,word", [("seats", "seats failed"), ("chair", "chair failed"), ("two", "2 of 3 seats failed")])
def test_a_failed_run_is_never_a_pass(home, capsys, kind, word):
    client, _ = make_run(home, run=failing(kind))
    rc, out, err = run_cli(ask(), client, capsys)
    assert rc == plans.EXIT_INCOMPLETE
    banner = banner_of(out)                             # the partial report is still shown
    assert "INCOMPLETE" in out.splitlines()[0] and word in banner
    assert "counts as a council review" not in banner
    assert word in err and "not a passed review" in err
    assert kind != "chair" or "tool exploded" in err    # the reason, not only the fact


def test_one_failed_seat_of_three_is_reported_and_still_completes(home, capsys):
    client, _ = make_run(home, run=failing("one"))
    rc, out, _ = run_cli(ask(), client, capsys)
    assert rc == 0
    banner = banner_of(out)
    assert "(failed)" in banner and "INCOMPLETE" not in banner
    assert "counts as a council review" in banner


def test_both_tools_missing_fails_before_any_seat(home, capsys):
    client, run = make_run(home, find=lambda name, environ: None)
    rc, out, err = run_cli(ask(), client, capsys)
    assert rc == plans.EXIT_INCOMPLETE
    assert run.calls == [] and out == ""
    assert "neither the claude nor the codex command was found" in err


def _compare_args(tmp_path):
    (tmp_path / "a.py").write_text("print(1)\n")
    (tmp_path / "b.py").write_text("print(2)\n")
    return ["compare", "--task", "t", str(tmp_path / "a.py"), str(tmp_path / "b.py"), "--panel", "code-review"]


def test_compare_shows_the_banner_and_relabels_votes(home, capsys, tmp_path):
    client, run = make_run(home, run=tool_run(seat=VOTE_REPLY, compare_chair=COMPARE_CHAIR_REPLY), command="compare")
    rc, out, _ = run_cli(_compare_args(tmp_path), client, capsys)
    assert rc == 0
    assert "Council run" in out.splitlines()[0]
    assert "Chair: codex/gpt-chair" in out
    assert "#### Eng Manager · codex/gpt-seat — pick: a.py" in out
    chair_call = [c for c in run.execs() if "gpt-chair" in c.argv][0]
    assert "Eng Manager (codex/gpt-seat)" in chair_call.input


@pytest.mark.parametrize("run,word", [
    (lambda: failing("seats"), "seats failed"),
    (lambda: tool_run(seat=VOTE_REPLY, compare_chair={"rationale": "no idea"}), "chair failed"),
])
def test_a_compare_without_votes_or_a_winner_is_not_a_pass(home, capsys, tmp_path, run, word):
    client, _ = make_run(home, run=run(), command="compare")
    rc, _, err = run_cli(_compare_args(tmp_path), client, capsys)
    assert rc == plans.EXIT_INCOMPLETE and word in err


def test_compare_with_both_tools_missing_stops_before_any_vote(home, capsys, tmp_path):
    client, run = make_run(home, find=lambda name, environ: None, command="compare")
    assert run_cli(_compare_args(tmp_path), client, capsys)[0] == plans.EXIT_INCOMPLETE
    assert run.calls == []


# --- the log ----------------------------------------------------------------------------------

def _log_rows():
    path = Path(os.environ["COUNCIL_LOG"])
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_log_row_records_the_run_and_nothing_private(home, capsys):
    client, _ = make_run(home)
    run_cli(["ask", "SECRET-PROMPT-TEXT", "--panel", "code-review", "--format", "md"], client, capsys)
    [row] = _log_rows()
    assert (row["command"], row["panel"], row["out"], row["chair_ok"]) == ("review", "code-review", [], True)
    assert row["seats"] == {"Eng Manager": "codex/gpt-seat", "Inversion Founder": "claude/claude-seat",
                            "Adversary": "codex/gpt-seat", "Chair": "codex/gpt-chair"}
    assert (row["ok"], row["failed"]) == (3, 0)
    assert row["time"]
    text = Path(os.environ["COUNCIL_LOG"]).read_text()
    assert "SECRET-PROMPT-TEXT" not in text
    assert "you are eng" not in text                  # nor the persona, which is prompt text too


def test_failed_counts_reach_the_log(home, capsys):
    client, _ = make_run(home, run=failing("two"))
    run_cli(ask(), client, capsys)
    row = _log_rows()[-1]
    assert (row["ok"], row["failed"]) == (1, 2)


def test_a_log_that_cannot_be_written_never_changes_the_result(home, capsys, monkeypatch, tmp_path):
    (tmp_path / "file").write_text("x")
    monkeypatch.setenv("COUNCIL_LOG", str(tmp_path / "file" / "nope.jsonl"))
    client, _ = make_run(home)
    rc, out, err = run_cli(ask(), client, capsys)
    assert rc == 0 and "Council run" in out
    assert "could not write the run log" in err


# --- the real entry point ---------------------------------------------------------------------

@pytest.fixture
def world(monkeypatch, home):
    """The real cli.main and the packaged panels, with only the outermost edges replaced. Any use
    of the network is a failure: council needs no key and calls no API."""
    def no_network(*a, **kw):
        raise AssertionError("council reached for the network")
    monkeypatch.setattr(requests.Session, "request", no_network)
    # The packaged seat models are in no fake catalog, so give the fake tool one that has them.
    _settings, _panels, config = _packaged()
    slugs = {r.model for raw in config.routes for r in (config.route(raw["match"]),) if r.tool == "codex"}
    def reply(call):
        chair = "high" in " ".join(call.argv)           # packaged chairs run at high effort
        text = json.dumps(CHAIR_REPLY if chair else {**SEAT_REPLY, "panel": "decision"})
        return SimpleNamespace(returncode=0, stderr="", stdout=stream_for(call, text))
    run = FakeRun(on_exec=reply, catalog=json.dumps({"models": [{"slug": s} for s in slugs]}))
    monkeypatch.setattr(plans, "run_child", run)
    monkeypatch.setattr(plans, "find_tool", lambda name, environ: f"/opt/{name}")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    for name in list(os.environ):
        if name.startswith("VENICE"):
            monkeypatch.delenv(name)
    return run


def test_every_command_runs_on_the_plans_with_no_key_in_the_environment(world, capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(plans, "google_allowed_for", lambda config, cwd, paths=(): True)     # whatever this checkout is called
    assert cli.main(["ask", "q", "--format", "md"]) == 0
    out = capsys.readouterr().out
    assert "Council run" in out.splitlines()[0]
    assert "Router: codex/" in out and "Chair: claude/" in out
    monkeypatch.setattr("sys.stdin", io.StringIO("some change"))
    assert cli.main(["review", "-", "--format", "md"]) == 0
    assert "Chair: codex/" in capsys.readouterr().out
    assert {_tool(c) for c in world.execs()} == {"claude", "codex", "agy"}


@pytest.mark.parametrize("value", ["off", "auto", "force", "sometimes"])
def test_the_old_backup_switch_changes_nothing(world, capsys, monkeypatch, value):
    # Callers and notes still set it. It must neither fail the run nor bring the old route back.
    monkeypatch.setenv("COUNCIL_BACKUP", value)
    assert cli.main(["ask", "q", "--panel", "decision", "--format", "md"]) == 0
    assert world.execs()


def test_a_secret_from_the_environment_never_reaches_a_prompt(world, monkeypatch):
    monkeypatch.setenv("SOME_SERVICE_KEY", "a-secret-value-999")
    cli.main(["ask", "my key is a-secret-value-999", "--panel", "code-review", "--format", "md"])
    assert world.execs()
    assert all("a-secret-value-999" not in call.input for call in world.execs())


def test_an_empty_review_starts_no_tool(world, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert cli.main(["review", "-"]) == 0
    assert world.calls == []


# --- sweep ------------------------------------------------------------------------------------

def _sweep(tmp_path):
    target = tmp_path / "code"
    target.mkdir(exist_ok=True)
    (target / "a.py").write_text("print(1)\n")
    return ["sweep", str(target), "--panel", "code-review"]


def test_sweep_runs_on_the_plans(home, capsys, tmp_path):
    client, run = make_run(home, command="sweep")
    rc, out, _ = run_cli(_sweep(tmp_path), client, capsys)
    assert rc == 0 and run.execs("codex")
    assert "INCOMPLETE" not in out


def test_a_sweep_with_both_plans_out_never_reads_as_a_clean_scan(home, capsys, tmp_path):
    client, _ = make_run(home, run=with_limit("claude", "codex"), command="sweep")
    rc, out, err = run_cli(_sweep(tmp_path), client, capsys)
    assert rc == plans.EXIT_INCOMPLETE
    assert "INCOMPLETE" in out and "**NOT reviewed**" in out and "not a passed review" in err


def test_a_sweep_that_could_not_read_one_file_says_which(home, capsys, tmp_path):
    args = _sweep(tmp_path)
    (tmp_path / "code" / "b.py").write_text("SECOND\n")

    def on_exec(call):
        if "SECOND" in call.input:
            return SimpleNamespace(returncode=1, stdout=codex_stream(failed="tool exploded"), stderr="")
        return chair_or_seat(call)
    client, _ = make_run(home, run=FakeRun(on_exec=on_exec), command="sweep")
    rc, out, err = run_cli(args, client, capsys)
    assert rc == plans.EXIT_INCOMPLETE
    assert "1 of 2 files were not reviewed" in err and "scanned 1 file(s)" in out
    assert "b.py" in out.split("**NOT reviewed**")[1] and "a.py" not in out.split("**NOT reviewed**")[1]


def test_a_sweep_with_one_plan_out_is_marked_reduced(home, capsys, tmp_path):
    client, _ = make_run(home, run=with_limit("codex"), command="sweep")
    rc, out, _ = run_cli(_sweep(tmp_path), client, capsys)
    assert rc == 0 and "REDUCED PANEL" in out.splitlines()[0]


def test_a_sweep_names_both_models_when_a_plan_runs_out_half_way(home, capsys, tmp_path, monkeypatch):
    args = _sweep(tmp_path)
    (tmp_path / "code" / "b.py").write_text("SECOND\n")

    def on_exec(call):
        if _tool(call) == "codex" and "SECOND" in call.input:
            return SimpleNamespace(returncode=1, stdout=codex_stream(failed="You've hit your usage limit."), stderr="")
        return chair_or_seat(call)
    client, _ = make_run(home, run=FakeRun(on_exec=on_exec), command="sweep")
    monkeypatch.setattr("council.sweep.run_sweep", functools.partial(sweep.run_sweep, max_workers=1))   # one file at a time
    rc, out, _ = run_cli(args, client, capsys)
    assert rc == 0 and "Eng Manager: codex/gpt-seat + claude/claude-seat" in out
    assert "Model families that answered: 2" in out


def test_council_refuses_inside_a_backlog_run_worker_session(monkeypatch, capsys):
    monkeypatch.setenv("BACKLOG_RUN", "1")
    assert cli.main(["ask", "x", "--panel", "decision"]) == 2
    assert "BACKLOG_RUN" in capsys.readouterr().err


# --- the real packaged seat map ---------------------------------------------------------------

def _packaged():
    settings, panels = load_panels(REPO / "council" / "panels.toml")
    return settings, panels, PlanConfig.from_settings(settings)


def test_every_panel_seat_chair_and_router_has_a_route_and_the_rules_hold():
    settings, panels, config = _packaged()
    assert panels
    for name, panel in panels.items():
        assert panel.members, name
        for member in panel.members:
            route = config.route(member.model)
            kind = member.model.partition("-")[0]
            assert route.tool == {"neon": "agy"}.get(kind, kind), f"{name}/{member.name}"
            if "adversary" in member.name.lower():
                assert route.tool == "codex", f"{name}/{member.name} must stay non-Claude"
        assert sum(config.route(m.model).tool == "agy" for m in panel.members) == 1, f"{name}: one Google seat"
        chair = config.route(panel.chair_model or settings.chair_model)
        assert chair.tool == ("codex" if name == "code-review" else "claude"), name
    assert config.route(settings.router_model).effort == "low"


def test_every_packaged_route_can_reach_both_claude_and_codex():
    """Whichever one is out, or where Google may not be used, somebody is left to answer."""
    _settings, _panels, config = _packaged()
    held, free = PlanClient(config, environ={}), PlanClient(config, environ={}, google_ok=True)
    for raw in config.routes:
        tools = [route.tool for route in held.chain(raw["match"])]
        assert sorted(tools) == ["claude", "codex"], raw["match"]
        assert [route.tool for route in free.chain(raw["match"])][-2:] == tools, raw["match"]


def test_chairs_are_a_stronger_model_than_the_seats_and_the_router_is_the_cheapest():
    settings, _panels, config = _packaged()
    codex_seat, codex_chair = config.route("codex-seat"), config.route("codex-chair")
    assert codex_chair.model != codex_seat.model
    assert codex_chair.fallback.model != codex_seat.fallback.model
    assert config.route("claude-chair").model != config.route("claude-seat").model
    assert config.route(settings.router_model).model not in (codex_seat.model, codex_chair.model)


def test_a_personal_panels_file_with_older_model_names_still_works(tmp_path):
    custom = tmp_path / "panels.toml"
    custom.write_text('[settings]\nchair_model = "c"\n\n[settings.backup]\ndiem_floor = 3\n\n[panels.x]\n'
                      'description = "d"\n[[panels.x.members]]\nname = "A"\nmodel = "m"\nsystem = "s"\n')
    config = PlanConfig.from_settings(load_panels(custom)[0])
    assert config.route("grok-4-3").tool == "codex"
    assert config.route("claude-opus-4-7").tool == "claude"


# --- children do not outlive a killed council -------------------------------------------------

@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_to_council_takes_its_children_with_it(tmp_path, sig):
    marker = tmp_path / "child.pid"
    script = tmp_path / "parent.py"
    script.write_text(f"""
import sys, threading, time
sys.path.insert(0, {str(REPO)!r})
from council import plans
tool = {str(tmp_path / 'tool.py')!r}
with plans.child_cleanup():
    thread = threading.Thread(target=lambda: plans.run_child([sys.executable, tool], input="", env={{"PATH": "/usr/bin:/bin"}}, cwd="/", timeout=120), daemon=False)
    thread.start()
    while thread.is_alive():
        time.sleep(0.05)
""")
    (tmp_path / "tool.py").write_text(f"import os, time\nopen({str(marker)!r}, 'w').write(str(os.getpid()))\ntime.sleep(120)\n")
    parent = subprocess.Popen([sys.executable, str(script)], stderr=subprocess.DEVNULL)
    deadline = time.time() + 15
    while not marker.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert marker.exists()
    time.sleep(0.2)
    parent.send_signal(sig)
    parent.wait(timeout=15)
    pid = int(marker.read_text())
    deadline = time.time() + 5
    while time.time() < deadline and _alive(pid):
        time.sleep(0.05)
    assert not _alive(pid)
