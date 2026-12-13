"""The Notion backlog store, against an in-memory fake of the Notion API (no network)."""
from __future__ import annotations

import copy
import io
import json
import os
import re
import uuid
from datetime import date
from pathlib import Path

import pytest
import yaml

from backlogrun import cli as br
from backlogstore import cli as bcli
from backlogstore import mapping as m
from backlogstore.store import NotionStore, StoreError, WriteRefused, YamlStore


class FakeNotion:
    """Just enough of Notion API 2022-06-28 for the store: pages, one database, children."""

    def __init__(self):
        self.pages: dict[str, dict] = {}
        self.blocks: dict[str, list[dict]] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail: dict[str, int] = {}          # method -> fail the Nth such call (1-based)
        self.seen: dict[str, int] = {}

    def _maybe_fail(self, method):
        self.seen[method] = self.seen.get(method, 0) + 1
        if self.fail.get(method) == self.seen[method]:
            raise RuntimeError(f"injected {method} failure")

    @staticmethod
    def _stored(props: dict) -> dict:
        out = copy.deepcopy(props)
        for v in out.values():
            for key in ("rich_text", "title"):
                for piece in v.get(key, []) or []:
                    piece["plain_text"] = piece["text"]["content"]
            d = v.get("date")
            if d and "T" in d.get("start", ""):          # Notion keeps minutes only, adds milliseconds
                d["start"] = d["start"][:16] + ":00.000+00:00"
        return out

    def call(self, method, path, payload=None):
        self.calls.append((method, path))
        self._maybe_fail(method)
        if method == "POST" and path == "/pages":
            pid = str(uuid.uuid4())
            self.pages[pid] = {"id": pid, "url": f"https://notion.test/{pid}", "archived": False,
                               "properties": self._stored(payload["properties"])}
            self.blocks[pid] = []
            self.append(pid, payload.get("children", []))
            return self.pages[pid]
        if method == "PATCH" and path.startswith("/pages/"):
            pid = path.split("/")[2]
            self.pages[pid]["properties"].update(self._stored(payload["properties"]))
            return self.pages[pid]
        if method == "DELETE" and path.startswith("/blocks/"):
            bid = path.split("/")[2]
            for blocks in self.blocks.values():
                blocks[:] = [b for b in blocks if b["id"] != bid]
            return {}
        raise AssertionError(f"unexpected call {method} {path}")

    def query(self, database_id, filter_=None):
        self.calls.append(("QUERY", str(filter_)))
        out = []
        for p in self.pages.values():
            if filter_:
                prop = p["properties"].get(filter_["property"], {})
                if "rich_text" in filter_:
                    if m.plain(prop.get("rich_text", [])) != filter_["rich_text"]["equals"]:
                        continue
                if "select" in filter_:
                    if (prop.get("select") or {}).get("name") != filter_["select"]["equals"]:
                        continue
            out.append(copy.deepcopy(p))
        return out

    def children(self, block_id):
        self.calls.append(("CHILDREN", block_id))
        return copy.deepcopy(self.blocks[block_id])

    def append(self, block_id, blocks):
        self._maybe_fail("APPEND")
        for b in blocks:
            b = copy.deepcopy(b)
            b["id"] = str(uuid.uuid4())
            for piece in b[b["type"]].get("rich_text", []):
                piece["plain_text"] = piece["text"]["content"]
            self.blocks[block_id].append(b)


@pytest.fixture
def fake():
    return FakeNotion()


@pytest.fixture
def store(fake):
    return NotionStore(fake, "db-1")


def full_item(**over):
    item = {
        "id": "2026-12-11-sample-item", "title": "Sample: every kind of field", "repo": "ai-harness",
        "status": "in_review", "created": date(2026, 12, 11),
        "prompt": "Target repo: ~/projects/ai-harness\n\n  indented line  \n\tTabbed\n" + "x" * 13500 + "\nend\n",
        "branch": "claude/bl-sample-item", "council": "Approve.\nWith two lines.", "worked": date(2026, 12, 11),
        "note": "runner: " + "n" * 2500, "session": "abc-123", "cost_usd": 1.23, "worked_at": "2026-12-11T22:00:51Z",
        "reviewed_sha": "a" * 40, "review_rounds": 2, "follow_ups": ["one", "two: with colon"],
        "not_before": "2026-12-19", "source": "feedback_reports/1234", "progress": "half done",
        "review_identity_source": "council", "merged": "2026-12-04 (approved \"merge all\")",
        "empty_text": "", "nothing": None, "gate_ok": True, "result": "kept in other fields",
    }
    item.update(over)
    return item


def test_full_item_round_trips_identically(store):
    item = full_item()
    assert store.add(item) == "created"
    back = m.public(store.get(item["id"]))
    assert m.canon(back) == m.canon(item)
    # Long note: the column holds a pointer, the body the full text.
    page = next(iter(store.n.pages.values()))
    assert m.plain(page["properties"]["Result"]["rich_text"]).endswith(m.NOTE_MOVED)
    assert page["properties"]["Status"]["select"]["name"] == "In review"


def test_real_backlog_round_trips(store, tmp_path):
    src = Path.home() / "projects" / "backlog" / "backlog.yaml"
    if not src.exists() or src.read_text(errors="ignore").lstrip().startswith("#!"):
        pytest.skip("no live backlog.yaml to compare")
    try:
        items = br.load_yaml(str(src))["items"]
    except Exception:
        pytest.skip("backlog.yaml is the frozen placeholder")
    for it in items:
        store.add(it)
    active, finished = store.load(with_body=True, finished_body=True)
    got = {i["id"]: m.public(i) for i in active + finished}
    assert len(got) == len(items)
    for it in items:
        assert m.canon(got[it["id"]]) == m.canon(it), it["id"]


def test_add_refuses_duplicates_and_if_absent_is_success(store):
    store.add(full_item())
    with pytest.raises(StoreError, match="already exists"):
        store.add(full_item())
    assert store.add(full_item(), if_absent=True) == "exists"
    assert len(store.n.pages) == 1


def test_mutate_writes_only_changed_columns_and_finishes(store, fake):
    store.add(full_item())
    fake.calls.clear()
    out = store.mutate("2026-12-11-sample-item", lambda it: it.pop("reviewed_sha"))
    patches = [c for c in fake.calls if c[0] == "PATCH"]
    assert len(patches) == 1 and "reviewed_sha" not in out
    page = next(iter(fake.pages.values()))
    assert page["properties"]["Reviewed SHA"]["rich_text"] == []
    assert not [c for c in fake.calls if c[0] == "DELETE"]          # body untouched
    done = store.mutate("2026-12-11-sample-item", lambda it: it.update(merged=date(2026, 12, 12)),
                        archive_as="done")
    assert done["status"] == "done" and "finished" not in done     # no Finished column (2026-12-13)
    active, finished = store.load()
    assert not active and [i["id"] for i in finished] == ["2026-12-11-sample-item"]


def test_mutate_rewrites_body_but_keeps_owner_blocks(store, fake):
    store.add(full_item())
    pid = next(iter(fake.pages))
    fake.blocks[pid].append({"id": "own", "type": "paragraph",
                             "paragraph": {"rich_text": [{"text": {"content": "Rex's note"}, "plain_text": "Rex's note"}]}})
    store.mutate("2026-12-11-sample-item", lambda it: it.update(prompt=it["prompt"] + "\nREVIEW: changes"))
    assert any(b["id"] == "own" for b in fake.blocks[pid])
    assert store.get("2026-12-11-sample-item")["prompt"].endswith("REVIEW: changes")


def test_projects_are_not_backlog_items(store):
    store.add(full_item())
    store.add({"id": "2026-12-11-a-project", "title": "A project", "kind": "Project", "status": "in-progress"})
    active, _ = store.load(with_body=False)
    assert [i["id"] for i in active] == ["2026-12-11-sample-item"]
    active, _ = store.load(with_body=False, include_projects=True)
    assert len(active) == 2


def test_worker_sessions_cannot_write(store, monkeypatch):
    monkeypatch.setenv("BACKLOG_RUN", "1")
    with pytest.raises(WriteRefused):
        store.add(full_item())
    assert "Bash(backlog *)" in br.DENY_RULES


def test_config_store_kind(tmp_path, monkeypatch):
    default = os.path.join(br.PROJECTS, "backlog", "backlog.yaml")
    monkeypatch.setenv("BACKLOG_STORE", "notion")
    assert br.Config(backlog_path=default).store_kind() == "notion"
    assert br.Config(backlog_path=str(tmp_path / "backlog.yaml")).store_kind() == "yaml"
    monkeypatch.delenv("BACKLOG_STORE")
    env = tmp_path / ".env"
    env.write_text("BACKLOG_STORE=notion\n")
    assert br.Config(backlog_path=default, env_file=str(env)).store_kind() == "notion"
    env.write_text("OTHER=1\n")
    assert br.Config(backlog_path=default, env_file=str(env)).store_kind() == "yaml"


def notion_cfg(tmp_path, store):
    cfg = br.Config(backlog_path=str(tmp_path / "unused.yaml"), state_dir=str(tmp_path / "state"),
                    store="notion")
    cfg.git_enabled = False
    cfg.extra["_notion_store"] = store
    return cfg


def test_runner_hold_and_reopen_through_notion(store, tmp_path):
    store.add(full_item(status="open", id="2026-12-11-runner-item"))
    cfg = notion_cfg(tmp_path, store)
    assert [i["id"] for i in br.load_active(cfg)["items"]] == ["2026-12-11-runner-item"]
    br.mutate_backlog(cfg, "2026-12-11-runner-item", lambda it: it.update(status="held", note="why"))
    assert store.get("2026-12-11-runner-item")["status"] == "held"
    assert br.backlog_commit(cfg, "msg") == "saved in Notion"
    br.mutate_backlog(cfg, "2026-12-11-runner-item", lambda it: None, archive_as="dropped")
    assert [i["id"] for i in br.load_archive(cfg)["items"]] == ["2026-12-11-runner-item"]
    assert br.load_active(cfg)["items"] == []


def run_cli(argv, store, stdin="", monkeypatch=None):
    out, err = io.StringIO(), io.StringIO()
    import backlogstore.cli as c
    monkeypatch.setattr(c, "open_store", lambda *a, **k: store)
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    monkeypatch.setattr("sys.stdout", out)
    monkeypatch.setattr("sys.stderr", err)
    rc = c.main(argv)
    return rc, out.getvalue(), err.getvalue()


def test_cli_add_defaults_and_validation(store, monkeypatch):
    item = {"id": "2026-12-11-from-close", "title": "From /close", "repo": "sat-prep", "prompt": "Do X.\n"}
    rc, out, _ = run_cli(["add"], store, json.dumps(item), monkeypatch)
    assert rc == 0 and out.strip() == "created 2026-12-11-from-close"
    got = store.get("2026-12-11-from-close")
    assert got["status"] == "open" and got["area"] == "Attain Prep" and got["created"]
    rc, _, err = run_cli(["add"], store, json.dumps(item), monkeypatch)
    assert rc == 3 and "duplicate" in err
    rc, out, _ = run_cli(["add", "--if-absent"], store, json.dumps(item), monkeypatch)
    assert rc == 0 and out.strip() == "exists 2026-12-11-from-close"
    rc, _, err = run_cli(["add"], store, json.dumps({"id": "bad id", "title": "t"}), monkeypatch)
    assert rc == 2 and "YYYY-MM-DD" in err
    rc, _, err = run_cli(["add"], store, json.dumps({**item, "id": "2026-12-11-no-prompt", "prompt": ""}), monkeypatch)
    assert rc == 2 and "prompt" in err


def test_cli_export_json_for_feedback_reconcile(store, monkeypatch):
    store.add(full_item(id="2026-12-11-feedback-bug-1", repo="sat-prep", status="open",
                        source="feedback_reports/1"))
    store.add(full_item(id="2026-12-11-feedback-bug-2", repo="sat-prep", status="done",
                        merged=date(2026, 12, 12), merge_commit="b" * 40, source="feedback_reports/2"))
    fields = "id,repo,source,status,branch,worked,note,merged,merge_commit,dropped"
    rc, out, _ = run_cli(["export", "--json", "--repo", "sat-prep", "--fields", fields], store, "", monkeypatch)
    data = json.loads(out)
    assert rc == 0 and data["store"] == "notion"
    assert [i["id"] for i in data["active"]] == ["2026-12-11-feedback-bug-1"]
    arch = data["archive"][0]
    assert arch["merged"] == "2026-12-12" and arch["merge_commit"] == "b" * 40 and arch["status"] == "done"
    assert set(arch) <= set(fields.split(","))


def test_cli_set_with_status_guard(store, monkeypatch):
    store.add(full_item(status="held"))
    rc, _, err = run_cli(["set", "2026-12-11-sample-item", "--if-status", "open"], store,
                         json.dumps({"status": "open"}), monkeypatch)
    assert rc == 1 and "not open" in err
    rc, out, _ = run_cli(["set", "2026-12-11-sample-item", "--if-status", "held"], store,
                         json.dumps({"status": "open", "progress": None}), monkeypatch)
    assert rc == 0
    got = store.get("2026-12-11-sample-item")
    assert got["status"] == "open" and "progress" not in got


def test_cli_export_yaml_round_trip_for_rollback(store, monkeypatch, tmp_path):
    store.add(full_item(status="open"))
    store.add(full_item(id="2026-12-11-finished", status="dropped", dropped=date(2026, 12, 12)))
    old_archive = tmp_path / "old-archive.yaml"
    br.write_yaml_atomic(str(old_archive), {"items": [{"id": "2026-01-01-old", "title": "old", "repo": "none",
                                                        "status": "done", "prompt": "p"}]})
    rc, out, _ = run_cli(["export", "--yaml-dir", str(tmp_path / "out"), "--merge-archive", str(old_archive)],
                         store, "", monkeypatch)
    assert rc == 0
    active = br.load_yaml(str(tmp_path / "out" / "backlog.yaml"))["items"]
    arch = br.load_yaml(str(tmp_path / "out" / "archive.yaml"))["items"]
    assert m.canon(active[0]) == m.canon(full_item(status="open", area="Harness")) or \
        m.canon(active[0]) == m.canon(full_item(status="open"))
    assert [i["id"] for i in arch] == ["2026-01-01-old", "2026-12-11-finished"]
    assert m.canon(arch[1]["prompt"]) == m.canon(full_item()["prompt"])   # YAML writer trims trailing spaces


def test_cli_migrate_verifies_every_item(store, monkeypatch, tmp_path):
    src = tmp_path / "backlog.yaml"
    items = [full_item(), full_item(id="2026-12-11-second", status="held", repo="none")]
    br.write_yaml_atomic(str(src), {"items": items})
    rc, out, _ = run_cli(["migrate", "--from", str(src), "--dry-run"], store, "", monkeypatch)
    assert rc == 0 and "[dry-run]" in out and not store.n.pages
    rc, out, _ = run_cli(["migrate", "--from", str(src)], store, "", monkeypatch)
    assert rc == 0 and "verified 2 of 2" in out
    assert store.get("2026-12-11-sample-item")["area"] == "Harness"
    rc, out, _ = run_cli(["migrate", "--from", str(src)], store, "", monkeypatch)
    assert rc == 0 and "created 0, already there 2" in out


def test_yaml_store_add_and_mutate(tmp_path):
    path = tmp_path / "backlog.yaml"
    br.write_yaml_atomic(str(path), {"items": []})
    st = YamlStore(str(path))
    assert st.add(full_item()) == "created"
    assert st.add(full_item(), if_absent=True) == "exists"
    st.mutate("2026-12-11-sample-item", lambda it: None, archive_as="done")
    active, finished = st.load()
    assert not active and finished[0]["status"] == "done"


def test_failed_create_leaves_nothing_and_a_retry_creates(store, fake):
    fake.fail["POST"] = 1
    with pytest.raises(RuntimeError):
        store.add(full_item())
    assert not fake.pages
    assert store.add(full_item(), if_absent=True) == "created"
    assert store.get("2026-12-11-sample-item")["prompt"] == full_item()["prompt"]


def test_interrupted_body_rewrite_still_reads_the_new_text_and_heals(store, fake):
    store.add(full_item())
    fake.fail["DELETE"] = fake.seen.get("DELETE", 0) + 1
    with pytest.raises(RuntimeError):
        store.mutate("2026-12-11-sample-item", lambda it: it.update(prompt="NEW PROMPT\n"))
    assert store.get("2026-12-11-sample-item")["prompt"] == "NEW PROMPT\n"   # last copy wins
    store.mutate("2026-12-11-sample-item", lambda it: it.update(prompt="NEWER\n"))
    pid = next(iter(fake.pages))
    headings = [m.plain(b["heading_3"]["rich_text"]) for b in fake.blocks[pid] if b["type"] == "heading_3"]
    assert headings.count("Prompt") == 1
    assert store.get("2026-12-11-sample-item")["prompt"] == "NEWER\n"


def test_concurrent_adds_of_one_id_make_one_page(store, fake):
    import threading
    orig = fake.query

    def slow_query(*a, **k):
        out = orig(*a, **k)
        import time
        time.sleep(0.05)
        return out
    fake.query = slow_query
    results = []
    threads = [threading.Thread(target=lambda: results.append(store.add(full_item(), if_absent=True)))
               for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(results) == ["created", "exists", "exists", "exists"]
    assert len(fake.pages) == 1


def test_duplicate_ids_are_an_error_not_a_missing_item(store, fake):
    store.add(full_item())
    page = next(iter(fake.pages.values()))
    clone = copy.deepcopy(page)
    clone["id"] = "dup"
    fake.pages["dup"] = clone
    fake.blocks["dup"] = []
    with pytest.raises(StoreError, match="share Item ID"):
        store.mutate("2026-12-11-sample-item", lambda it: None)
    with pytest.raises(KeyError):
        store.mutate("2026-12-11-nope", lambda it: None)


def test_finished_item_show_keeps_its_prompt(store, tmp_path, capsys):
    store.add(full_item(status="done", merged=date(2026, 12, 12)))
    cfg = notion_cfg(tmp_path, store)
    args = br.build_parser().parse_args(["show", "2026-12-11-sample-item"])
    assert br.cmd_show(args, cfg) == 0
    assert "Target repo: ~/projects/ai-harness" in capsys.readouterr().out


def test_export_fields_give_the_full_long_note(store, monkeypatch):
    store.add(full_item(status="open"))
    rc, out, _ = run_cli(["export", "--json", "--fields", "id,status,note"], store, "", monkeypatch)
    item = json.loads(out)["active"][0]
    assert item["note"] == full_item()["note"]
    assert not [c for c in store.n.calls if c[0] == "CHILDREN"][1:]   # only the one long-note page


def test_export_fields_find_values_kept_under_other_fields(store, monkeypatch):
    # `merged` with a comment cannot be a date column, so it lives in the body.
    store.add(full_item(id="2026-12-11-plain", status="done", note="short", merged=date(2026, 12, 1)))
    store.add(full_item(id="2026-12-11-spilled", status="done", note="short"))
    store.n.calls.clear()
    rc, out, _ = run_cli(["export", "--json", "--fields", "id,merged"], store, "", monkeypatch)
    arch = {i["id"]: i for i in json.loads(out)["archive"]}
    assert arch["2026-12-11-spilled"]["merged"] == full_item()["merged"]
    assert arch["2026-12-11-plain"]["merged"] == "2026-12-01"
    assert len([c for c in store.n.calls if c[0] == "CHILDREN"]) == 1    # only the spilled page


def test_status_changes_last_and_body_first(store, fake):
    store.add(full_item(status="open"))
    fake.calls.clear()
    store.mutate("2026-12-11-sample-item", lambda it: it.update(status="in_review", council="New verdict"))
    kinds = [c[0] for c in fake.calls if c[0] in ("PATCH", "DELETE")]
    # body append is not in calls (fake.append); the status PATCH is the last PATCH, before deletes
    patches = [c for c in fake.calls if c[0] == "PATCH"]
    assert kinds.index("DELETE") > len(patches) - 1
    page = next(iter(fake.pages.values()))
    assert page["properties"]["Status"]["select"]["name"] == "In review"


def test_add_rejects_unsafe_repo(store, monkeypatch):
    item = {"id": "2026-12-11-bad-repo", "title": "t", "repo": "../etc", "prompt": "p"}
    rc, _, err = run_cli(["add"], store, json.dumps(item), monkeypatch)
    assert rc == 2 and "folder name" in err


def test_runner_items_carry_no_store_bookkeeping(store, tmp_path):
    store.add(full_item(status="open"))
    cfg = notion_cfg(tmp_path, store)
    item = br.load_active(cfg)["items"][0]
    assert not [k for k in item if k.startswith("_")]


def test_items_load_oldest_first(store, fake):
    for n in range(3):
        store.add(full_item(id=f"2026-12-11-item-{n}", status="open"))
    for i, page in enumerate(fake.pages.values()):
        page["created_time"] = f"2026-12-11T10:0{2 - i}:00.000Z"          # reversed
    ids = [i["id"] for i in store.load(with_body=False)[0]]
    assert ids == ["2026-12-11-item-2", "2026-12-11-item-1", "2026-12-11-item-0"]
    for page in fake.pages.values():
        page["created_time"] = "2026-12-11T10:00:00.000Z"                   # same minute
    ids = [i["id"] for i in store.load(with_body=False)[0]]
    assert ids == ["2026-12-11-item-0", "2026-12-11-item-1", "2026-12-11-item-2"]


def test_finished_items_are_not_mutated_without_finished_ok(store, monkeypatch):
    store.add(full_item(status="done"))
    with pytest.raises(KeyError, match="finished"):
        store.mutate("2026-12-11-sample-item", lambda it: None)
    rc, _, err = run_cli(["set", "2026-12-11-sample-item"], store, json.dumps({"status": "open"}), monkeypatch)
    assert rc == 1
    rc, _, _ = run_cli(["set", "2026-12-11-sample-item", "--finished-ok"], store, json.dumps({"status": "open"}), monkeypatch)
    assert rc == 0 and store.get("2026-12-11-sample-item")["status"] == "open"


def test_set_to_done_archives_in_yaml_too(tmp_path, monkeypatch):
    path = tmp_path / "backlog.yaml"
    br.write_yaml_atomic(str(path), {"items": [full_item(status="in_review")]})
    st = YamlStore(str(path))
    rc, _, _ = run_cli(["set", "2026-12-11-sample-item"], st, json.dumps({"status": "done"}), monkeypatch)
    assert rc == 0
    active, finished = st.load()
    assert not active and finished[0]["status"] == "done"


def test_set_validates_the_whole_item(store, monkeypatch):
    store.add(full_item(status="open"))
    rc, _, err = run_cli(["set", "2026-12-11-sample-item"], store, json.dumps({"prompt": None}), monkeypatch)
    assert rc == 2 and "prompt" in err
    rc, _, err = run_cli(["set", "2026-12-11-sample-item"], store, json.dumps({"repo": "../x"}), monkeypatch)
    assert rc == 2 and "folder name" in err


def test_runner_single_item_commands_read_one_page(store, fake, tmp_path):
    for n in range(5):
        store.add(full_item(id=f"2026-12-11-item-{n}", status="in_review"))
    cfg = notion_cfg(tmp_path, store)
    fake.calls.clear()
    assert br.get_active(cfg, "2026-12-11-item-3")["id"] == "2026-12-11-item-3"
    assert len([c for c in fake.calls if c[0] == "CHILDREN"]) == 1


def test_migrate_validates_every_item_before_writing(store, monkeypatch, tmp_path):
    src = tmp_path / "backlog.yaml"
    br.write_yaml_atomic(str(src), {"items": [full_item(), full_item(id="2026-12-11-bad", repo="../x")]})
    rc, _, err = run_cli(["migrate", "--from", str(src)], store, "", monkeypatch)
    assert rc == 2 and "nothing written" in err and "2026-12-11-bad" in err
    assert not store.n.pages


def test_append_is_one_request_or_refused():
    from backlogstore.notion import Notion, NotionError
    import requests
    n = Notion("token", session=requests.Session())
    with pytest.raises(NotionError, match="one append"):
        n.append("page", [{}] * 101)


def test_removed_section_is_masked_even_if_cleanup_fails(store, fake):
    store.add(full_item())
    fake.fail["DELETE"] = fake.seen.get("DELETE", 0) + 1
    with pytest.raises(RuntimeError):
        store.mutate("2026-12-11-sample-item", lambda it: it.pop("follow_ups"))
    assert "follow_ups" not in store.get("2026-12-11-sample-item")


def test_identical_retry_cleans_duplicate_sections(store, fake):
    store.add(full_item())
    fake.fail["DELETE"] = fake.seen.get("DELETE", 0) + 1
    with pytest.raises(RuntimeError):
        store.mutate("2026-12-11-sample-item", lambda it: it.update(council="v2"))
    store.mutate("2026-12-11-sample-item", lambda it: it.update(council="v2"))   # same change again
    pid = next(iter(fake.pages))
    titles = [m.plain(b["heading_3"]["rich_text"]) for b in fake.blocks[pid] if b["type"] == "heading_3"]
    assert len(titles) == len(set(titles))
    assert store.get("2026-12-11-sample-item")["council"] == "v2"


def test_owner_paragraph_under_a_section_does_not_hide_it(store, fake):
    store.add(full_item())
    pid = next(iter(fake.pages))
    blocks = fake.blocks[pid]
    i = next(n for n, b in enumerate(blocks) if b["type"] == "heading_3" and m.plain(b["heading_3"]["rich_text"]) == "Prompt")
    blocks.insert(i + 1, {"id": "note", "type": "paragraph",
                          "paragraph": {"rich_text": [{"text": {"content": "Rex: check this"}, "plain_text": "Rex: check this"}]}})
    assert store.get("2026-12-11-sample-item")["prompt"] == full_item()["prompt"]
    store.mutate("2026-12-11-sample-item", lambda it: it.update(prompt="new\n"))
    assert store.get("2026-12-11-sample-item")["prompt"] == "new\n"
    assert any(b["id"] == "note" for b in fake.blocks[pid])


def test_finished_ok_with_done_finishes_without_a_stamp(store, monkeypatch):
    store.add(full_item(status="held"))
    rc, _, _ = run_cli(["set", "2026-12-11-sample-item", "--finished-ok"], store, json.dumps({"status": "done"}), monkeypatch)
    got = store.get("2026-12-11-sample-item")
    assert rc == 0 and got["status"] == "done" and "finished" not in got and "finished" not in got["_spilled"]


REMOVED = ("Mode", "Done when", "Checks", "Finished", "Run ID", "Resume", "Part of")


def test_removed_columns_are_never_written_or_set_up():
    # Removed 2026-12-13: `backlog setup` must not add them back, and a new page must not name them.
    assert not set(REMOVED) & set(bcli.schema())
    assert not set(REMOVED) & set(m.properties(full_item()))
    assert not set(REMOVED) & {name for _, name, _ in m.COLUMNS}


def test_legacy_keys_of_removed_columns_round_trip_through_other_fields(store):
    legacy = {"mode": "Build", "done_when": "tests pass", "checks": "pytest", "finished": "2026-12-12",
              "run_id": "r1", "resume": "claude --resume x"}
    store.add(full_item(**legacy))
    got = store.get("2026-12-11-sample-item")
    assert {k: got[k] for k in legacy} == legacy
    assert set(legacy) <= set(got["_spilled"])
    assert m.canon(m.public(got)) == m.canon(full_item(**legacy))
