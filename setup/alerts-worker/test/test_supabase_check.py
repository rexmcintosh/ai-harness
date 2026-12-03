"""Tests for setup/alerts-worker/supabase_check.py (pure logic only, no network)."""
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "supabase_check", Path(__file__).resolve().parents[1] / "supabase_check.py")
sc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sc)

KEYS = ["source", "kind", "target", "severity", "title", "detail", "url", "id"]
T0 = 1_800_000_000
HEALTHY = [{"name": n, "healthy": True} for n in sc.SERVICES]


def test_health_problem():
    ok = {"status": "ACTIVE_HEALTHY"}
    assert sc.health_problem(ok, HEALTHY) is None
    assert sc.health_problem(None, None) == "Management API did not answer for the project"
    assert sc.health_problem({"status": "PAUSED"}, None) == "project status is PAUSED"
    assert sc.health_problem(ok, None) == "Management API did not answer the health check"
    bad = [dict(s, healthy=s["name"] != "rest") for s in HEALTHY]
    assert sc.health_problem(ok, bad) == "unhealthy: rest"
    assert "auth (no answer)" in sc.health_problem(ok, [s for s in HEALTHY if s["name"] != "auth"])


def test_health_two_failures_then_recovery():
    s, a, _ = sc.health_step({}, None, T0)
    assert a is None
    s, a, _ = sc.health_step(s, "project status is PAUSED", T0 + 300)
    assert a is None                                   # one failure: quiet
    s, a, to = sc.health_step(s, "project status is PAUSED", T0 + 600)
    assert list(a) == KEYS and all(isinstance(v, str) for v in a.values())
    assert (a["source"], a["severity"], a["kind"], to) == ("supabase", "broken", "project_unhealthy", "down")
    assert a["id"] == f"supabase:{sc.PROJECT_REF}:down:{T0 + 300}"
    s["announced"] = to
    s, a, _ = sc.health_step(s, "project status is PAUSED", T0 + 900)
    assert a is None                                   # no repeat
    s, a, to = sc.health_step(s, None, T0 + 1200)
    assert (a["severity"], a["kind"], to) == ("info", "project_recovered", "up")


def test_health_unsent_alert_retries_same_id():
    s, _, _ = sc.health_step({}, "x", T0)
    s, a1, _ = sc.health_step(s, "x", T0 + 300)
    s, a2, _ = sc.health_step(s, "x", T0 + 600)        # announced never set: retry
    assert a1["id"] == a2["id"]


def test_health_blip_is_quiet():
    s, _, _ = sc.health_step({}, "x", T0)
    s, a, _ = sc.health_step(s, None, T0 + 300)
    assert a is None and s["since"] == 0


def _m(v, ts):
    return {"sb:results": {"value": v, "ts": ts}}


def test_growth_over_budget_fires_and_retries_until_taken():
    s, _ = sc.growth_step({}, _m(1000, T0), 100_000, ["results"])
    s, out = sc.growth_step(s, _m(61_000, T0 + 1800), 100_000, ["results"])
    assert len(out) == 1
    table, a = out[0]
    assert table == "results" and list(a) == KEYS
    assert (a["source"], a["severity"], a["kind"]) == ("supabase", "cost", "row_growth")
    assert "+120000 rows/hour" in a["detail"]
    s, out2 = sc.growth_step(s, _m(61_000, T0 + 1800), 100_000, ["results"])
    assert len(out2) == 1 and out2[0][1]["id"] == a["id"]   # not taken: retried
    s["results"]["announced"] = True
    s, out3 = sc.growth_step(s, _m(121_000, T0 + 3600), 100_000, ["results"])
    assert out3 == []                                  # announced: quiet while still high
    s, out4 = sc.growth_step(s, _m(121_100, T0 + 5400), 100_000, ["results"])
    assert out4 == [] and s["results"]["announced"] is False   # back under: rearmed


def test_growth_reset_and_missing_are_quiet():
    s, _ = sc.growth_step({}, _m(5000, T0), 100, ["results"])
    s, out = sc.growth_step(s, _m(10, T0 + 1800), 100, ["results"])
    assert out == []
    s, out = sc.growth_step(s, {}, 100, ["results"])
    assert out == []


def test_read_env_key(tmp_path):
    f = tmp_path / "env"
    f.write_text("# c\nOTHER=1\nexport SUPABASE_ACCESS_TOKEN='abc'\nSUPABASE_ACCESS_TOKEN_ARIS=no\n")
    assert sc.read_env_key(f, "SUPABASE_ACCESS_TOKEN") == "abc"
    assert sc.read_env_key(f, "MISSING") == ""
    assert sc.read_env_key(tmp_path / "nope", "X") == ""


def test_blind_reason():
    cfg = {"crit_per_hour": 100, "tables": ["results"]}
    assert sc.blind_reason("tok", cfg, _m(1, T0), T0 + 600) is None
    assert "SUPABASE_ACCESS_TOKEN" in sc.blind_reason("", cfg, _m(1, T0), T0)
    assert "no [supabase] budget" in sc.blind_reason("tok", {}, _m(1, T0), T0)
    assert "no count for results" in sc.blind_reason("tok", cfg, {}, T0)
    assert "min old" in sc.blind_reason("tok", cfg, _m(1, T0), T0 + sc.STALE_S + 60)
    two = {"crit_per_hour": 100, "tables": ["results", "splits"]}
    fresh_and_stale = {"sb:results": {"value": 1, "ts": T0 + 9000}, "sb:splits": {"value": 1, "ts": T0}}
    r = sc.blind_reason("tok", two, fresh_and_stale, T0 + 9000)
    assert "splits" in r and "results" not in r        # one fresh table cannot hide a stale one


def test_blind_step_once_per_spell():
    s, a = sc.blind_step({}, "x", T0)
    assert a["severity"] == "info" and a["kind"] == "check_blind" and list(a) == KEYS
    s2, a2 = sc.blind_step(s, "x", T0 + 300)           # not sent yet: retried, same id
    assert a2["id"] == a["id"]
    s2["announced"] = True
    s3, a3 = sc.blind_step(s2, "x", T0 + 600)
    assert a3 is None
    s4, a4 = sc.blind_step(s3, None, T0 + 900)
    assert s4 == {} and a4 is None                     # cleared: the next spell alerts again


def test_no_answer_is_blind_not_broken():
    ok = {"status": "ACTIVE_HEALTHY"}
    assert sc.api_answered(ok, HEALTHY) is True
    assert sc.api_answered(None, None) is False              # 401, outage, no network
    assert sc.api_answered(ok, None) is False                # health call failed
    assert sc.api_answered({"status": "PAUSED"}, None) is True   # a real answer: unhealthy
    cfg = {"crit_per_hour": 100, "tables": ["results"]}
    r = sc.blind_reason("tok", cfg, _m(1, T0), T0, api_blind=True)
    assert "Management API did not answer" in r


def test_growth_stale_count_never_alerts():
    s, _ = sc.growth_step({}, _m(1000, T0), 100_000, ["results"])
    s, out = sc.growth_step(s, _m(61_000, T0 + 1800), 100_000, ["results"], now=T0 + 1800 + sc.STALE_S + 1)
    assert out == []                                   # over budget, but the count is stale
    s, out = sc.growth_step(s, _m(61_000, T0 + 1800), 100_000, ["results"], now=T0 + 1900)
    assert len(out) == 1                               # fresh: alerts
