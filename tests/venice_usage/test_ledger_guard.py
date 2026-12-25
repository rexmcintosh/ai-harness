"""A fake transport must not be able to reach the production ledger.

`tests/conftest.py` redirects VENICE_USAGE_DB, but only under pytest. On
2026-09-11 a hand-run demo script built a real `council.venice.VeniceClient`
with a fake `post`, and its thirteen synthetic rows went into
`~/.local/state/venice-usage/ledger.db` and had to be deleted by hand.

The guard is not "remember to set VENICE_USAGE_DB". It is: an injected
transport means the call was not real, so its usage may not be written to the
production ledger at all. A caller that genuinely wraps a live transport says
so, once, in the constructor.

These tests never touch the real path: `production_db` is monkeypatched to a
tmp_path file, so "production" is simulated somewhere harmless even while the
guard is still missing.
"""
import sqlite3

import pytest

from venice_usage import ledger


@pytest.fixture
def fake_production(tmp_path, monkeypatch):
    """Make tmp_path/prod.db *be* the production ledger, and select it."""
    prod = tmp_path / "prod.db"
    monkeypatch.setattr(ledger, "production_db", lambda: prod)
    monkeypatch.setenv("VENICE_USAGE_DB", str(prod))
    return prod


def _count(db):
    if not db.exists():
        return 0
    with sqlite3.connect(str(db)) as conn:
        try:
            return conn.execute("SELECT COUNT(*) FROM usage").fetchone()[0]
        except sqlite3.Error:
            return 0


def _reply(payload):
    class R:
        status_code = 200

        @staticmethod
        def raise_for_status():
            return None

        @staticmethod
        def json():
            return payload
    return R


BODY = {"choices": [{"message": {"content": "hi"}}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 22}}


def test_the_shared_door_will_not_let_a_caller_dodge_the_question():
    """`transport_is_real` has no default: a new client cannot forget it,
    because the call does not compile without an answer."""
    from venice_usage.guard import log_client_call
    with pytest.raises(TypeError):
        log_client_call(data=BODY, model="m", project="p", task_type="t",
                        source="s")


def test_is_production_db_follows_the_env_var(tmp_path, monkeypatch):
    prod = tmp_path / "prod.db"
    monkeypatch.setattr(ledger, "production_db", lambda: prod)
    monkeypatch.setenv("VENICE_USAGE_DB", str(prod))
    assert ledger.is_production_db()
    monkeypatch.setenv("VENICE_USAGE_DB", str(tmp_path / "other.db"))
    assert not ledger.is_production_db()
    assert ledger.is_production_db(prod)
