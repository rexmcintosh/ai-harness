"""Tests for setup/alerts-worker/pull.py (pure logic only, no network)."""
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "bebop_pull", Path(__file__).resolve().parents[1] / "pull.py")
pull = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pull)

T0 = 1_800_000_000


def poster(statuses):
    calls = []

    def post(a):
        calls.append(a["id"])
        return statuses.get(a["id"], 202)
    return post, calls


def test_acks_only_2xx_and_stops_when_t3_is_down():
    post, calls = poster({"b": None})
    ids, bad, lines, done = pull.deliver([{"id": "a"}, {"id": "b"}, {"id": "c"}], post, {}, T0)
    assert ids == ["a"] and bad == [] and calls == ["a", "b"]   # c waits for next minute
    assert set(done) == {"a"}
    assert any("retry next minute" in x for x in lines)
    post, calls = poster({"b": 503})
    ids, *_ = pull.deliver([{"id": "a"}, {"id": "b"}], post, {}, T0)
    assert ids == ["a"]


def test_rejected_alert_is_dropped_and_the_rest_go_on():
    post, calls = poster({"a": 400})
    ids, bad, _, done = pull.deliver([{"id": "a"}, {"id": "b"}], post, {}, T0)
    assert bad == ["a"] and ids == ["b"] and calls == ["a", "b"] and "a" not in done
    for s in (401, 403, 404, 408, 429, 500):
        post, _ = poster({"a": s})
        ids, bad, *_ = pull.deliver([{"id": "a"}], post, {}, T0)
        assert ids == [] and bad == []                        # retried, not dropped


def test_lost_ack_never_posts_twice():
    post, calls = poster({})
    ids, _, _, done = pull.deliver([{"id": "a"}], post, {}, T0)
    ids2, _, _, done2 = pull.deliver([{"id": "a"}], post, done, T0 + 60)
    assert ids2 == ["a"] and calls == ["a"]                   # acked again, not re-posted
    _, _, _, done3 = pull.deliver([], post, done2, T0 + pull.KEEP_S + 1)
    assert done3 == {}                                        # forgotten after an hour
    assert pull.KEEP_S < 6 * 3600                             # under the Worker dedupe window


def test_bad_entries_are_skipped():
    post, calls = poster({})
    ids, bad, _, _ = pull.deliver([None, {"x": 1}, {"id": ""}, {"id": "ok"}], post, {}, T0)
    assert ids == ["ok"] and calls == ["ok"]


def test_each_delivery_is_saved_at_once():
    saved = []
    post, _ = poster({"c": None})
    pull.deliver([{"id": "a"}, {"id": "b"}, {"id": "c"}], post, {}, T0, save=lambda d: saved.append(set(d)))
    assert saved == [{"a"}, {"a", "b"}]
