"""Two stores behind one interface.

NotionStore: the one list (Notion database "Work"), used when BACKLOG_STORE=notion.
YamlStore: the old backlog.yaml + archive.yaml files. Kept for rollback (BACKLOG_STORE=yaml)
and for the explicit one-item files the Product work queue controller hands to backlog-run.

BACKLOG_STORE is read from the process environment first, then from ~/.env, so cron jobs
(which never load ~/.env) switch together with interactive shells.
"""
from __future__ import annotations

import contextlib
import copy
import fcntl
import json
import os
from datetime import date, datetime, timezone
from pathlib import Path

from . import mapping as m
from .notion import Notion, NotionError, read_env_value, read_token

HOME = os.path.expanduser("~")
DEFAULT_ENV_FILE = os.path.join(HOME, ".env")
DEFAULT_YAML = os.path.join(HOME, "projects", "backlog", "backlog.yaml")
CONFIG_PATH = os.path.join(HOME, ".config", "backlog", "config.json")
LOCK_PATH = os.environ.get("BACKLOG_STORE_LOCK") or os.path.join(HOME, ".local", "state", "backlog", "store.lock")
LOCK_WAIT_S = 120


class StoreError(RuntimeError):
    pass


class WriteRefused(StoreError):
    pass


def store_setting(env_file: str = DEFAULT_ENV_FILE) -> str:
    value = os.environ.get("BACKLOG_STORE") or read_env_value(env_file, "BACKLOG_STORE") or "yaml"
    value = value.strip().lower()
    if value not in ("yaml", "notion"):
        raise StoreError(f"BACKLOG_STORE must be yaml or notion, not {value!r}")
    return value


def guard_write() -> None:
    """An unattended backlog-run worker session must never change the shared list."""
    if os.environ.get("BACKLOG_RUN") == "1":
        raise WriteRefused("backlog writes are refused inside a backlog-run worker session (BACKLOG_RUN=1)")


@contextlib.contextmanager
def writer_lock(path: str | None = None, wait_s: int = LOCK_WAIT_S):
    """One writer at a time on this machine. Every automated writer (the `backlog` command,
    backlog-run, the cockpit) runs on bebop-vm, so this host lock serializes check-then-create
    and read-modify-write. Edits by hand in Notion are not covered; they are rare and the
    window is about a second."""
    import time
    path = path or os.environ.get("BACKLOG_STORE_LOCK") or LOCK_PATH
    Path(path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(path, "a") as fh:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise StoreError(f"another backlog writer holds {path}; try again shortly") from None
                time.sleep(0.5)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def today() -> date:
    return datetime.now(timezone.utc).date()


def load_config(path: str = CONFIG_PATH) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


# ----------------------------------------------------------------------------- Notion

class NotionStore:
    kind = "notion"

    def __init__(self, client: Notion, database_id: str):
        if not database_id:
            raise StoreError("no Notion database configured; run `backlog setup --parent <page id>`")
        self.n, self.db = client, database_id

    @classmethod
    def from_env(cls, env_file: str = DEFAULT_ENV_FILE, config_path: str = CONFIG_PATH) -> "NotionStore":
        cfg = load_config(config_path)
        db = os.environ.get("BACKLOG_NOTION_DB") or cfg.get("database_id", "")
        return cls(Notion(read_token(env_file)), db)

    # -- reads
    def _pages(self, filter_: dict | None = None) -> list[dict]:
        pages = self.n.query(self.db, filter_)
        return [p for p in pages if not p.get("archived") and not p.get("in_trash")]

    def _item(self, page: dict, with_body: bool) -> dict:
        blocks = self.n.children(page["id"]) if with_body else None
        return m.item_from_page(page, blocks)

    def load(self, *, with_body: bool = True, repo: str | None = None,
             include_projects: bool = False, finished_body: bool = False) -> tuple[list[dict], list[dict]]:
        """(active, finished) items. Bodies (prompts, reviews, other fields) are read for
        active items when with_body, and for finished items only when finished_body."""
        filter_ = {"property": "Repository", "select": {"equals": repo}} if repo else None
        active, finished = [], []
        # Deterministic order (Notion's own timestamps are rounded to the minute): Created day,
        # then page creation, then Item ID. Item IDs start with their date, so this matches
        # the old append order of the YAML file closely.
        heads = [(page, m.item_from_page(page)) for page in self._pages(filter_)]
        heads.sort(key=lambda ph: (str(ph[1].get("created") or ""), ph[0].get("created_time") or "",
                                   str(ph[1].get("id") or "")))
        for page, head in heads:
            if head.get("kind") == "Project" and not include_projects:
                continue
            if head.get("status") in m.FINISHED:
                finished.append(self._item(page, True) if finished_body else head)
            else:
                active.append(self._item(page, True) if with_body else head)
        return active, finished

    def find_pages(self, item_id: str) -> list[dict]:
        return self._pages({"property": "Item ID", "rich_text": {"equals": item_id}})

    def get(self, item_id: str, *, with_body: bool = True) -> dict | None:
        pages = self.find_pages(item_id)
        if len(pages) > 1:
            raise StoreError(f"{len(pages)} Notion pages share Item ID {item_id}; fix the duplicate first")
        return self._item(pages[0], with_body) if pages else None

    # -- writes
    def add(self, item: dict, *, if_absent: bool = False) -> str:
        guard_write()
        item = m.public(item)
        if not item.get("id") or not item.get("title"):
            raise StoreError("an item needs an id and a title")
        blocks = m.body_blocks(item)
        if len(blocks) > 100:
            raise StoreError(f"{item['id']}: body needs {len(blocks)} blocks; at most 100 fit in one create")
        with writer_lock():
            if self.find_pages(item["id"]):
                if if_absent:
                    return "exists"
                raise StoreError(f"Item ID {item['id']} already exists")
            # One request: the page and its body (prompt included) exist together or not at all.
            self.n.call("POST", "/pages", {"parent": {"database_id": self.db},
                                           "properties": m.properties(item), "children": blocks})
        return "created"

    def mutate(self, item_id: str, fn, *, archive_as: str | None = None,
               lock_wait: int = LOCK_WAIT_S, finished_ok: bool = False) -> dict:
        """Re-read -> fn(item) -> write only what changed. fn may raise to abort.
        A finished (Done/Dropped) item is not found unless finished_ok, the same as an item
        in archive.yaml was never found by the YAML store."""
        guard_write()
        with writer_lock(wait_s=lock_wait):
            pages = self.find_pages(item_id)
            if not pages:
                raise KeyError(f"item {item_id} not found in Notion")
            if len(pages) > 1:
                raise StoreError(f"{len(pages)} Notion pages share Item ID {item_id}; fix the duplicate first")
            page = pages[0]
            blocks = self.n.children(page["id"])
            before = m.item_from_page(page, blocks)
            if before.get("status") in m.FINISHED and not finished_ok:
                raise KeyError(f"item {item_id} is {before.get('status')} (finished)")
            item = copy.deepcopy(before)
            fn(item)
            if archive_as:
                item["status"] = archive_as
                item.setdefault("finished", today())
            self._write(page["id"], before, item, blocks)
            return m.public(item)

    def _write(self, page_id: str, before: dict, after: dict, blocks: list[dict]) -> None:
        if m.public(after).get("id") != m.public(before).get("id"):
            raise StoreError("an item's id never changes")
        # Order matters, because Notion has no transactions:
        # 1. append the new body sections (readers take the LAST copy of each section),
        # 2. then change the columns (Status last of all, so an item never looks finished
        #    or reviewed before its text is there),
        # 3. then delete the old sections. A failure after 1 leaves the new text with the
        #    old status (the work is simply redone); after 2, duplicate sections that the
        #    next write removes.
        props = m.changed_properties(m.public(before), m.public(after))
        _, b_body, _ = m.split(m.public(before))
        _, a_body, _ = m.split(m.public(after))
        # A retry of an already-applied change still cleans up duplicate sections.
        body_changed = m.canon(b_body) != m.canon(a_body) or m.has_duplicate_sections(blocks)
        if body_changed:
            removed = set(b_body) - set(a_body)
            new = m.body_blocks(m.public(after)) + m.removal_blocks(removed)
            if len(new) > 100:
                raise StoreError(f"{after.get('id')}: body needs {len(new)} blocks; at most 100 fit in one write")
            if new:
                self.n.append(page_id, new)
        if props:
            status = props.pop("Status", None)
            if props:
                self.n.call("PATCH", f"/pages/{page_id}", {"properties": props})
            if status is not None:
                self.n.call("PATCH", f"/pages/{page_id}", {"properties": {"Status": status}})
        if body_changed:
            for block_id in m.owned_block_ids(blocks):
                self.n.call("DELETE", f"/blocks/{block_id}")


# ----------------------------------------------------------------------------- YAML

class YamlStore:
    """The old files, through backlog-run's own lock and atomic writer."""
    kind = "yaml"

    def __init__(self, backlog_path: str = DEFAULT_YAML):
        self.path = backlog_path

    @property
    def archive_path(self) -> str:
        return os.path.join(os.path.dirname(self.path), "archive.yaml")

    def load(self, *, with_body: bool = True, repo: str | None = None,
             include_projects: bool = False, finished_body: bool = False) -> tuple[list[dict], list[dict]]:
        from backlogrun import cli as br
        active = br.load_yaml(self.path)["items"]
        finished = br.load_yaml(self.archive_path)["items"]
        if not include_projects:
            active = [i for i in active if i.get("kind", "Task") != "Project"]
            finished = [i for i in finished if i.get("kind", "Task") != "Project"]
        if repo:
            active = [i for i in active if i.get("repo") == repo]
            finished = [i for i in finished if i.get("repo") == repo]
        return active, finished

    def get(self, item_id: str, *, with_body: bool = True) -> dict | None:
        active, finished = self.load()
        for it in active + finished:
            if it.get("id") == item_id:
                return it
        return None

    def add(self, item: dict, *, if_absent: bool = False) -> str:
        guard_write()
        from backlogrun import cli as br
        item = m.public(item)
        if not item.get("id") or not item.get("title"):
            raise StoreError("an item needs an id and a title")
        with br.BacklogLock(self.path):
            doc = br.load_yaml(self.path)
            arch = br.load_yaml(self.archive_path)
            if any(i.get("id") == item["id"] for i in doc["items"] + arch["items"]):
                if if_absent:
                    return "exists"
                raise StoreError(f"Item ID {item['id']} already exists")
            doc["items"].append(item)
            br.write_yaml_atomic(self.path, doc)
        return "created"

    def mutate(self, item_id: str, fn, *, archive_as: str | None = None,
               lock_wait: int = LOCK_WAIT_S, finished_ok: bool = False) -> dict:
        guard_write()
        if finished_ok:
            raise StoreError("the YAML store cannot change an archived item")
        from backlogrun import cli as br
        return br._mutate_yaml(self.path, item_id, fn, archive_as=archive_as, lock_wait=lock_wait)


def open_store(kind: str | None = None, *, backlog_path: str = DEFAULT_YAML,
               env_file: str = DEFAULT_ENV_FILE, config_path: str = CONFIG_PATH):
    kind = kind or store_setting(env_file)
    if kind == "notion":
        try:
            return NotionStore.from_env(env_file, config_path)
        except NotionError as e:
            raise StoreError(str(e)) from None
    return YamlStore(backlog_path)
