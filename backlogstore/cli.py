"""`backlog` — the one door to the shared backlog (Notion database "Work" since 2026-12).

    backlog add [--if-absent]            JSON item (or list) on stdin -> new item(s), status open
    backlog list [--json] [--repo R]     active items (no prompts)
    backlog show <id> [--json]           one item, prompt included
    backlog set <id> [--if-status S]     JSON object on stdin merged into the item (null removes a key)
    backlog export --json [--repo R] [--fields a,b]   {"active": [...], "archive": [...]}
    backlog export --yaml-dir DIR [--merge-archive PATH]   backlog.yaml + archive.yaml (rollback)
    backlog migrate --from PATH [--dry-run]           one-time move of active YAML items
    backlog setup --parent <page id>     create or check the Notion database (safe to rerun)
    backlog where                        which store is live

Exit codes: 0 ok, 1 error, 2 bad input, 3 duplicate, 77 write refused (backlog-run worker).
The Notion key is read from ~/.env (NOTION_TOKEN_BACKLOG) and never printed.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date, datetime
from pathlib import Path

import yaml

from . import mapping as m
from .notion import Notion, NotionError, read_token
from .store import (CONFIG_PATH, DEFAULT_ENV_FILE, DEFAULT_YAML, NotionStore, StoreError, WriteRefused,
                    YamlStore, guard_write, load_config, open_store, store_setting, today)

ID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,100}$")      # one folder name under ~/projects

AREA_BY_REPO = {
    "ai-harness": "Harness", "vps-tools": "Harness", "backlog": "Harness",
    "romance-empire": "Books", "romance-empire-bonus-scenes": "Books",
    "romance-elliecalloway.com": "Books", "rmpeacockwriter.com": "Books",
    "ultimate-portugal": "Ultimate Portugal",
    "splash_poller": "Swim", "swimtrack": "Swim", "swimtrack-website": "Swim", "swimtrack-coach": "Swim",
    "sat-prep": "Attain Prep", "attainprep-site": "Attain Prep",
    "tax-advisor": "Money and tax", "finance-tracker": "Money and tax",
    "monthly-bidding": "Kelly",
}


def _json_default(v):
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    raise TypeError(type(v).__name__)


def _dump(obj) -> str:
    return json.dumps(obj, default=_json_default, ensure_ascii=False, indent=2)


def _read_stdin_json():
    try:
        return json.loads(sys.stdin.read())
    except json.JSONDecodeError as e:
        raise ValueError(f"stdin is not JSON: {e}") from None


def _validate_existing(item: dict) -> None:
    """The whole item after a change must still be a valid item."""
    iid = item.get("id")
    if not isinstance(item.get("title"), str) or not item["title"].strip():
        raise ValueError(f"{iid}: title cannot be empty")
    if item.get("status") not in m.STATUS_TO_NOTION:
        raise ValueError(f"{iid}: status must be one of {', '.join(m.STATUS_TO_NOTION)}")
    kind = item.get("kind", "Task")
    if kind not in m.KINDS:
        raise ValueError(f"{iid}: kind must be Task or Project")
    if kind == "Task":
        repo = item.get("repo")
        if not isinstance(repo, str) or not REPO_RE.match(repo) or ".." in repo:
            raise ValueError(f"{iid}: repo must be one folder name under ~/projects, or 'none'")
        if not isinstance(item.get("prompt"), str) or not item["prompt"].strip():
            raise ValueError(f"{iid}: prompt cannot be empty")


def _validate_new(item: dict) -> dict:
    if not isinstance(item, dict):
        raise ValueError("each item must be a JSON object")
    item = dict(item)
    iid = item.get("id")
    if not isinstance(iid, str) or not ID_RE.match(iid):
        raise ValueError(f"id must look like YYYY-MM-DD-some-slug, got {iid!r}")
    if not isinstance(item.get("title"), str) or not item["title"].strip():
        raise ValueError(f"{iid}: title is required")
    kind = item.get("kind", "Task")
    if kind not in m.KINDS:
        raise ValueError(f"{iid}: kind must be Task or Project")
    if kind == "Task":
        if not isinstance(item.get("repo"), str) or not REPO_RE.match(item["repo"]) or ".." in item["repo"]:
            raise ValueError(f"{iid}: repo must be one folder name under ~/projects, or 'none'")
        if not isinstance(item.get("prompt"), str) or not item["prompt"].strip():
            raise ValueError(f"{iid}: prompt is required (cold-runnable)")
    item.setdefault("status", "open")
    if item["status"] not in m.STATUS_TO_NOTION:
        raise ValueError(f"{iid}: status must be one of {', '.join(m.STATUS_TO_NOTION)}")
    item.setdefault("created", today())
    if kind == "Task" and "area" not in item and item.get("repo") in AREA_BY_REPO:
        item["area"] = AREA_BY_REPO[item["repo"]]
    return item


# ----------------------------------------------------------------------------- commands

def cmd_where(args, store) -> int:
    print(f"store: {store.kind}" + (f" (database {store.db})" if store.kind == "notion" else f" ({store.path})"))
    return 0


def cmd_add(args, store) -> int:
    data = _read_stdin_json()
    items = data if isinstance(data, list) else [data]
    items = [_validate_new(i) for i in items]
    ids = [i["id"] for i in items]
    if len(set(ids)) != len(ids):
        raise ValueError("the same id appears twice in the input")
    rc = 0
    for item in items:
        try:
            outcome = store.add(item, if_absent=args.if_absent)
        except StoreError as e:
            if "already exists" in str(e):
                print(f"duplicate {item['id']}", file=sys.stderr)
                rc = 3
                continue
            raise
        print(f"{outcome} {item['id']}")
    return rc


def cmd_list(args, store) -> int:
    active, _ = store.load(with_body=False, repo=args.repo)
    active = [m.public(i) for i in active]
    if args.json:
        print(_dump(active))
        return 0
    for it in sorted(active, key=lambda i: (str(i.get("status")), str(i.get("id")))):
        print(f"{it.get('status', '?'):12} {it.get('id')}  {it.get('title', '')}")
    print(f"{len(active)} active item(s) in {store.kind}")
    return 0


def cmd_show(args, store) -> int:
    it = store.get(args.id)
    if it is None:
        print(f"no item {args.id}", file=sys.stderr)
        return 1
    it = m.public(it)
    if args.json:
        print(_dump(it))
    else:
        print(yaml.safe_dump(it, allow_unicode=True, sort_keys=False, width=100), end="")
    return 0


def cmd_set(args, store) -> int:
    patch = _read_stdin_json()
    if not isinstance(patch, dict) or not patch:
        raise ValueError("stdin must be a JSON object of fields to change")
    if "id" in patch:
        raise ValueError("an item's id never changes")

    def fn(item):
        if args.if_status and item.get("status") != args.if_status:
            raise StoreError(f"{args.id} is {item.get('status')}, not {args.if_status}; nothing changed")
        for k, v in patch.items():
            if v is None:
                item.pop(k, None)
            else:
                item[k] = v
        _validate_existing(item)

    if args.finished_ok and patch.get("status") in m.FINISHED:
        item = store.mutate(args.id, fn, archive_as=patch["status"], finished_ok=True)
    elif args.finished_ok:
        item = store.mutate(args.id, fn, finished_ok=True)
    elif patch.get("status") in m.FINISHED:
        # Same lifecycle in both stores: finishing an item archives it (YAML moves it to
        # archive.yaml; Notion keeps the page with Status Done or Dropped and a Finished date).
        item = store.mutate(args.id, fn, archive_as=patch["status"])
    else:
        item = store.mutate(args.id, fn)
    print(f"updated {item.get('id')} ({item.get('status')})")
    return 0


def cmd_export(args, store) -> int:
    if args.yaml_dir:
        return _export_yaml(args, store)
    fields = [f for f in args.fields.split(",") if f] if args.fields else None
    # Read columns first; fetch a page's body only when a requested field lives there
    # (prompt, review, a long note, or a key kept under "Other fields").
    active, finished = store.load(with_body=False, repo=args.repo)
    active = [_with_body_if_needed(store, i, fields) for i in active]
    finished = [_with_body_if_needed(store, i, fields) for i in finished]

    def pick(it):
        it = m.public(it)
        return {k: v for k, v in it.items() if k in fields} if fields else it
    print(json.dumps({"store": store.kind, "active": [pick(i) for i in active],
                      "archive": [pick(i) for i in finished]}, default=_json_default, ensure_ascii=False))
    return 0


def _with_body_if_needed(store, item: dict, fields) -> dict:
    if store.kind == "notion" and m.body_needed_for(item, fields):
        return store.get(item["id"]) or item
    return item


def _export_yaml(args, store) -> int:
    from backlogrun import cli as br
    active, finished = store.load(with_body=True, finished_body=True)
    out = Path(args.yaml_dir)
    out.mkdir(parents=True, exist_ok=True)
    arch_items = []
    if args.merge_archive:
        arch_items = br.load_yaml(args.merge_archive)["items"]
    known = {i.get("id") for i in arch_items}
    arch_items += [m.public(i) for i in finished if i.get("id") not in known]
    br.write_yaml_atomic(str(out / "backlog.yaml"), {"items": [m.public(i) for i in active]})
    br.write_yaml_atomic(str(out / "archive.yaml"), {"items": arch_items})
    print(f"wrote {len(active)} active and {len(arch_items)} archived item(s) to {out}")
    return 0


def cmd_migrate(args, store) -> int:
    from backlogrun import cli as br
    if store.kind != "notion":
        raise StoreError("migrate writes to Notion: run it with BACKLOG_STORE=notion")
    source = br.load_yaml(args.source)["items"]
    ids = [i.get("id") for i in source]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise ValueError(f"duplicate ids in {args.source}: {sorted(dupes)}")
    problems = []
    for it in source:
        try:
            _validate_existing({**it, "kind": it.get("kind", "Task")})
            if not isinstance(it.get("id"), str) or not ID_RE.match(it["id"]):
                raise ValueError(f"{it.get('id')!r}: id must look like YYYY-MM-DD-some-slug")
            if len(m.body_blocks(it)) > 100:
                raise ValueError(f"{it['id']}: body needs more than 100 blocks")
        except ValueError as e:
            problems.append(str(e))
    if problems:
        raise ValueError("nothing written; fix these items first:\n  " + "\n  ".join(problems))
    planned = []
    for it in source:
        it = dict(it)
        if "area" not in it and it.get("repo") in AREA_BY_REPO:
            it["area"] = AREA_BY_REPO[it["repo"]]
        planned.append(it)
    counts: dict = {}
    for it in planned:
        counts[it.get("status")] = counts.get(it.get("status"), 0) + 1
    print(f"{len(planned)} item(s) in {args.source}: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    extra_keys = sorted({k for it in planned for k in m.split(it)[2]})
    print(f"fields kept in the page body under 'Other fields': {', '.join(extra_keys) or 'none'}")
    if args.dry_run:
        print("[dry-run] nothing written")
        return 0
    created = existed = 0
    for it in planned:
        if store.add(it, if_absent=True) == "created":
            created += 1
        else:
            existed += 1
    print(f"created {created}, already there {existed}")
    return _verify(store, planned)


def _verify(store, planned) -> int:
    active, finished = store.load(with_body=True, finished_body=True)
    got = {}
    for it in active + finished:
        got.setdefault(it.get("id"), []).append(it)
    bad = 0
    for it in planned:
        found = got.get(it["id"], [])
        if len(found) != 1:
            print(f"MISMATCH {it['id']}: {len(found)} page(s)")
            bad += 1
            continue
        back = m.canon(m.public(found[0]))
        want = m.canon(it)
        if back != want:
            keys = sorted(k for k in set(back) | set(want) if back.get(k) != want.get(k))
            print(f"MISMATCH {it['id']}: differs in {', '.join(keys)}")
            bad += 1
    print(f"verified {len(planned) - bad} of {len(planned)} item(s) read back identical")
    return 1 if bad else 0


# ----------------------------------------------------------------------------- setup

def schema(database_id: str | None = None) -> dict:
    sel = lambda names: {"select": {"options": [{"name": n} for n in names]}}  # noqa: E731
    props = {m.TITLE: {"title": {}}}
    for key, name, kind in m.COLUMNS:
        if kind in ("text", "note"):
            props[name] = {"rich_text": {}}
        elif kind == "select":
            props[name] = sel({"kind": m.KINDS, "mode": m.MODES, "area": m.AREAS}.get(key, ()))
        elif kind == "status":
            props[name] = sel(list(m.STATUS_TO_NOTION.values()))
        elif kind in ("date", "datetime"):
            props[name] = {"date": {}}
        elif kind == "checkbox":
            props[name] = {"checkbox": {}}
        elif kind == "int":
            props[name] = {"number": {"format": "number"}}
        elif kind == "number":
            props[name] = {"number": {"format": "dollar"}}
    props[m.SPILLED] = {"rich_text": {}}
    if database_id:
        props[m.PART_OF] = {"relation": {"database_id": database_id, "single_property": {}}}
    return props


def cmd_setup(args, _store) -> int:
    guard_write()
    n = Notion(read_token(args.env_file))
    parent = args.parent.replace("-", "")
    n.call("GET", f"/pages/{parent}")
    found = [b for b in n.children(parent)
             if b.get("type") == "child_database" and b["child_database"].get("title") == args.title]
    if len(found) > 1:
        raise StoreError(f"{len(found)} databases named {args.title} under that page; refusing to guess")
    if found:
        db = n.call("GET", f"/databases/{found[0]['id']}")
        print(f"found database {db['id']}")
    else:
        db = n.call("POST", "/databases", {"parent": {"type": "page_id", "page_id": parent},
                                            "title": m.rich(args.title), "is_inline": True,
                                            "properties": schema()})
        print(f"created database {db['id']}")
    want = schema(db["id"])
    have = db.get("properties", {})
    patch = {}
    for name, spec in want.items():
        kind = next(iter(spec))
        cur = have.get(name)
        if cur is None:
            patch[name] = spec
            continue
        if cur.get("type") != kind:
            raise StoreError(f"column {name} is {cur.get('type')}, expected {kind}; fix it in Notion")
        if kind == "select":
            present = {o["name"] for o in cur.get("select", {}).get("options", [])}
            missing = [o for o in spec["select"]["options"] if o["name"] not in present]
            if missing:
                patch[name] = {"select": {"options": cur["select"]["options"] + missing}}
    if patch:
        n.call("PATCH", f"/databases/{db['id']}", {"properties": patch})
        print(f"added or extended {len(patch)} column(s): {', '.join(sorted(patch))}")
    cfg = load_config(args.config)
    cfg.update(database_id=db["id"], parent_page_id=parent, url=db.get("url", ""))
    path = Path(args.config)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(json.dumps(cfg, indent=2))
    path.chmod(0o600)
    print(f"saved {path}")
    return 0


# ----------------------------------------------------------------------------- main

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="backlog", description=__doc__.split("\n\n")[0])
    p.add_argument("--store", choices=("yaml", "notion"), help="override BACKLOG_STORE")
    p.add_argument("--yaml-path", default=DEFAULT_YAML, help=argparse.SUPPRESS)
    p.add_argument("--env-file", default=DEFAULT_ENV_FILE, help=argparse.SUPPRESS)
    p.add_argument("--config", default=CONFIG_PATH, help=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("where").set_defaults(func=cmd_where)
    a = sub.add_parser("add")
    a.add_argument("--if-absent", action="store_true", help="an existing id counts as success")
    a.set_defaults(func=cmd_add)
    ls = sub.add_parser("list")
    ls.add_argument("--json", action="store_true")
    ls.add_argument("--repo")
    ls.set_defaults(func=cmd_list)
    sh = sub.add_parser("show")
    sh.add_argument("id")
    sh.add_argument("--json", action="store_true")
    sh.set_defaults(func=cmd_show)
    st = sub.add_parser("set")
    st.add_argument("id")
    st.add_argument("--if-status")
    st.add_argument("--finished-ok", action="store_true",
                    help="change a Done/Dropped item (Notion only), for example to reopen it")
    st.set_defaults(func=cmd_set)
    ex = sub.add_parser("export")
    g = ex.add_mutually_exclusive_group(required=True)
    g.add_argument("--json", action="store_true")
    g.add_argument("--yaml-dir")
    ex.add_argument("--repo")
    ex.add_argument("--fields", default="")
    ex.add_argument("--merge-archive")
    ex.set_defaults(func=cmd_export)
    mg = sub.add_parser("migrate")
    mg.add_argument("--from", dest="source", required=True)
    mg.add_argument("--dry-run", action="store_true")
    mg.set_defaults(func=cmd_migrate)
    su = sub.add_parser("setup")
    su.add_argument("--parent", required=True, help="the Notion page that holds the database")
    su.add_argument("--title", default="Work")
    su.set_defaults(func=cmd_setup)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "setup":
            return args.func(args, None)
        store = open_store(args.store, backlog_path=args.yaml_path, env_file=args.env_file,
                           config_path=args.config)
        return args.func(args, store)
    except WriteRefused as e:
        print(f"backlog: {e}", file=sys.stderr)
        return 77
    except ValueError as e:
        print(f"backlog: {e}", file=sys.stderr)
        return 2
    except (StoreError, NotionError, KeyError) as e:
        print(f"backlog: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
