"""Backlog item (the dict the YAML schema and backlog-run use) <-> Notion page.

Rule: nothing is ever dropped. A key with a column whose value fits the column goes there.
Long text goes in the page body under a fixed heading, in code blocks, so whitespace survives.
Every other key (or a value that does not fit its column) goes, as YAML, in the body section
"Other fields". `item_from_page` gives the same dict back; `canon` defines "the same".
"""
from __future__ import annotations

import re
from datetime import date, datetime, timezone

import yaml

TITLE = "Task"
TEXT_LIMIT = 1900            # one property value; Notion allows 2000 per text piece
PIECE = 2000                 # Notion's limit per rich-text piece
PIECES_PER_BLOCK = 100       # Notion's limit per rich-text array

# Code status (unchanged in backlog-run and the feedback reconcile) <-> Notion Status label.
STATUS_TO_NOTION = {
    "draft": "Draft", "open": "Ready", "in-progress": "Working", "held": "Needs your input",
    "in_review": "In review", "done": "Done", "dropped": "Dropped",
}
NOTION_TO_STATUS = {v: k for k, v in STATUS_TO_NOTION.items()}
FINISHED = ("done", "dropped")
KINDS = ("Task", "Project")
MODES = ("Investigate", "Build", "Prepare session")
AREAS = ("Aris Management", "Day job (Cordis)", "Books", "That Made Me", "Swim", "Attain Prep",
         "Ultimate Portugal", "Harness", "Kids", "Kelly", "House (Santo Amaro)", "Health and fitness",
         "Money and tax", "Travel")

# (item key, Notion property, kind). Order is the column order in setup.
COLUMNS = [
    ("id", "Item ID", "text"),
    ("kind", "Kind", "select"),
    ("status", "Status", "status"),
    ("repo", "Repository", "select"),
    ("area", "Area", "select"),
    ("created", "Created", "date"),
    ("source", "Source", "text"),
    ("not_before", "Not before", "date"),
    ("gate_ok", "Gate OK", "checkbox"),
    ("mode", "Mode", "select"),
    ("done_when", "Done when", "text"),
    ("checks", "Checks", "text"),
    ("branch", "Branch", "text"),
    ("session", "Session", "text"),
    ("worked_at", "Started", "datetime"),
    ("worked", "Worked", "date"),
    ("merged", "Merged", "date"),
    ("dropped", "Dropped on", "date"),
    ("finished", "Finished", "date"),
    ("readiness", "Readiness", "text"),
    ("note", "Result", "note"),
    ("review_rounds", "Review rounds", "int"),
    ("reviewed_sha", "Reviewed SHA", "text"),
    ("merge_commit", "Merge commit", "text"),
    ("cost_usd", "Cost USD", "number"),
    ("run_id", "Run ID", "text"),
    ("resume", "Resume", "text"),
]
PART_OF = "Part of"          # self relation, Notion-only; never in the item dict
SPILLED = "Other fields"     # text column: names of the keys kept in the body's "Other fields"
BODY_KEYS = ("prompt", "council", "follow_ups", "progress")
COLUMN_BY_KEY = {k: (p, kind) for k, p, kind in COLUMNS}

# Body sections: item key -> heading. `note` lands here only when longer than TEXT_LIMIT.
BODY = [("prompt", "Prompt"), ("council", "Review"), ("follow_ups", "Follow-ups"),
        ("progress", "Progress"), ("note", "Note"), ("_extra", "Other fields")]
BODY_TITLES = {title: key for key, title in BODY}
NOTE_MOVED = "\n(full note in the page body, section Note)"

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


# ----------------------------------------------------------------------------- values

def _is_text(v) -> bool:
    return isinstance(v, str) and v != "" and len(v) <= TEXT_LIMIT


def _as_date(v) -> date | None:
    if isinstance(v, datetime):
        return None
    if isinstance(v, date):
        return v
    if isinstance(v, str) and DATE_RE.match(v):
        try:
            return date.fromisoformat(v)
        except ValueError:
            return None
    return None


def fits(key: str, value) -> bool:
    """Can this value live in its column without changing?"""
    _, kind = COLUMN_BY_KEY[key]
    if kind == "text":
        return _is_text(value)
    if kind == "note":
        return isinstance(value, str) and value != ""
    if kind == "select":
        return isinstance(value, str) and value != "" and "," not in value and len(value) <= 100
    if kind == "status":
        return value in STATUS_TO_NOTION
    if kind == "date":
        return _as_date(value) is not None
    if kind == "datetime":
        return isinstance(value, str) and bool(DATETIME_RE.match(value))
    if kind == "checkbox":
        return value is True
    if kind == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return False


def rich(text: str) -> list[dict]:
    return [{"type": "text", "text": {"content": text[i:i + PIECE]}} for i in range(0, len(text), PIECE)]


def plain(rich_text: list[dict]) -> str:
    return "".join(x.get("plain_text", x.get("text", {}).get("content", "")) for x in rich_text or [])


def _prop_value(key: str, value) -> dict:
    """The Notion property payload for one column. `value` None clears the column."""
    _, kind = COLUMN_BY_KEY[key]
    if kind in ("text", "note"):
        if value is None:
            return {"rich_text": []}
        if kind == "note" and len(value) > TEXT_LIMIT:
            value = value[:TEXT_LIMIT - len(NOTE_MOVED)] + NOTE_MOVED
        return {"rich_text": rich(value)}
    if kind in ("select", "status"):
        if value is None:
            return {"select": None}
        return {"select": {"name": STATUS_TO_NOTION[value] if kind == "status" else value}}
    if kind == "date":
        return {"date": None if value is None else {"start": _as_date(value).isoformat()}}
    if kind == "datetime":
        return {"date": None if value is None else {"start": value.replace("Z", "+00:00")}}
    if kind == "checkbox":
        return {"checkbox": bool(value)}
    if kind in ("int", "number"):
        return {"number": value}
    raise ValueError(kind)


def _read_prop(key: str, prop: dict):
    """The item value for one column, or None when empty."""
    _, kind = COLUMN_BY_KEY[key]
    if kind in ("text", "note"):
        text = plain(prop.get("rich_text", []))
        return text or None
    if kind in ("select", "status"):
        sel = prop.get("select") or {}
        name = sel.get("name")
        if not name:
            return None
        return NOTION_TO_STATUS.get(name, name) if kind == "status" else name
    if kind == "date":
        start = (prop.get("date") or {}).get("start")
        return date.fromisoformat(start[:10]) if start else None
    if kind == "datetime":
        start = (prop.get("date") or {}).get("start")
        if not start:
            return None
        dt = datetime.fromisoformat(start.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if kind == "checkbox":
        return True if prop.get("checkbox") else None
    if kind == "int":
        n = prop.get("number")
        return None if n is None else int(n)
    if kind == "number":
        return prop.get("number")
    raise ValueError(kind)


# ----------------------------------------------------------------------------- split

def split(item: dict) -> tuple[dict, dict, dict]:
    """item -> (columns {key: value}, body {key: text}, extra {key: value})."""
    cols, body, extra = {}, {}, {}
    for key, value in item.items():
        if key == "title":
            continue
        if key in ("prompt", "council", "progress"):
            if isinstance(value, str) and value != "":
                body[key] = value
            else:
                extra[key] = value
            continue
        if key == "follow_ups":
            if isinstance(value, list) and value and all(isinstance(x, str) for x in value):
                body[key] = yaml.safe_dump(value, allow_unicode=True, sort_keys=False, width=100)
            else:
                extra[key] = value
            continue
        if key in COLUMN_BY_KEY and fits(key, value):
            cols[key] = value
            if key == "note" and len(value) > TEXT_LIMIT:
                body["note"] = value
            continue
        extra[key] = value
    if extra:
        body["_extra"] = yaml.safe_dump(extra, allow_unicode=True, sort_keys=False, width=100)
    return cols, body, extra




def properties(item: dict, *, all_columns: bool = True) -> dict:
    """Full property payload for a new page (every column, empty ones cleared)."""
    cols, _, _ = split(item)
    if "kind" not in cols:
        cols["kind"] = "Task"
    props = {TITLE: {"title": rich(item.get("title") or "")}}
    for key, (name, _) in COLUMN_BY_KEY.items():
        if key in cols:
            props[name] = _prop_value(key, cols[key])
        elif all_columns:
            props[name] = _prop_value(key, None)
    props[SPILLED] = {"rich_text": rich(spilled_names(item))}
    return props


def spilled_names(item: dict) -> str:
    """Comma list of the keys that live only in the body's "Other fields" section."""
    _, _, extra = split(item)
    return ", ".join(sorted(str(k) for k in extra))[:TEXT_LIMIT]


def changed_properties(before: dict, after: dict) -> dict:
    """Only the columns whose stored value differs."""
    b_cols, _, _ = split(before)
    a_cols, _, _ = split(after)
    b_cols.setdefault("kind", "Task")
    a_cols.setdefault("kind", "Task")
    out = {}
    if (before.get("title") or "") != (after.get("title") or ""):
        out[TITLE] = {"title": rich(after.get("title") or "")}
    if spilled_names(before) != spilled_names(after):
        out[SPILLED] = {"rich_text": rich(spilled_names(after))}
    for key, (name, _) in COLUMN_BY_KEY.items():
        bv, av = b_cols.get(key), a_cols.get(key)
        if canon(bv) != canon(av):
            out[name] = _prop_value(key, av)
    return out


# ----------------------------------------------------------------------------- body

def _code_blocks(text: str) -> list[dict]:
    pieces = rich(text) or [{"type": "text", "text": {"content": ""}}]
    blocks = []
    for i in range(0, len(pieces), PIECES_PER_BLOCK):
        blocks.append({"object": "block", "type": "code",
                       "code": {"rich_text": pieces[i:i + PIECES_PER_BLOCK], "language": "plain text"}})
    return blocks


def body_blocks(item: dict) -> list[dict]:
    _, body, _ = split(item)
    blocks = []
    for key, title in BODY:
        if key in body:
            blocks.append({"object": "block", "type": "heading_3", "heading_3": {"rich_text": rich(title)}})
            blocks.extend(_code_blocks(body[key]))
    return blocks


HEADINGS = ("heading_1", "heading_2", "heading_3")


def _section_title(b: dict) -> str | None:
    t = b.get("type")
    return plain(b[t].get("rich_text", [])) if t in HEADINGS else None


def owned_block_ids(blocks: list[dict]) -> list[str]:
    """Blocks this module wrote: our headings and the code blocks under them, up to the next
    heading (an owner's paragraph in between is skipped and kept)."""
    ids, inside = [], False
    for b in blocks:
        title = _section_title(b)
        if title is not None:
            inside = b.get("type") == "heading_3" and title in BODY_TITLES
            if inside:
                ids.append(b["id"])
        elif b.get("type") == "code" and inside:
            ids.append(b["id"])
    return ids


def has_duplicate_sections(blocks: list[dict]) -> bool:
    titles = [_section_title(b) for b in blocks if b.get("type") == "heading_3"]
    titles = [t for t in titles if t in BODY_TITLES]
    return len(titles) != len(set(titles))


def read_body(blocks: list[dict]) -> dict:
    """Section text by key. A later copy of a section replaces an earlier one; an empty
    section is a removal marker (the key is absent)."""
    out, current = {}, None
    for b in blocks:
        title = _section_title(b)
        if title is not None:
            current = BODY_TITLES.get(title) if b.get("type") == "heading_3" else None
            if current:
                out[current] = ""
            continue
        if b.get("type") == "code" and current:
            out[current] += plain(b["code"].get("rich_text", []))
    return {k: v for k, v in out.items() if v != ""}


def removal_blocks(keys) -> list[dict]:
    """An empty copy of each removed section: it masks the old text until cleanup."""
    blocks = []
    for key, title in BODY:
        if key in keys:
            blocks.append({"object": "block", "type": "heading_3", "heading_3": {"rich_text": rich(title)}})
            blocks.append({"object": "block", "type": "code",
                           "code": {"rich_text": [{"type": "text", "text": {"content": ""}}], "language": "plain text"}})
    return blocks


# ----------------------------------------------------------------------------- page -> item

def item_from_page(page: dict, body_blocks_: list[dict] | None = None) -> dict:
    """Notion page (+ optional body blocks) -> backlog item dict, in schema key order."""
    props = page.get("properties", {})
    item: dict = {}
    cols = {}
    for key, (name, _) in COLUMN_BY_KEY.items():
        if name in props:
            v = _read_prop(key, props[name])
            if v is not None:
                cols[key] = v
    body = read_body(body_blocks_) if body_blocks_ is not None else {}
    extra = {}
    if body.get("_extra"):
        loaded = yaml.safe_load(body["_extra"])
        if isinstance(loaded, dict):
            extra = loaded
    # Schema order first, so a YAML export reads like the old file.
    item["id"] = cols.pop("id", None) or extra.pop("id", None)
    item["title"] = plain((props.get(TITLE) or {}).get("title", []))
    for key in ("repo", "status", "created"):
        if key in cols:
            item[key] = cols.pop(key)
    if "prompt" in body:
        item["prompt"] = body["prompt"]
    kind = cols.pop("kind", "Task")
    if kind != "Task":
        item["kind"] = kind
    note_full = body.get("note")
    for key, value in cols.items():
        if key == "note" and note_full:
            value = note_full
        item[key] = value
    if "council" in body:
        item["council"] = body["council"]
    if "follow_ups" in body:
        item["follow_ups"] = yaml.safe_load(body["follow_ups"])
    if "progress" in body:
        item["progress"] = body["progress"]
    for key, value in extra.items():
        item[key] = value
    item["_page_id"] = page.get("id")
    item["_url"] = page.get("url")
    spilled = plain((props.get(SPILLED) or {}).get("rich_text", []))
    item["_spilled"] = [s.strip() for s in spilled.split(",") if s.strip()]
    return item


def body_needed_for(item: dict, fields: list[str] | None) -> bool:
    """Does this item (read without its body) need its body to give these fields fully?"""
    if not fields:
        return True
    note = item.get("note")
    if "note" in fields and isinstance(note, str) and note.endswith(NOTE_MOVED):
        return True
    wanted = set(fields)
    return bool(wanted & set(BODY_KEYS)) or bool(wanted & set(item.get("_spilled") or []))


def public(item: dict) -> dict:
    """The item without the store's own bookkeeping keys."""
    return {k: v for k, v in item.items() if not k.startswith("_")}


def canon(obj):
    """Equality used by migration checks and change detection: dates and ISO date strings
    are the same value, multi-line text ignores trailing spaces per line (backlog-run's own
    YAML writer trims them), and UTC stamps (`worked_at`) compare to the minute, because
    a Notion date column keeps minutes only (seen live 2026-12-13)."""
    if isinstance(obj, dict):
        return {k: canon(v) for k, v in obj.items() if not str(k).startswith("_")}
    if isinstance(obj, list):
        return [canon(v) for v in obj]
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, date):
        return obj.isoformat()
    if isinstance(obj, str) and DATETIME_RE.match(obj):
        return obj[:16] + ":00Z"
    if isinstance(obj, str) and "\n" in obj:
        return "\n".join(ln.rstrip() for ln in obj.split("\n"))
    return obj
