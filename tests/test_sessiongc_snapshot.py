"""Tests for session-gc snapshot: unchanged content must not pile up WIP refs."""
import itertools
import os
import subprocess
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
}


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True,
                          capture_output=True, text=True).stdout


@pytest.fixture
def session(monkeypatch, tmp_path):
    """A repo whose checkout sits on a dirty claude/* branch, wired into cmd_snapshot."""
    from sessiongc import cli

    for k, v in GIT_ENV.items():
        monkeypatch.setenv(k, v)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "claude/test")
    (repo / "a.txt").write_text("one\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "init")
    (repo / "a.txt").write_text("dirty\n")

    monkeypatch.setattr(cli, "RunLock", lambda: nullcontext())
    monkeypatch.setattr(cli, "ensure_state", lambda: None)
    monkeypatch.setattr(cli, "discover_repos", lambda: [str(repo)])
    # Distinct stamps: the real one has one-second resolution, so fast runs would
    # reuse one ref name and hide whether a second ref was written.
    counter = itertools.count()
    monkeypatch.setattr(cli, "now_utc_stamp",
                        lambda: f"2026-12-05T00:00:{next(counter):02d}Z")
    return cli, repo


def _wip_refs(repo):
    return _git(repo, "for-each-ref", "--format=%(refname)", "refs/wip/").split()


def _run(cli):
    assert cli.cmd_snapshot(SimpleNamespace(quiet=True)) == 0


def test_identical_tree_writes_no_new_ref(session):
    cli, repo = session
    _run(cli)
    _run(cli)
    _run(cli)
    assert len(_wip_refs(repo)) == 1


def test_changed_tree_writes_new_ref(session):
    cli, repo = session
    _run(cli)
    (repo / "a.txt").write_text("dirtier\n")
    _run(cli)
    assert len(_wip_refs(repo)) == 2


def test_content_back_to_earlier_state_writes_new_ref(session):
    cli, repo = session
    _run(cli)
    (repo / "a.txt").write_text("dirtier\n")
    _run(cli)
    (repo / "a.txt").write_text("dirty\n")
    _run(cli)
    assert len(_wip_refs(repo)) == 3


def test_unchanged_tree_refreshed_before_expiry(session, monkeypatch):
    cli, repo = session
    _run(cli)
    real_time = cli.time.time
    # Move the clock to just inside the refresh margin: the only ref is about to expire.
    shift = cli.WIP_EXPIRE_SECONDS - cli.WIP_REFRESH_MARGIN + 60
    monkeypatch.setattr(cli.time, "time", lambda: real_time() + shift)
    _run(cli)
    assert len(_wip_refs(repo)) == 2


def test_lookup_failure_still_snapshots(session, monkeypatch):
    cli, repo = session
    _run(cli)
    real_git = cli.git

    def flaky_git(r, *args, **kwargs):
        if args[:1] == ("for-each-ref",) and "--sort=-refname" in args:
            raise cli.GitError("boom")
        return real_git(r, *args, **kwargs)

    monkeypatch.setattr(cli, "git", flaky_git)
    _run(cli)
    assert len(_wip_refs(repo)) == 2


def test_snapshot_leaves_worktree_untouched(session):
    cli, repo = session
    before = _git(repo, "status", "--porcelain")
    _run(cli)
    _run(cli)
    assert _git(repo, "status", "--porcelain") == before
    assert (repo / "a.txt").read_text() == "dirty\n"


def test_detached_session_worktree_dedupes_under_its_label(session):
    cli, repo = session
    wt = repo / ".claude" / "worktrees" / "s1"
    _git(repo, "worktree", "add", "-q", "--detach", str(wt))
    (wt / "a.txt").write_text("detached work\n")
    _run(cli)
    _run(cli)
    refs = _wip_refs(repo)
    detached = [r for r in refs if r.startswith("refs/wip/detached/")]
    assert len(detached) == 1 and len(refs) == 2      # one per label, no duplicates
    (wt / "a.txt").write_text("more detached work\n")
    _run(cli)
    assert len([r for r in _wip_refs(repo) if r.startswith("refs/wip/detached/")]) == 2
