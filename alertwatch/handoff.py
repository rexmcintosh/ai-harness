"""Work only a Claude session can finish goes to the Chief of Staff, not to Rex's phone.

A fix whose merge touches a denied path (config.toml `denied_paths`) can never go
live from a run, so Rex's "yes" from Telegram cannot do it. Until 2026-12-06 such a
fix still became a phone ask: Rex said yes, the run refused, the ask was reminded for
two days and expired with the fix still on a branch (A4, A5). Now the dispatcher
takes such items out of `needs_rex` and files one issue per topic in the Chief of
Staff issues folder (config `issues_dir`; template in that folder's README.md).
An ask that closes with no answer is filed the same way.

The decision comes from the branch's diff, never from the step's words: every
alert-watch branch is named `alertwatch/...`, so the words alone prove nothing. A
run may also mark an item `"session": true` itself. When a step names an
alert-watch branch that cannot be checked (no repository named, the branch is
gone, git failed), it is a handoff too: a phone ask Rex's yes may not be able to
do is the loop this module ends.

Files are found again by a key line at their end (`alert-watch key: ...`), so a
later run on the same topic, or a replay after a crash, updates one file and never
files twice. The folder is never committed here: the Chief of Staff commits it.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import os
import re
import subprocess
from pathlib import Path

from . import asks
from .merge import denied

BRANCH_RE = re.compile(r"\balertwatch/[A-Za-z0-9._/-]*[A-Za-z0-9_-]")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
KEY_PREFIX = "<!-- alert-watch key: "
GIT_TIMEOUT_S = 30
PLAIN_MAX = 100


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, timeout=GIT_TIMEOUT_S).stdout


def _repo_name(cfg, item: dict, step: str) -> str:
    named = str(item.get("repo") or "")
    if named in cfg.repos:
        return named
    return next((r for r in cfg.repos if re.search(rf"(?<![\w-]){re.escape(r)}(?![\w-])", step)), "")


def _branch(item: dict, step: str) -> str:
    named = str(item.get("branch") or "")
    if named:
        return named
    m = BRANCH_RE.search(step)
    return m.group(0) if m else ""


def inspect(cfg, item) -> dict | None:
    """The handoff for one needs_rex item, or None when it stays a phone ask."""
    if isinstance(item, str):
        item = {"step": item}           # an old plain line: its branch is checked too
    if not isinstance(item, dict):
        return None
    norm = asks.normalize(item)
    if not norm:
        return None
    step, about = norm
    repo, branch = _repo_name(cfg, item, step), _branch(item, step)
    sha = str(item.get("sha") or "").lower()
    sha = sha if SHA_RE.match(sha) else ""
    bad: list[str] = []
    unchecked = ""
    # Both the branch and the SHA the run named are checked: a wrong SHA must never
    # make a denied-path branch look clean.
    refs = list(dict.fromkeys(r for r in (branch, sha) if r))
    if refs and (not repo or any(r.startswith("-") for r in refs)):
        unchecked = "the step names no repository alert-watch may change" if not repo else "bad branch name"
    elif refs:
        path = Path(cfg.projects_dir) / repo
        try:
            files: set[str] = set()
            for ref in refs:
                files |= {f for f in _git(path, "diff", "--name-only", "--no-renames", "-z",
                                          f"origin/main...{ref}", "--").split("\0") if f}
            bad = denied(sorted(files), tuple(cfg.denied_paths))
            sha = _git(path, "rev-parse", "--verify", "--quiet", f"{refs[0]}^{{commit}}").strip() or sha
        except subprocess.CalledProcessError as exc:
            unchecked = f"git could not read the branch: {' '.join(str(exc.stderr or '').split())[:200]}"
        except (OSError, subprocess.SubprocessError) as exc:
            unchecked = f"git could not read the branch ({type(exc).__name__})"
    if not bad and not unchecked and item.get("session") is not True:
        return None
    return {"ask": str(item.get("ask") or ""), "step": step, "about": about,
            "topic": asks._topic_key(item.get("about")), "repo": repo, "branch": branch,
            "sha": sha, "denied": bad, "unchecked": unchecked,
            "tests": " ".join(str(item.get("tests") or "").split())[:300]}


def split(cfg, items: list) -> tuple[list, list[dict]]:
    """(the items that stay phone asks, the handoffs for a Claude session)."""
    phone, handed = [], []
    for item in items or []:
        h = inspect(cfg, item)
        if h is None:
            phone.append(item)
        else:
            handed.append(h)
    return phone, handed


def plain(h: dict) -> str:
    """The handoff in Rex's words: the run's plain line, or a stand-in when it is
    missing, too long or looks like code."""
    text = " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", str(h.get("ask") or "")).split()).rstrip(".")
    if not text or len(text) > PLAIN_MAX or asks._CODE_RE.search(text):
        about = str(h.get("about") or "").strip()
        text = f"the {about} fix" if about and not asks._CODE_RE.search(about) else "a fix"
    return text


def rex_line(new: list[dict]) -> str | None:
    """The one line Rex gets for the handoffs a run filed for the first time."""
    if not new:
        return None
    if len(new) == 1:
        return f"Sent to the Chief of Staff for a session: {plain(new[0])}."
    return f"Sent {len(new)} fixes to the Chief of Staff for a session."


# --- the issue files -----------------------------------------------------------------------

def _key(topic: str, fallback: str) -> str:
    return f"topic:{topic}" if topic else fallback


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-")
    return s[:50].rstrip("-") or "item"


def _day(now: float) -> str:
    return dt.datetime.fromtimestamp(now, asks.TZ).strftime("%Y-%m-%d")


def _find(folder: Path, key: str) -> Path | None:
    marker = f"{KEY_PREFIX}{key} -->"
    try:
        paths = sorted(folder.glob("*.md"))
    except OSError:
        return None
    for p in paths:
        try:
            if marker in p.read_text(encoding="utf-8"):
                return p
        except OSError:
            continue
    return None


def _write(path: Path, text: str) -> None:
    tmp = path.with_name(f".tmp-{path.name}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


@contextlib.contextmanager
def _locked(cfg):
    """The dispatcher (handoffs) and telegram_in (expired asks) both file issues: one
    at a time, so two writers never file the same key twice."""
    state = Path(cfg.state_dir)
    state.mkdir(parents=True, exist_ok=True)
    with open(state / "issues.lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def _file(cfg, key: str, slug: str, now: float, fingerprint: str, body, update) -> tuple[Path, bool]:
    """Write a new issue, or add `update` to the open one with the same key. Returns
    (its path, True when it is new). Nothing changes when the file already holds
    `fingerprint` (a replay)."""
    with _locked(cfg):
        return _file_locked(cfg, key, slug, now, fingerprint, body, update)


def _file_locked(cfg, key, slug, now, fingerprint, body, update) -> tuple[Path, bool]:
    folder = Path(cfg.issues_dir)
    folder.mkdir(parents=True, exist_ok=True)
    found = _find(folder, key)
    if found is not None:
        text = found.read_text(encoding="utf-8")
        if fingerprint in text:
            return found, False
        marker = f"{KEY_PREFIX}{key} -->"
        head = text.replace(marker, "").rstrip()
        _write(found, f"{head}\n\n{update()}\n\n{marker}\n")
        return found, False
    earlier = _find(folder / "decided", key)
    name = f"{_day(now)}-alertwatch-{slug}"
    path, n = folder / f"{name}.md", 2
    while path.exists():
        path, n = folder / f"{name}-{n}.md", n + 1
    _write(path, f"{body(earlier.name if earlier else '')}\n\n{KEY_PREFIX}{key} -->\n")
    return path, True


def file(cfg, h: dict, run_id: str, now: float) -> tuple[Path, bool]:
    """File (or update) the issue for a handoff. Returns (path, new)."""
    where = h.get("repo") or "a repository"
    branch = h.get("branch") or "(the run named no branch)"
    sha = h.get("sha") or "(no commit found)"
    tests = h.get("tests") or "the run did not say; see its run record"
    bad = ", ".join(h.get("denied") or []) or (
        f"code alert-watch could not check ({h['unchecked']})" if h.get("unchecked")
        else "a path the run marked as session only")
    record = f"~/.local/state/alert-watch/runs/{run_id}.json"
    fingerprint = f"at {sha}" if h.get("sha") else f"Step: {h['step']}"

    def body(earlier: str) -> str:
        return "\n".join([
            f"# alert-watch fix waits for a Claude session: {plain(h)}",
            "",
            "Status: new",
            f"Found: {_day(now)} by alert-watch run {run_id}, while handling a Telegram report",
            f"Where: {where}, branch {branch} at {sha}",
            "",
            "## What is wrong",
            f"alert-watch made a fix ({h.get('about') or 'no topic'}), but it touches {bad}. "
            "alert-watch may not merge a denied path, so a yes from Telegram cannot put it live.",
            "",
            "## Evidence",
            f"- Step: {h['step']}",
            f"- Branch: {branch} at {sha} (a local branch in ~/projects/{h.get('repo') or '<repo>'})",
            f"- Tests: {tests}",
            f"- Run record: {record}",
            *([f"- Earlier issue on this topic: decided/{earlier}"] if earlier else []),
            "",
            "## Suggested fix",
            "In a Claude session: review the branch, run the full suite and the council review, "
            "then post a Merge recommendation. Merge only on Rex's go.",
            "",
            "## If we leave it",
            "The problem the fix was made for keeps happening, and alert-watch keeps reporting it.",
        ])

    def update() -> str:
        return "\n".join([
            f"## Update {_day(now)} (alert-watch run {run_id})",
            f"- Newer fix: branch {branch} at {sha}",
            f"- Step: {h['step']}",
            f"- Tests: {tests}",
            f"- Run record: {record}",
        ])

    key = _key(h.get("topic") or "", f"branch:{h.get('branch') or h['step']}")
    return _file(cfg, key, _slug(h.get("about") or h.get("branch") or "fix"), now, fingerprint, body, update)


def file_expired(cfg, ask: dict, now: float) -> tuple[Path, bool]:
    """File (or update) the issue for an ask that closed with no answer."""
    aid = ask["id"]
    created = float(ask.get("created_at") or now)
    fingerprint = f"ask {aid} closed with no answer"
    lines = [f"- Ask: {asks.line(ask)}",
             f"- Step: {ask.get('step')}",
             f"- Asked: {_day(created)} by alert-watch run {ask.get('run_id')}; "
             f"reminded {int(ask.get('reminders') or 0)} time(s)",
             f"- State: ~/.local/state/alert-watch/asks.json"]

    def body(earlier: str) -> str:
        return "\n".join([
            f"# alert-watch {fingerprint}: {asks.say(ask)}",
            "",
            "Status: new",
            f"Found: {_day(now)} by alert-watch, when ask {aid} reached its age limit",
            f"Where: alert-watch ask {aid} ({ask.get('about') or 'no topic'})",
            "",
            "## What is wrong",
            f"Rex did not answer {aid}, so it closed. Its step was never done.",
            "",
            "## Evidence",
            *lines,
            *([f"- Earlier issue on this topic: decided/{earlier}"] if earlier else []),
            "",
            "## Suggested fix",
            "Check whether the step is still needed. If it is, do it in a session or ask Rex once.",
            "",
            "## If we leave it",
            "The problem behind the ask may still be there, and nobody is on it.",
        ])

    def update() -> str:
        return "\n".join([f"## Update {_day(now)}: {fingerprint}", *lines])

    key = _key(ask.get("topic") or asks._topic_key(ask.get("about")), f"ask:{aid}")
    return _file(cfg, key, _slug(ask.get("about") or aid), now, fingerprint, body, update)
