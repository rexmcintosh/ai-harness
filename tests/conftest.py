import json
import pytest


@pytest.fixture(autouse=True)
def _isolate_venice_usage_ledger(tmp_path, monkeypatch):
    """Belt-and-braces: no test may ever write to the real usage ledger at
    ~/.local/state/venice-usage/. Any test that needs its own ledger path can
    still monkeypatch VENICE_USAGE_DB itself — that simply overrides this."""
    monkeypatch.setenv("VENICE_USAGE_DB", str(tmp_path / "venice-usage-test.db"))


@pytest.fixture(autouse=True)
def _isolate_alert_watch(tmp_path, monkeypatch):
    """No test may write to the live alert-watch inbox or state. bin/tg-send copies
    every message into the inbox, and the dispatcher and the watchdog check read the
    state dir, so both point at temp paths for every test."""
    monkeypatch.setenv("ALERT_INBOX_DIR", str(tmp_path / "alert-watch-inbox"))
    monkeypatch.setenv("ALERT_WATCH_STATE", str(tmp_path / "alert-watch-state"))
    # alert-watch files issues for the Chief of Staff; never in the real folder.
    # load_config reads this from the process environment even when a test passes
    # its own env, so every test is covered.
    (tmp_path / "cos-issues").mkdir()  # WorkOS owns the inbox. The dispatcher only files issues.
    monkeypatch.setenv("ALERT_WATCH_ISSUES_DIR", str(tmp_path / "cos-issues"))
    # Never the real Claude token: runs read it from these files, which tests fill themselves.
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("ALERT_WATCH_ENV_FILE", str(tmp_path / "alert-watch-dot-env"))
    monkeypatch.setenv("WATCHDOG_CLAUDE_ENV_FILE", str(tmp_path / "watchdog-dot-env"))
    monkeypatch.delenv("ALERT_SOURCE", raising=False)


@pytest.fixture(autouse=True)
def _no_live_jev_shadow(tmp_path, monkeypatch):
    """No test may reach the real TypeSafe API or write the live watchdog shadow log.
    watchdog.run.main() runs the Jev shadow pass whenever monitors.toml enables it and
    ~/.env holds a key, so the kill switch is on for every test and the log dir is a
    temp dir. A test of the wiring itself deletes WATCHDOG_JEV_SHADOW and patches
    jev_shadow.shadow_pass / load_key."""
    monkeypatch.setenv("WATCHDOG_JEV_SHADOW", "0")
    monkeypatch.setenv("WATCHDOG_LOG_DIR", str(tmp_path / "watchdog-logs"))
    # The live expect monitor's state file would make the watchdog's meet rules
    # stand down (defer_to_expect) on a host where it runs: never read it here.
    monkeypatch.setenv("WATCHDOG_EXPECT_STATE", str(tmp_path / "expect-state.json"))
    # The same rule for every caller of the shared client: JEV_DISABLED makes jev.ask refuse
    # before any transport, and the usage ledger goes to a temp file. A test of the enabled
    # path deletes JEV_DISABLED itself and passes a fake `transport=`.
    monkeypatch.setenv("JEV_DISABLED", "1")
    monkeypatch.setenv("JEV_USAGE_LOG", str(tmp_path / "jev-usage.jsonl"))


@pytest.fixture(autouse=True)
def _no_live_council_jev(tmp_path, monkeypatch):
    """The council's Jev shadow signals run in `council review`, `council sweep` and
    backlog-run's council step whenever a key exists, and this machine has one. They go
    through the shared client, so JEV_DISABLED above already stops every call. On top of
    that the council's own switch is off and its shadow log is a temp file, so no test writes
    ~/.local/state/council/. A test of the wiring deletes JEV_DISABLED, sets COUNCIL_JEV=1
    and replaces jev.client.http_post with a fake (tests/test_council_jev_shadow.py)."""
    monkeypatch.setenv("COUNCIL_JEV", "0")
    monkeypatch.setenv("COUNCIL_JEV_LOG", str(tmp_path / "council-jev-shadow.jsonl"))


@pytest.fixture(autouse=True)
def _no_live_council_tools(tmp_path, monkeypatch):
    """No test may start the real claude or codex tools, which use the owner's plans, or write the
    live run log. A test that needs a tool passes its own `find` and `run`, or patches both here
    (tests/test_council_plans_run.py)."""
    from council import plans
    monkeypatch.setattr(plans, "find_tool", lambda name, environ: None)
    monkeypatch.setenv("COUNCIL_LOG", str(tmp_path / "council-runs.jsonl"))


class FakeClient:
    """Stand-in for the council client. Scripted responses keyed by model name,
    or a single default. Records calls for assertions."""

    def __init__(self, by_model=None, default=None, raises_for=None):
        self.by_model = by_model or {}
        self.default = default
        self.raises_for = raises_for or set()
        self.calls = []

    def complete(self, model, system, user, *, json_mode=True, task_type="chat",
                 max_completion_tokens=None):
        self.calls.append({"model": model, "system": system, "user": user,
                           "task_type": task_type, "json_mode": json_mode,
                           "max_completion_tokens": max_completion_tokens})
        if model in self.raises_for:
            raise RuntimeError(f"boom:{model}")
        payload = self.by_model.get(model, self.default)
        if payload is None:
            raise AssertionError(f"FakeClient has no scripted reply for {model}")
        return payload if isinstance(payload, str) else json.dumps(payload)


def fake_council_client(monkeypatch, fake):
    """Make `backlogrun` review through `fake` (a FakeClient): a real RunClient, no tool behind it."""
    from types import SimpleNamespace
    from council import plans
    client = plans.RunClient(SimpleNamespace(
        available_tools=lambda: ["codex"], out={}, config=plans.PlanConfig(),
        answer=lambda model, system, user, **kw: (fake.complete(model, system, user, **kw), plans.Route("codex", model))))
    monkeypatch.setattr(plans, "RunClient", lambda *args, **kw: client)
    return fake


@pytest.fixture
def member_json():
    def make(stance="concerns", headline="ok", findings=(), suggestions=()):
        return {
            "stance": stance,
            "headline": headline,
            "findings": [
                {"point": p, "severity": s, "confidence": c} for (p, s, c) in findings
            ],
            "suggestions": list(suggestions),
        }
    return make


@pytest.fixture(autouse=True)
def _no_live_backlog_store(tmp_path, monkeypatch):
    """No test may reach the live Notion backlog. Tests that need the Notion store build
    one with a fake client; everything else uses YAML files."""
    monkeypatch.setenv("BACKLOG_STORE", "yaml")
    monkeypatch.delenv("BACKLOG_NOTION_DB", raising=False)
    monkeypatch.setenv("BACKLOG_STORE_LOCK", str(tmp_path / "backlog-store.lock"))
