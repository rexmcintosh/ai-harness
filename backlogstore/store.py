"""Two stores behind one interface.

NotionStore: the one list (Notion database "Work"), used when BACKLOG_STORE=notion.
YamlStore: the old backlog.yaml + archive.yaml files. Kept for rollback (BACKLOG_STORE=yaml)
and for the explicit one-item files the Product work queue controller hands to backlog-run.

BACKLOG_STORE is read from the process environment first, then from ~/.env, so cron jobs
(which never load ~/.env) switch together with interactive shells.
"""
from __future__ import annotations

import copy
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
        for page in self._pages(filter_):
            head = m.item_from_page(page)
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
        if self.find_pages(item["id"]):
            if if_absent:
                return "exists"
            raise StoreError(f"Item ID {item['id']} already exists")
        page = self.n.call("POST", "/pages", {"parent": {"database_id": self.db},
                                              "properties": m.properties(item)})
        blocks = m.body_blocks(item)
        if blocks:
            self.n.append(page["id"], blocks)
        return "created"

    def mutate(self, item_id: str, fn, *, archive_as: str | None = None) -> dict:
        """Re-read -> fn(item) -> write only what changed. fn may raise to abort."""
        guard_write()
        pages = self.find_pages(item_id)
        if len(pages) != 1:
            raise KeyError(f"item {item_id} not found in Notion" if not pages
                           else f"{len(pages)} Notion pages share Item ID {item_id}")
        page = pages[0]
        blocks = self.n.children(page["id"])
        before = m.item_from_page(page, blocks)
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
        props = m.changed_properties(m.public(before), m.public(after))
        if props:
            self.n.call("PATCH", f"/pages/{page_id}", {"properties": props})
        _, b_body, _ = m.split(m.public(before))
        _, a_body, _ = m.split(m.public(after))
        if m.canon(b_body) != m.canon(a_body):
            for block_id in m.owned_block_ids(blocks):
                self.n.call("DELETE", f"/blocks/{block_id}")
            new = m.body_blocks(m.public(after))
            if new:
                self.n.append(page_id, new)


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

    def mutate(self, item_id: str, fn, *, archive_as: str | None = None) -> dict:
        guard_write()
        from backlogrun import cli as br
        return br._mutate_yaml(self.path, item_id, fn, archive_as=archive_as)


def open_store(kind: str | None = None, *, backlog_path: str = DEFAULT_YAML,
               env_file: str = DEFAULT_ENV_FILE, config_path: str = CONFIG_PATH):
    kind = kind or store_setting(env_file)
    if kind == "notion":
        try:
            return NotionStore.from_env(env_file, config_path)
        except NotionError as e:
            raise StoreError(str(e)) from None
    return YamlStore(backlog_path)
