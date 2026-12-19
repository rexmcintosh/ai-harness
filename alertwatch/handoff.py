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

Files are found again by a key line (`alert-watch key: ...`), so a
later run on the same topic, or a replay after a crash, updates one file and never
files twice. The folder is never committed here: the Chief of Staff commits it.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import stat
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from . import asks
from .merge import denied

BRANCH_RE = re.compile(r"\balertwatch/[A-Za-z0-9._/-]*[A-Za-z0-9_-]")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
KEY_PREFIX = "<!-- alert-watch key: "
GIT_TIMEOUT_S = 30
PLAIN_MAX = 100
ISSUE_MAX_BYTES = 256 * 1024
UPDATE_START = b"\n<!-- alert-watch update -->\n"
UPDATE_END = b"\n<!-- alert-watch saved -->\n"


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


@dataclass(frozen=True)
class Issue:
    path: Path
    raw: bytes = field(repr=False)
    original: str = field(repr=False)
    key: str
    is_fix: bool
    repo: str
    branch: str
    sha: str
    run_id: str

    @property
    def topic(self) -> str:
        # A branch: key may contain an entire step. Never put that in the prompt.
        return self.key.removeprefix("topic:") if self.key.startswith("topic:") else ""


_MARKER = re.compile(r"^<!-- alert-watch key: ((?:topic|branch|ask):.+) -->[ \t]*$", re.M)
_STATUS = re.compile(r"^Status:[ \t]*(\w+)", re.M | re.I)
_REPO = re.compile(r"^Where: ([\w.-]{1,100}), branch ", re.M)
_REF = re.compile(r"^(?:- Branch: |- Newer fix: branch |Where: [\w.-]+, branch )"
                  r"([\w./-]{1,250}|\(the run named no branch\)) at "
                  r"([0-9a-f]{7,40}|\(no commit found\))(?= |$)", re.M)
_RUN = re.compile(r"^- Run record: ~/\.local/state/alert-watch/runs/([\w-]{1,100})\.json$", re.M)


@contextlib.contextmanager
def _opened(path: Path, *, append: bool = False):
    """Keep the same descriptor for a read and any subsequent append."""
    flags = (os.O_RDWR | os.O_APPEND) if append else os.O_RDONLY
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if append:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def _read(fd: int) -> bytes:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > ISSUE_MAX_BYTES:
        raise OSError("not a single regular issue within the size limit")
    os.lseek(fd, 0, os.SEEK_SET)
    raw = os.read(fd, info.st_size + 1)
    if len(raw) != info.st_size:
        raise OSError("issue changed while reading")
    return raw


def _committed(raw: bytes) -> bytes:
    """Ignore an interrupted append, even one cut in the middle of a UTF-8 character."""
    start = raw.rfind(UPDATE_START)
    if start >= 0 and UPDATE_END not in raw[start:]:
        return raw[:start]
    # A short write may have stopped inside the opening comment itself.
    for n in range(len(UPDATE_START) - 1, 1, -1):
        if raw.endswith(UPDATE_START[:n]):
            return raw[:-n]
    return raw


def _issues(folder: Path, *, archived: bool = False, unreadable: list[Path] | None = None) -> Iterator[Issue]:
    """Read the dispatcher key even if the owner renamed the Markdown file."""
    if unreadable is None:
        unreadable = []
    try:
        paths = sorted((p for p in folder.iterdir()
                        if p.suffix == ".md" and not p.name.startswith(".tmp-")), reverse=True)
    except OSError:
        unreadable.append(folder)
        return
    for p in paths:
        try:
            with _opened(p) as fd:
                raw = _read(fd)
            # The key is ASCII. Unrelated notes need not use our encoding.
            if KEY_PREFIX.encode() not in raw and not p.match("????-??-??-alertwatch-*.md"):
                continue
            text = _committed(raw).decode("utf-8").replace("\r\n", "\n")
        except (OSError, UnicodeError):
            unreadable.append(p)
            continue
        status = _STATUS.search(text)
        if status and not archived and status[1].casefold() in ("done", "shelved"):
            continue
        keys = _MARKER.findall(text)
        if len(keys) != 1 or not status:
            unreadable.append(p)
            continue
        repo = _REPO.search(text)
        # A damaged update must never pair an earlier branch with a newer run.
        latest = text.rfind("\n- Newer fix:") + 1
        ref = _REF.match(text, latest) if latest else _REF.search(text)
        if not ref and (latest or not re.search(r"^Where: alert-watch ask ", text, re.M)):
            unreadable.append(p)
            continue
        branch, sha = ref.groups() if ref else ("", "")
        run = _RUN.search(text, latest)
        yield Issue(p, raw, text, keys[0], bool(ref), repo[1] if repo else "",
                    "" if branch.startswith("(") else branch,
                    sha if SHA_RE.fullmatch(sha) else "", run[1] if run else "")


def _topic_words(topic: str) -> str:
    """Allow punctuation and a leading or trailing 'fix', preserving order and numbers."""
    words = re.sub(r"[\W_]+", " ", asks._topic_key(topic)).strip()
    return re.sub(r"^fix (?:for )?(?:the )?", "", words).removesuffix(" fix")


def listing(cfg, reports=(), *, limit: int | None = None) -> str:
    """Same read-only view for the short prompt and the full pre-branch lookup."""
    unreadable = []
    texts = [f" {_topic_words(text)} " for text in reports]
    rows = []
    for i in _issues(Path(cfg.issues_dir), unreadable=unreadable):
        if not i.is_fix:
            continue
        topic = _topic_words(i.topic)
        mentioned = bool(topic) and any(f" {topic} " in text for text in texts)
        row = {"topic": asks._clean(i.topic, 160), "repo": i.repo,
               "branch": i.branch, "sha": i.sha, "issue": str(i.path), "run_ref": i.run_id}
        if _committed(i.raw) != i.raw:
            row["update_pending"] = True
        rows.append((mentioned, json.dumps(row)))
    rows.sort(key=lambda pair: pair[0], reverse=True)
    lines = [row for _, row in rows[:limit]]
    if limit is not None and len(rows) > limit:
        lines.append(f"({len(rows) - limit} more open fixes. Check python3 -m alertwatch.handoff before new work.)")
    if unreadable:
        shown = unreadable[:3] if limit is not None else unreadable
        lines.append(f"(The list is incomplete. {len(unreadable)} unreadable path(s) including "
                     f"{json.dumps([str(p) for p in shown])}.)")
        if len(unreadable) > len(shown):
            lines.append("(More unreadable paths in python3 -m alertwatch.handoff.)")
    return "\n".join(lines).replace("<", "\\u003c").replace(">", "\\u003e") or "(none)"


def _find(folder: Path, key: str, fix: dict | None) -> Issue | None:
    unreadable = []
    repo = (fix or {}).get("repo") or ""
    topic = _topic_words(fix.get("topic") or "") if fix else ""
    matches = []
    for i in _issues(folder, unreadable=unreadable):
        if i.key != key and not (topic and _topic_words(i.topic) == topic):
            continue
        if fix and (not i.is_fix or (repo and i.repo and i.repo != repo)):
            continue
        if fix and not (repo and i.repo):
            # Missing information cannot prove either identity or independence.
            if repo != i.repo or i.key != key or i.branch != fix.get("branch"):
                raise OSError("handoff repository needs clarification")
        matches.append(i)
    if unreadable:
        # The dispatcher and the expired-ask reminder both retry OSErrors.
        raise OSError("incomplete handoff scan")
    if len(matches) > 1:
        raise OSError("ambiguous open handoff")
    return matches[0] if matches else None


def _write(path: Path, text: str, original: bytes) -> None:
    # Editors outside our lock can change an issue at any time. Never
    # replace their text. Append one update and check for a concurrent move.
    update = UPDATE_START + text.encode("utf-8") + UPDATE_END
    with _opened(path, append=True) as fd:
        current = _read(fd)
        info = os.fstat(fd)
        # Only finish our own interrupted bytes. Never truncate another editor's work.
        partial = current[len(_committed(current)):]
        if current != original or not update.startswith(partial):
            raise OSError("issue changed or another update is pending")
        data = memoryview(update)[len(partial):]
        expected = current + bytes(data)
        if len(expected) > ISSUE_MAX_BYTES:
            raise OSError("issue changed or too large to update")
        while data:
            written = os.write(fd, data)
            if not written:
                raise OSError("incomplete issue update")
            data = data[written:]
        os.fsync(fd)
        if _read(fd) != expected or not os.path.samestat(info, path.lstat()):
            raise OSError("issue changed while filing")


def _publish(path: Path, text: str, key: str, fix: dict | None) -> Issue | None:
    """Return a handoff that appeared while preparing the file, or publish a new one."""
    # Publish a complete file exclusively, with no second link after a crash.
    # The Linux dispatcher already requires procfs. Use the inbox filesystem
    # and normal umask. Unsupported filesystems leave the handoff queued.
    content = text.encode("utf-8")
    if len(content) > ISSUE_MAX_BYTES:
        raise OSError("issue too large to file")
    if not hasattr(os, "O_TMPFILE"):
        raise OSError("unnamed temporary files are unavailable")
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fd = os.open(".", os.O_TMPFILE | os.O_WRONLY, 0o666, dir_fd=directory)
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fd)
            # WorkOS editors do not hold the dispatcher's lock. Reuse an
            # issue that returned from the archive while we prepared ours.
            existing = _find(path.parent, key, fix)
            if existing is not None:
                return existing
            if not os.path.samestat(os.fstat(directory), path.parent.stat()):
                raise OSError("issue directory moved during filing")
            os.link(f"/proc/self/fd/{fd}", path.name, dst_dir_fd=directory, follow_symlinks=True)
            os.fsync(directory)
            # A different name can appear during link itself. Queue conflicts
            # and leave both files intact for the inbox owner.
            saved = _find(path.parent, key, fix)
            if (saved is None or saved.path != path or saved.raw != content
                    or not os.path.samestat(os.fstat(fd), path.lstat())):
                raise OSError("issue changed during publication")
            return None
    finally:
        os.close(directory)


@contextlib.contextmanager
def _locked(cfg):
    """The dispatcher (handoffs) and telegram_in (expired asks) both file issues: one
    at a time, so two writers never file the same key twice."""
    state = Path(cfg.state_dir)
    state.mkdir(parents=True, exist_ok=True)
    with open(state / "issues.lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def _file(cfg, key: str, slug: str, now: float, fingerprint: str, body, update, *, fix=None) -> tuple[Path, bool]:
    """Write a new issue, or add `update` to the open one with the same key. Returns
    (its path, True when it is new). Nothing changes when the file already holds
    `fingerprint` (a replay)."""
    with _locked(cfg):
        return _file_locked(cfg, key, slug, now, fingerprint, body, update, fix)


def _file_locked(cfg, key, slug, now, fingerprint, body, update, fix) -> tuple[Path, bool]:
    folder = Path(cfg.issues_dir)
    found = _find(folder, key, fix)
    if found is None:
        earlier = next((i.path for i in _issues(folder / "decided", archived=True) if i.key == key), None)
        name = f"{_day(now)}-alertwatch-{slug}"
        path, n = folder / f"{name}.md", 2
        while path.exists():
            path, n = folder / f"{name}-{n}.md", n + 1
        text = f"{body(earlier.name if earlier else '')}\n\n{KEY_PREFIX}{key} -->\n"
        found = _publish(path, text, key, fix)
        if found is None:
            return path, True
    if fingerprint not in found.original:
        _write(found.path, update(), found.raw)
    return found.path, False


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
            f"## Update (alert-watch run {run_id})",
            f"- Newer fix: branch {branch} at {sha}",
            f"- Step: {h['step']}",
            f"- Tests: {tests}",
            f"- Run record: {record}",
        ])

    key = _key(h.get("topic") or "", f"branch:{h.get('branch') or h['step']}")
    return _file(cfg, key, _slug(h.get("about") or h.get("branch") or "fix"), now, fingerprint,
                 body, update, fix=h)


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
        return "\n".join([f"## Update: {fingerprint}", *lines])

    key = _key(ask.get("topic") or asks._topic_key(ask.get("about")), f"ask:{aid}")
    return _file(cfg, key, _slug(ask.get("about") or aid), now, fingerprint, body, update)


if __name__ == "__main__":
    from .config import load_config
    print(listing(load_config()))
