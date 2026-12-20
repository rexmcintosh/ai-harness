"""Black-box checks with real Git worktrees and a small T3 state database."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from types import SimpleNamespace

import pytest

from sessiongc import cli


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True,
                                   stderr=subprocess.DEVNULL).strip()


PREFIX = "orchestration_v2_projection_"


def test_finished_command_cannot_apply_or_notify():
    for flag in ("--apply", "--notify", "--delete-tier-b"):
        with pytest.raises(SystemExit) as exc:
            cli.main(["finished-copies", flag])
        assert exc.value.code == 2


@pytest.fixture
def copy(tmp_path, monkeypatch):
    from sessiongc import finished

    for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(k, "fixture@example.invalid")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    projects = tmp_path / "projects"
    repo = projects / "demo"
    repo.mkdir(parents=True)
    t3 = tmp_path / ".t3"
    tree = t3 / "worktrees/demo/test-copy"
    tree.parent.mkdir(parents=True)
    state = t3 / "userdata/statev2.sqlite"
    state.parent.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "a").write_text("one")
    (repo / ".gitignore").write_text("generated/\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "root")
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", "refs/remotes/origin/main", sha)
    git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    git(repo, "worktree", "add", "-qb", "claude/done", str(tree))
    moment = datetime.now(timezone.utc) + timedelta(days=3)
    old = (moment - timedelta(days=4)).isoformat()
    data = {"worktreePath": str(tree), "branch": "claude/done", "settledAt": old,
            "pullRequests": []}
    db = sqlite3.connect(state)
    db.executescript(f"""
        CREATE TABLE {PREFIX}metadata(projection_name, schema_version, updated_at);
        CREATE TABLE {PREFIX}threads(thread_id, updated_at, archived_at, deleted_at, payload_json);
        CREATE TABLE {PREFIX}runs(thread_id, status, requested_at, completed_at);
        CREATE TABLE {PREFIX}provider_sessions(thread_id, status, updated_at);
        CREATE TABLE {PREFIX}runtime_requests(thread_id, status);
        CREATE TABLE {PREFIX}nodes(thread_id, status);
        CREATE TABLE {PREFIX}messages(thread_id, streaming);
        CREATE TABLE {PREFIX}subagents(thread_id, child_thread_id, status, completion_delivery_state);
        CREATE TABLE orchestration_v2_effect_outbox(thread_id,status);
        CREATE TABLE pending_settle_scripts(thread_id);
        CREATE TABLE scheduled_tasks(thread_id, pending_outcome_thread_id, prompt, enabled,
                                     workspace_strategy_json);
    """)
    db.execute(f"INSERT INTO {PREFIX}metadata VALUES ('thread-projections',2,?)",
               (moment.isoformat(),))
    db.execute(f"INSERT INTO {PREFIX}threads VALUES ('owner',?,null,null,?)",
               (old, json.dumps(data)))
    db.execute(f"INSERT INTO {PREFIX}runs VALUES ('owner','completed',?,?)", (old, old))
    db.execute(f"INSERT INTO {PREFIX}provider_sessions VALUES ('owner','stopped',?)", (old,))
    db.commit()
    monkeypatch.setattr(cli, "HOME", str(tmp_path))
    monkeypatch.setattr(cli, "PROJECTS", str(projects))
    monkeypatch.setattr(cli, "EXCLUDE_PATH", str(projects / ".session-gc/exclude"))
    monkeypatch.setattr(finished, "now", lambda: moment)
    discovery = finished.scheduled_files
    monkeypatch.setattr(finished, "scheduled_files", lambda: [])
    monkeypatch.setattr(finished, "user_processes", lambda: [Path("/proc/self")])
    yield SimpleNamespace(tree=tree, repo=repo, home=tmp_path, db=db, state=state, discovery=discovery,
                          sha=sha, old=old, now=moment.isoformat(), data=data)
    db.close()


def report(copy, capsys, status=0):
    copy.db.commit()
    assert cli.main(["finished-copies"]) == status
    return capsys.readouterr().out


def test_lists_evidence_and_leaves_everything_unchanged(copy, capsys):
    index = Path(git(copy.tree, "rev-parse", "--absolute-git-dir")) / "index"
    paths = [copy.state, index, copy.tree, copy.tree / "a"]
    before = [p.stat().st_ctime_ns for p in paths]
    refs = git(copy.repo, "show-ref")
    result = report(copy, capsys)
    assert "REVIEW" in result and "1 for review" in result
    for value in (str(copy.tree), "owner", copy.sha, "claude/done", "origin/main",
                  "private bytes", "settled", "48h", "clean"):
        assert value in result
    assert [p.stat().st_ctime_ns for p in paths] == before
    assert refs == git(copy.repo, "show-ref")
    assert not (copy.repo.parent / ".session-gc").exists()
    assert not Path(str(copy.state) + "-wal").exists()


@pytest.mark.parametrize("case", [
    "dirty", "staged", "ignored", "untracked", "skip-index", "assume-unchanged",
    "locked", "rebase", "unmerged", "remote-diverged", "no-default", "detached",
    "branch-mismatch", "symlink", "filter", "cwd", "scheduled", "excluded",
])
def test_doubtful_copy_is_skipped(copy, capsys, monkeypatch, case):
    from sessiongc import finished

    tree, repo = copy.tree, copy.repo
    if case in ("dirty", "staged", "unmerged"):
        (tree / "a").write_text("changed")
        if case != "dirty":
            git(tree, "add", "a")
        if case == "unmerged":
            git(tree, "commit", "-qm", "keep this")
    elif case == "untracked":
        (tree / "new").write_text("private detail")
    elif case == "ignored":
        (tree / "generated").mkdir()
        (tree / "generated/keep").touch()
    elif case in ("skip-index", "assume-unchanged"):
        git(tree, "update-index", "--skip-worktree" if case == "skip-index"
            else "--assume-unchanged", "a")
    elif case == "locked":
        git(repo, "worktree", "lock", "--reason", "private detail", str(tree))
    elif case == "rebase":
        (Path(git(tree, "rev-parse", "--absolute-git-dir")) / "rebase-merge").mkdir()
    elif case == "remote-diverged":
        (repo / "new").touch()
        git(repo, "add", "new")
        git(repo, "commit", "-qm", "remote is behind")
    elif case == "no-default":
        git(repo, "symbolic-ref", "-d", "refs/remotes/origin/HEAD")
    elif case == "detached":
        git(tree, "checkout", "--detach", "-q")
    elif case == "branch-mismatch":
        git(tree, "branch", "-m", "other")
    elif case == "symlink":
        (tree / "elsewhere").symlink_to(repo / "a")
    elif case == "filter":
        git(repo, "config", "filter.tool.clean", "touch unwanted")
    elif case == "cwd":
        monkeypatch.chdir(tree)
    elif case == "scheduled":
        monkeypatch.setattr(finished, "scheduled_files", lambda: [str(tree).encode()])
    elif case == "excluded":
        folder = repo.parent / ".session-gc"
        folder.mkdir()
        (folder / "exclude").write_text("demo\n")
    result = report(copy, capsys)
    assert "SKIP" in result and "0 for review" in result
    assert "private detail" not in result and not (tree / "unwanted").exists()
    assert tree.is_dir()


@pytest.mark.parametrize("fault", [
    "no-owner", "recent", "unsettled", "pinned", "open-pr", "active", "session",
    "runtime", "outbox", "streaming", "other-owner", "pending-task", "schedule-path",
    "pending-script", "node", "subagent", "deleted",
])
def test_all_owners_must_be_finished(copy, capsys, fault):
    db, p = copy.db, PREFIX
    statements = {
        "no-owner": f"DELETE FROM {p}threads",
        "recent": f"UPDATE {p}threads SET updated_at='{copy.now}'",
        "deleted": f"UPDATE {p}threads SET deleted_at='{copy.old}'",
        "active": f"UPDATE {p}runs SET status='running',completed_at=null",
        "session": f"UPDATE {p}provider_sessions SET status='busy'",
        "runtime": f"INSERT INTO {p}runtime_requests VALUES ('owner','pending')",
        "outbox": "INSERT INTO orchestration_v2_effect_outbox VALUES ('owner','pending')",
        "streaming": f"INSERT INTO {p}messages VALUES ('owner',1)",
        "node": f"INSERT INTO {p}nodes VALUES ('owner','waiting')",
        "subagent": f"INSERT INTO {p}subagents VALUES ('x','owner','running',null)",
        "pending-task": "INSERT INTO scheduled_tasks VALUES (null,'owner','private detail',1,null)",
        "pending-script": "INSERT INTO pending_settle_scripts VALUES ('owner')",
    }
    if fault in statements:
        db.execute(statements[fault])
    elif fault == "schedule-path":
        db.execute("INSERT INTO scheduled_tasks VALUES (null,null,?,1,null)", (str(copy.tree),))
    else:
        copy.data.update({"unsettled": {"settledAt": None}, "pinned": {"pinnedAt": copy.old},
                          "other-owner": {"settledAt": None},
                          "open-pr": {"pullRequests": [{"snapshot": {"state": "open"}}]}}[fault])
        if fault == "other-owner":
            db.execute(f"INSERT INTO {p}threads VALUES ('two',?,null,null,?)",
                       (copy.old, json.dumps(copy.data)))
        else:
            db.execute(f"UPDATE {p}threads SET payload_json=?", (json.dumps(copy.data),))
    out = report(copy, capsys)
    assert "0 for review" in out and "SKIP" in out
    assert "private detail" not in out


def test_missing_or_stale_state_cannot_give_a_clean_bill(copy, capsys):
    copy.db.execute(f"UPDATE {PREFIX}metadata SET updated_at=?", (copy.old,))
    assert "0 for review" in report(copy, capsys, 1)
    copy.db.close()
    copy.state.rename(copy.state.with_suffix(".missing"))
    assert cli.main(["finished-copies"]) == 1
    assert "SKIP" in capsys.readouterr().out
    assert not copy.state.exists()


def test_mixed_and_linked_copies_are_accounted_for_without_following_them(copy, capsys):
    (copy.tree.parent / "leftovers").mkdir()
    (copy.tree.parent / "link").symlink_to(copy.repo)
    out = report(copy, capsys)
    assert out.count("SKIP ") == 2 and "1 for review" in out
    assert "leftovers" in out and "link" in out


def test_master_merged_review_and_archived_owner(copy, capsys):
    git(copy.repo, "branch", "-m", "master")
    git(copy.repo, "update-ref", "refs/remotes/origin/master", copy.sha)
    git(copy.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/master")
    copy.data.update(settledAt=None, branchPullRequest={"url": "https://example.test/1"},
                     pullRequests=[{"url": "https://example.test/1", "snapshot": {"state": "merged"}}])
    copy.db.execute(f"UPDATE {PREFIX}threads SET archived_at=?,payload_json=?",
                    (copy.old, json.dumps(copy.data)))
    out = report(copy, capsys)
    assert "1 for review" in out and "archived" in out and "origin/master" in out


def test_private_blocks_exclude_other_hard_links(copy, capsys):
    os.link(copy.tree / "a", copy.home / "other")
    expected = sum(p.stat().st_blocks * 512
                   for p in (copy.tree, copy.tree / ".git", copy.tree / ".gitignore"))
    assert f"{expected} private bytes" in report(copy, capsys)


def test_open_file_prevents_review(copy, capsys):
    with (copy.tree / "a").open():
        result = report(copy, capsys)
    assert "open file" in result and "0 for review" in result


def test_recent_or_invalid_state_cannot_hide_work(copy, capsys, monkeypatch):
    from sessiongc import finished

    moment = datetime.now(timezone.utc)
    monkeypatch.setattr(finished, "now", lambda: moment)
    copy.db.execute(f"UPDATE {PREFIX}metadata SET updated_at=?", (moment.isoformat(),))
    copy.db.execute(f"UPDATE {PREFIX}threads SET updated_at=?,payload_json=?",
                    ("2020-01-02T00:00:00Z", json.dumps(dict(copy.data, settledAt="2020-01-01T00:00:00Z"))))
    copy.db.execute(f"UPDATE {PREFIX}runs SET completed_at='2020-01-01T00:00:00Z'")
    copy.db.execute(f"UPDATE {PREFIX}provider_sessions SET updated_at='2020-01-01T00:00:00Z'")
    assert "files changed" in report(copy, capsys)
    copy.db.execute(f"UPDATE {PREFIX}threads SET payload_json='not-json'")
    assert "INCOMPLETE" in report(copy, capsys, 1)


def test_disabled_schedule_does_not_hide_candidate_and_new_wal_work_blocks_it(copy, capsys):
    assert copy.db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    copy.db.execute("INSERT INTO scheduled_tasks VALUES ('owner',null,null,0,null)")
    assert "1 for review" in report(copy, capsys)
    copy.db.execute(f"INSERT INTO {PREFIX}runtime_requests VALUES ('owner','pending')")
    assert "0 for review" in report(copy, capsys)


def test_null_activity_and_missing_status_are_unknown(copy, capsys):
    copy.db.execute(f"UPDATE {PREFIX}provider_sessions SET status=null")
    assert "0 for review" in report(copy, capsys)


def test_worktree_owner_using_an_alias_cannot_be_missed(copy, capsys):
    alias = copy.home / "alias"
    alias.symlink_to(copy.tree)
    data = dict(copy.data, worktreePath=str(alias), settledAt=None)
    copy.db.execute(f"INSERT INTO {PREFIX}threads VALUES ('two',?,null,null,?)",
                    (copy.old, json.dumps(data)))
    assert "0 for review" in report(copy, capsys)


def test_missing_default_is_not_reported_as_unmerged(copy, capsys):
    git(copy.repo, "update-ref", "-d", "refs/remotes/origin/main")
    assert "0 for review" in report(copy, capsys, 1)


def test_unmerged_has_plain_explanation(copy, capsys):
    (copy.tree / "a").write_text("new")
    git(copy.tree, "commit", "-qam", "work")
    assert "not merged" in report(copy, capsys)


def test_outside_owner_and_direct_checkout_are_reported_once(copy, capsys):
    direct = copy.tree.parent.parent / "direct"
    git(copy.repo, "worktree", "add", "-qb", "direct", str(direct))
    outside = copy.home / "other"
    outside.mkdir()
    (outside / "never-list-this").touch()
    copy.data.update(worktreePath=str(outside))
    copy.db.execute(f"INSERT INTO {PREFIX}threads VALUES ('outside',?,null,null,?)",
                    (copy.old, json.dumps(copy.data)))
    out = report(copy, capsys)
    assert out.count("SKIP ") == 2 and str(outside) in out and str(direct) in out
    assert "never-list-this" not in out and str(direct / "a") not in out


def test_partial_process_check_holds_otherwise_eligible_copy(copy, capsys, monkeypatch):
    from sessiongc import finished

    monkeypatch.setattr(finished, "activity", lambda paths: ({}, 1))
    out = report(copy, capsys, 1)
    assert "INCOMPLETE" in out and "0 for review" in out
    assert copy.sha in out and str(copy.tree) in out


def test_absent_crontab_is_distinct_from_failed_access(monkeypatch):
    from sessiongc import finished

    def fake(*args, **kwargs):
        return SimpleNamespace(returncode=1, stderr=b"no crontab for fixture\n", stdout=b"")

    monkeypatch.setattr(finished.subprocess, "run", fake)
    assert finished.user_crontab() == b""
    monkeypatch.setattr(finished.subprocess, "run", lambda *a, **k:
                        SimpleNamespace(returncode=1, stderr=b"private detail", stdout=b""))
    with pytest.raises(finished.Skip):
        finished.user_crontab()


def test_linked_services_are_checked_without_following_arbitrary_links(tmp_path):
    from sessiongc import finished

    unit = tmp_path / "example.service"
    unit.write_bytes(b"job path")
    link = tmp_path / "active.service"
    link.symlink_to(unit)
    assert finished.schedule_data(link) == b"job path"
    link = tmp_path / "outside.service"
    link.symlink_to(tmp_path / "target.env")
    (tmp_path / "target.env").touch()
    with pytest.raises(finished.Skip):
        finished.schedule_data(link)


def test_git_verification_failure_is_incomplete(copy, capsys):
    index = Path(git(copy.tree, "rev-parse", "--absolute-git-dir")) / "index"
    index.write_bytes(b"bad")
    out = report(copy, capsys, 1)
    assert "0 for review" in out and "INCOMPLETE" in out and "SKIP" in out


def test_owner_pointing_at_parent_blocks_its_copies(copy, capsys):
    data = dict(copy.data, worktreePath=str(copy.tree.parent), settledAt=None)
    copy.db.execute(f"INSERT INTO {PREFIX}threads VALUES ('above',?,null,null,?)",
                    (copy.old, json.dumps(data)))
    assert "0 for review" in report(copy, capsys)


def test_closed_wal_is_read_without_creating_sidecars(copy, capsys):
    assert copy.db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    copy.db.close()
    assert not list(copy.state.parent.glob("*sqlite-*"))
    assert cli.main(["finished-copies"]) == 0
    assert "1 for review" in capsys.readouterr().out
    assert not list(copy.state.parent.glob("*sqlite-*"))


def test_incomplete_wal_never_creates_the_missing_file(copy, capsys):
    assert copy.db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    copy.db.close()
    Path(str(copy.state) + "-wal").touch()
    assert cli.main(["finished-copies"]) == 1
    assert "INCOMPLETE" in capsys.readouterr().out
    assert not Path(str(copy.state) + "-shm").exists()


def test_schedule_discovery_with_optional_crontab_and_real_dropin(tmp_path, monkeypatch):
    from sessiongc import finished

    root = tmp_path / "system"
    cron = tmp_path / "etc/cron.d"
    cron.mkdir(parents=True)
    (cron / "job").write_bytes(b"cron entry")
    override = root / "example.service.d/override.conf"
    override.parent.mkdir(parents=True)
    monkeypatch.setattr(finished, "user_crontab", lambda: b"")
    monkeypatch.setattr(finished, "ETC", tmp_path / "etc")
    monkeypatch.setattr(finished, "unit_dirs", lambda: [root])
    monkeypatch.setattr(finished, "user_processes", lambda: [])
    assert list(finished.scheduled_files()) == [b"", b"cron entry"]
    job = tmp_path / "project"
    override.write_text(f"[Service]\nWorkingDirectory={job}\n")
    assert job in finished.activity({job})[0]
    (tmp_path / "etc/crontab").write_text(str(tmp_path / "cron-job"))
    assert tmp_path / "cron-job" in finished.activity({tmp_path / "cron-job"})[0]


def test_executable_bit_is_private_even_when_git_ignores_it(copy, capsys):
    git(copy.repo, "config", "core.filemode", "false")
    (copy.tree / "a").chmod(0o755)
    assert "0 for review" in report(copy, capsys)


def test_late_write_stops_review(copy, capsys, monkeypatch):
    from sessiongc import finished

    size = finished.private_bytes

    def write_after_check(path, cutoff):
        result = size(path, cutoff)
        (path / "late").touch()
        return result

    monkeypatch.setattr(finished, "private_bytes", write_after_check)
    assert "0 for review" in report(copy, capsys)


def test_empty_project_is_a_container_not_a_copy(copy, capsys):
    (copy.tree.parent.parent / "empty").mkdir()
    assert "1 for review, 0 skipped" in report(copy, capsys)


def test_enabled_packaged_service_reference_is_inspected(tmp_path, monkeypatch):
    from sessiongc import finished

    units = tmp_path / "system"
    wants = units / "multi-user.target.wants"
    wants.mkdir(parents=True)
    packaged = tmp_path / "vendor/example.service"
    packaged.parent.mkdir()
    job = tmp_path / "job"
    packaged.write_text(f"[Service]\nWorkingDirectory={job}\n")
    (wants / "enabled.service").symlink_to(packaged)
    monkeypatch.setattr(finished, "user_crontab", lambda: b"")
    monkeypatch.setattr(finished, "ETC", tmp_path / "etc")
    monkeypatch.setattr(finished, "unit_dirs", lambda: [units])
    monkeypatch.setattr(finished, "user_processes", lambda: [])
    monkeypatch.setattr(finished, "VENDOR_DIRS", (packaged.parent,), raising=False)
    assert job in finished.activity({job})[0]


@pytest.mark.parametrize("extra", ["empty", "generated/empty"])
def test_empty_untracked_directories_are_not_recoverable_from_git(copy, capsys, extra):
    (copy.tree / extra).mkdir(parents=True)
    assert "0 for review" in report(copy, capsys)


def test_scan_timeout_clears_partial_verdict_and_restores_alarm(copy, capsys, monkeypatch):
    from sessiongc import finished
    import signal
    import time

    previous = signal.getsignal(signal.SIGALRM)
    monkeypatch.setattr(finished, "SCAN_SECONDS", 0.02, raising=False)

    def slow(paths):
        print("REVIEW premature")
        time.sleep(0.15)
        return {}, 0

    monkeypatch.setattr(finished, "activity", slow)
    result = report(copy, capsys, 1)
    assert "INCOMPLETE" in result and "REVIEW" not in result
    assert signal.getsignal(signal.SIGALRM) == previous
    assert not signal.getitimer(signal.ITIMER_REAL)[0]


def test_real_schedule_discovery_in_report(copy, capsys, monkeypatch):
    from sessiongc import finished

    root = copy.home / "system"
    units = root / "multi-user.target.wants"
    units.mkdir(parents=True)
    packaged = copy.home / "vendor"
    packaged.mkdir()
    service = packaged / "something.service"
    service.write_text("[Service]\nExecStart=/bin/true\n")
    (units / "active.service").symlink_to(service)
    cron = copy.home / "etc/cron.d"
    cron.mkdir(parents=True)
    (cron / "job").write_text("* * * * * dev /bin/true\n")
    override = root / "something.service.d/override.conf"
    override.parent.mkdir()
    monkeypatch.setattr(finished, "scheduled_files", copy.discovery)
    monkeypatch.setattr(finished, "user_crontab", lambda: b"")
    monkeypatch.setattr(finished, "ETC", copy.home / "etc")
    monkeypatch.setattr(finished, "unit_dirs", lambda: [root])
    monkeypatch.setattr(finished, "VENDOR_DIRS", [packaged])
    assert "1 for review" in report(copy, capsys)
    override.write_text(f"[Service]\nWorkingDirectory={copy.tree}\n")
    assert "local service" in report(copy, capsys)
    override.write_text("[Service]\n")
    service.write_text(f"[Service]\nWorkingDirectory={copy.tree}\n")
    assert "0 for review" in report(copy, capsys)
    service.write_text("[Service]\nExecStart=/bin/true\n")
    (cron / "job").write_text(f"* * * * * dev {copy.tree}/task\n")
    assert "0 for review" in report(copy, capsys)


def test_repo_discovery_error_cannot_expose_paths_or_report_success(copy, capsys, monkeypatch):
    def missing():
        raise PermissionError("private detail")

    monkeypatch.setattr(cli, "discover_repos", missing)
    out = report(copy, capsys, 1)
    assert "INCOMPLETE" in out and "private detail" not in out


@pytest.mark.parametrize("lock", [
    "packed-refs.lock", "refs/heads/claude/done.lock", "refs/heads/main.lock",
    "refs/remotes/origin/main.lock", "index.lock",
])
def test_shared_repo_locks_also_protect_a_copy(copy, capsys, lock):
    path = copy.repo / ".git" / lock
    path.touch()
    assert "0 for review" in report(copy, capsys)
    assert path.is_file()


def test_same_size_edit_with_restored_mtime_cannot_rely_on_git_stat_cache(copy, capsys):
    git(copy.repo, "config", "core.trustctime", "false")
    git(copy.repo, "config", "core.checkStat", "minimal")
    file = copy.tree / "a"
    stamp = file.stat()
    # Avoid Git's separate "racily clean" check on files the same age as the index.
    index = Path(git(copy.tree, "rev-parse", "--absolute-git-dir")) / "index"
    os.utime(index, (stamp.st_atime, stamp.st_mtime + 10))
    file.write_text("two")
    os.utime(file, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert "0 for review" in report(copy, capsys)
    assert file.read_text() == "two"


def test_unit_search_includes_user_data_and_runtime(tmp_path, monkeypatch):
    from sessiongc import finished

    data = tmp_path / "home/.local/share/systemd/user"
    runtime = tmp_path / "run/user/123/systemd/user"
    for folder in (data, runtime):
        folder.mkdir(parents=True)
    (data / "local.service").write_text(f"[Service]\nWorkingDirectory={tmp_path}/one\n")
    (runtime / "job.service").write_text(f"[Service]\nWorkingDirectory={tmp_path}/two\n")
    monkeypatch.setattr(finished, "user_crontab", lambda: b"")
    monkeypatch.setattr(finished, "ETC", tmp_path / "etc")
    monkeypatch.setattr(finished, "user_processes", lambda: [])
    monkeypatch.setattr(finished.subprocess, "run", lambda args, **kw: SimpleNamespace(
        returncode=0, stdout=(f"{data}\n{runtime}\n" if "--user" in args else "/usr/empty\n"),
        stderr=""))
    refs, denied = finished.activity({tmp_path / "one", tmp_path / "two"})
    assert len(refs) == 2 and denied == 0


def test_generated_wants_link_must_resolve_by_name_in_another_unit_dir(tmp_path, monkeypatch):
    from sessiongc import finished

    generated = tmp_path / "generator/multi-user.target.wants"
    packaged = tmp_path / "vendor"
    generated.mkdir(parents=True)
    packaged.mkdir()
    (generated / "worker.service").symlink_to("../worker.service")
    monkeypatch.setattr(finished, "user_crontab", lambda: b"")
    monkeypatch.setattr(finished, "ETC", tmp_path / "etc")
    monkeypatch.setattr(finished, "unit_dirs", lambda: [generated.parent, packaged])
    monkeypatch.setattr(finished, "user_processes", lambda: [])
    job = tmp_path / "one"
    with pytest.raises((OSError, finished.Skip)):
        finished.activity({job})
    (packaged / "worker.service").write_text(f"[Service]\nWorkingDirectory={job}\n")
    assert job in finished.activity({job})[0]
