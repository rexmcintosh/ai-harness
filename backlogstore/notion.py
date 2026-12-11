"""A small Notion API client for the backlog database.

Pinned to Notion-Version 2022-06-28, the same contract as the Attain Prep work queue. It reads
its own scoped key from ~/.env (cron runs /bin/sh, which never loads ~/.env) and never prints
it. Requests are paced to stay under Notion's average of three per second.
"""
from __future__ import annotations

import os
import shlex
import time
from pathlib import Path

import requests

API = "https://api.notion.com/v1"
VERSION = "2022-06-28"
TOKEN_NAME = "NOTION_TOKEN_BACKLOG"
MIN_INTERVAL_S = 0.35


class NotionError(RuntimeError):
    pass


def read_env_value(env_file: str | os.PathLike, name: str) -> str:
    """One value from a dotenv file, or ''. Never logs the value."""
    try:
        lines = Path(env_file).read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    value = ""
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("export "):
            stripped = stripped[len("export "):].lstrip()
        if stripped.startswith(name + "="):
            parts = shlex.split(stripped.split("=", 1)[1], comments=True)
            value = parts[0] if parts else ""
    return value


def read_token(env_file: str | os.PathLike) -> str:
    token = read_env_value(env_file, TOKEN_NAME)
    if not token:
        raise NotionError(f"{TOKEN_NAME} is missing from {env_file}")
    return token


class Notion:
    def __init__(self, token: str, session=None, sleep=time.sleep, clock=time.monotonic):
        self.http = session or requests.Session()
        self.http.headers.update({"Authorization": "Bearer " + token, "Notion-Version": VERSION,
                                  "Content-Type": "application/json"})
        self._sleep, self._clock, self._last = sleep, clock, 0.0

    def _pace(self) -> None:
        wait = self._last + MIN_INTERVAL_S - self._clock()
        if wait > 0:
            self._sleep(wait)
        self._last = self._clock()

    def call(self, method: str, path: str, payload=None) -> dict:
        """429 always waits and retries; a 5xx is retried only for reads and queries, because
        a retried create could make a duplicate page (callers check by Item ID instead)."""
        # PATCH of page properties sets absolute values, so repeating it is harmless.
        idempotent = (method == "GET" or (method == "POST" and path.endswith("/query"))
                      or (method == "PATCH" and path.startswith("/pages/")))
        for attempt in range(5):
            self._pace()
            try:
                r = self.http.request(method, API + path, json=payload, timeout=(10, 60))
            except requests.RequestException as e:
                if idempotent and attempt < 4:
                    self._sleep(1 + attempt)
                    continue
                raise NotionError(f"Notion unreachable: {type(e).__name__}, {method} {path.split('?')[0]}") from None
            if r.status_code == 429 and attempt < 4:
                try:
                    delay = min(30.0, max(1.0, float(r.headers.get("Retry-After", "2"))))
                except ValueError:
                    delay = 2.0
                self._sleep(delay)
                continue
            if r.status_code >= 500 and idempotent and attempt < 4:
                self._sleep(1 + attempt)
                continue
            if not r.ok:
                detail = ""
                try:
                    detail = str(r.json().get("message", ""))[:300]
                except ValueError:
                    pass
                raise NotionError(f"Notion request failed: HTTP {r.status_code}, {method} {path.split('?')[0]}"
                                  + (f": {detail}" if detail else ""))
            return r.json()
        raise NotionError("Notion retries exhausted")

    def query(self, database_id: str, filter_: dict | None = None) -> list[dict]:
        """All matching pages, oldest first (stable order: migration created pages in file
        order, and new items are created at the end, as appends to the YAML file were)."""
        out, cursor, seen = [], None, set()
        while True:
            payload: dict = {"page_size": 100, "sorts": [{"timestamp": "created_time", "direction": "ascending"}]}
            if filter_:
                payload["filter"] = filter_
            if cursor:
                payload["start_cursor"] = cursor
            result = self.call("POST", f"/databases/{database_id}/query", payload)
            out.extend(result.get("results", []))
            if not result.get("has_more"):
                return out
            cursor = result.get("next_cursor")
            if not cursor or cursor in seen:
                raise NotionError("Notion pagination is incomplete")
            seen.add(cursor)

    def children(self, block_id: str) -> list[dict]:
        out, cursor, seen = [], None, set()
        while True:
            path = f"/blocks/{block_id}/children?page_size=100" + (f"&start_cursor={cursor}" if cursor else "")
            result = self.call("GET", path)
            out.extend(result.get("results", []))
            if not result.get("has_more"):
                return out
            cursor = result.get("next_cursor")
            if not cursor or cursor in seen:
                raise NotionError("Notion pagination is incomplete")
            seen.add(cursor)

    def append(self, block_id: str, blocks: list[dict]) -> None:
        """One request, so the blocks land together or not at all (Notion allows 100)."""
        if len(blocks) > 100:
            raise NotionError(f"{len(blocks)} blocks do not fit in one append (100 at most)")
        self.call("PATCH", f"/blocks/{block_id}/children", {"children": blocks})
