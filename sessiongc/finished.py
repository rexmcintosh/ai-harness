"""Local evidence for a human review of finished T3 worktrees. No apply mode."""
from collections import defaultdict
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import stat
import subprocess

PREFIX = "orchestration_v2_projection_"
GRACE = timedelta(hours=48)
SCAN_SECONDS = 120
ETC = Path("/etc")
VENDOR_DIRS = (Path("/usr/lib/systemd/system"), Path("/usr/lib/systemd/user"))
UNIT_TYPES = (".service", ".timer", ".path")
GIT_BUSY = ("locked", "index.lock", "HEAD.lock", "MERGE_HEAD", "CHERRY_PICK_HEAD",
            "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer", "BISECT_LOG")


class Skip(Exception):
    """Only fixed messages, never raw database, process or Git output."""


def now():
    return datetime.now(timezone.utc)


def timestamp(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("ambiguous timestamp")
    return dt


def pending(db, owner):
    # Check live T3 projections. Never select message text, prompts or task secrets.
    checks = [
        f"{PREFIX}runs WHERE thread_id=? AND (completed_at IS NULL OR "
        "coalesce(status,'') NOT IN ('completed','cancelled','failed','interrupted'))",
        f"{PREFIX}provider_sessions WHERE thread_id=? AND coalesce(status,'') NOT IN ('ready','stopped')",
        f"{PREFIX}nodes WHERE thread_id=? AND status IN ('pending','starting','running','waiting')",
        f"{PREFIX}runtime_requests WHERE thread_id=? AND status IS NOT 'resolved'",
        f"{PREFIX}messages WHERE thread_id=? AND streaming IS NOT 0",
        f"{PREFIX}subagents WHERE ? IN (thread_id,child_thread_id) AND "
        "(coalesce(status,'') NOT IN ('completed','failed','cancelled') OR "
        "coalesce(completion_delivery_state,'delivered') NOT IN ('acknowledged','delivered'))",
        "orchestration_v2_effect_outbox WHERE thread_id=? AND status IS NOT 'succeeded'",
        "pending_settle_scripts WHERE thread_id=?",
        "scheduled_tasks WHERE enabled=1 AND ? IN (thread_id,pending_outcome_thread_id)",
    ]
    return any(db.execute(f"SELECT 1 FROM {check} LIMIT 1", (owner,)).fetchone()
               for check in checks)


def owner_evidence(db, path, rows, cutoff):
    if not rows:
        raise Skip("no T3 owner")
    evidence, branches = [], set()
    for tid, updated, archived, deleted, data in rows:
        done = archived or data.get("settledAt")
        if (deleted or not done or not tid or data.get("pinnedAt") or data.get("snoozedUntil")
                or (not archived and data.get("unsettledAt"))):
            raise Skip("owner missing, deleted, pinned, snoozed or unfinished")
        if max(timestamp(done), timestamp(updated)) > cutoff:
            raise Skip("less than 48h since T3 activity")
        if pending(db, tid):
            raise Skip("active or pending T3 work, session, request or schedule")
        last = db.execute(f"SELECT status,completed_at FROM {PREFIX}runs WHERE thread_id=? "
                          "ORDER BY requested_at DESC LIMIT 1", (tid,)).fetchone()
        if not last or last[0] != "completed" or timestamp(last[1]) > cutoff:
            raise Skip("no confirmed successful run older than 48h")
        sessions = db.execute(f"SELECT updated_at FROM {PREFIX}provider_sessions WHERE thread_id=?",
                              (tid,))
        if any(timestamp(row[0]) > cutoff for row in sessions):
            raise Skip("recent T3 session")
        prs = data.get("pullRequests")
        if not isinstance(prs, list) or any(
                (pr.get("snapshot") or {}).get("state") != "merged" for pr in prs):
            raise Skip("open or unverified T3 review")
        for field in ("linkedPullRequest", "branchPullRequest"):
            ref = data.get(field)
            if ref and not any(ref.get("url") and pr.get("url") == ref["url"] for pr in prs):
                raise Skip("unverified linked review")
        if not isinstance(data.get("branch"), str):
            raise Skip("missing T3 branch")
        branches.add(data["branch"])
        evidence.append(f"{tid} {'archived' if archived else 'settled'} {done}")
    if len(branches) != 1 or not next(iter(branches)):
        raise Skip("uncertain owner branch")
    if db.execute("SELECT 1 FROM scheduled_tasks WHERE enabled=1 AND "
                  "(instr(prompt,?) OR instr(prompt,?) OR instr(workspace_strategy_json,?) "
                  "OR instr(workspace_strategy_json,?)) LIMIT 1",
                  (str(path), path.name, str(path), path.name)).fetchone():
        raise Skip("scheduled T3 task refers to this folder")
    return branches.pop(), evidence


def database_version(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def owners(state, paths, moment):
    """Include the live WAL. A closed WAL database must remain closed and unchanged."""
    if state.is_symlink() or not state.is_file():
        raise Skip("T3 state missing")
    version = database_version(state)
    with state.open("rb") as f:
        wal = f.read(20)[18:20] == b"\x02\x02"
    sidecars = [Path(str(state) + suffix) for suffix in ("-shm", "-wal")]
    closed = wal and not any(os.path.lexists(p) for p in sidecars)
    if wal and not closed and not all(p.is_file() and not p.is_symlink() for p in sidecars):
        raise Skip("incomplete T3 journal")
    # SQLite can create sidecars even in mode=ro when the directory is writable.
    uri = state.as_uri() + "?mode=ro" + ("&immutable=1" if closed else "")
    grouped = defaultdict(list)
    descendants = defaultdict(set)
    for path in paths:
        for parent in path.parents:
            descendants[parent].add(path)
    result, outside, ambiguous = {}, set(), set()
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        meta = db.execute(f"SELECT schema_version,updated_at FROM {PREFIX}metadata "
                          "WHERE projection_name='thread-projections'").fetchone()
        if (not meta or meta[0] != 2 or not timedelta(0) <= now() - timestamp(meta[1])
                <= timedelta(days=1)):
            raise Skip("T3 state is stale or unsupported")
        for tid, updated, archived, deleted, payload in db.execute(
                f"SELECT thread_id,updated_at,archived_at,deleted_at,payload_json FROM {PREFIX}threads "
                "WHERE json_extract(payload_json,'$.worktreePath') IS NOT NULL"):
            data = json.loads(payload)
            name = Path(data["worktreePath"])
            if not name.is_absolute():
                raise Skip("ambiguous owner path")
            if not name.is_relative_to(state.parent.parent / "worktrees") and os.path.lexists(name):
                outside.add(name)
            # Include other chats working in a subdirectory or through a link.
            resolved = name.resolve()
            for parent in paths.intersection((name, *name.parents, resolved, *resolved.parents)):
                grouped[parent].append((tid, updated, archived, deleted, data))
            ambiguous.update(descendants.get(name, ()))
            ambiguous.update(descendants.get(resolved, ()))
        for path in paths:
            try:
                if path in ambiguous:
                    raise Skip("another T3 owner uses a parent folder")
                result[path] = owner_evidence(db, path, grouped[path], moment - GRACE)
            except Skip as reason:
                result[path] = reason
    if closed and (any(os.path.lexists(p) for p in sidecars) or database_version(state) != version):
        raise Skip("T3 database reopened during report")
    return result, outside


def user_crontab():
    cron = subprocess.run(["crontab", "-l"], capture_output=True, timeout=5,
                          env=dict(PATH="/usr/bin:/bin", LC_ALL="C"))
    if not cron.returncode:
        return cron.stdout
    if cron.returncode == 1 and re.fullmatch(rb"no crontab for [^\n]+", cron.stderr.strip()):
        return b""
    raise Skip("user crontab unavailable")


def unit_dirs():
    """Ask the installed systemd for the system and user search paths."""
    roots = set()
    env = {k: v for k, v in os.environ.items() if k.startswith("XDG_")}
    env.update(HOME=str(Path.home()), PATH="/usr/bin:/bin", LC_ALL="C")
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    for level in ("--system", "--user"):
        result = subprocess.run(["systemd-analyze", level, "unit-paths"], env=env,
                                capture_output=True, timeout=5, text=True)
        paths = [Path(p) for p in result.stdout.splitlines()]
        if result.returncode or not paths or not all(p.is_absolute() for p in paths):
            raise Skip("service search paths unavailable")
        roots.update(paths)
    return sorted(roots)


def schedule_data(item, roots=()):
    target = item.resolve(strict=True)
    if target == Path(os.devnull):
        return b""  # explicitly masked service
    if target != item and (item.suffix not in UNIT_TYPES
                           or target.suffix != item.suffix
                           or target.parent not in (item.parent, *roots, *VENDOR_DIRS)):
        raise Skip("linked service or schedule requires manual inspection")
    if not target.is_file():
        raise Skip("unexpected schedule definition")
    return target.read_bytes()


def scheduled_files():
    """Only search for path references. Nothing read here goes into the report."""
    yield user_crontab()
    if os.path.lexists(ETC / "crontab"):
        yield schedule_data(ETC / "crontab")
    if (ETC / "cron.d").is_dir():
        for item in (ETC / "cron.d").iterdir():
            yield schedule_data(item)
    roots = unit_dirs()
    for root in roots:
        if not root.is_dir():
            continue
        for item in root.iterdir():
            if item.suffix in UNIT_TYPES:
                yield schedule_data(item, roots)
            elif item.suffix in (".wants", ".requires", ".upholds"):
                if item.is_symlink() or not item.is_dir():
                    raise Skip("unknown linked unit folder")
                for enabled in item.iterdir():
                    if enabled.suffix in UNIT_TYPES:
                        # Generators can refer to ../name.service even when the
                        # definition lives in another search directory. That
                        # definition is scanned directly along with all others.
                        if (enabled.is_symlink() and not enabled.exists()
                                and enabled.readlink() == Path("..") / enabled.name
                                and any((d / enabled.name).is_file() for d in roots)):
                            continue
                        yield schedule_data(enabled, roots)
            elif any(("." + item.name).endswith(kind + ".d") for kind in UNIT_TYPES):
                if item.is_symlink() or not item.is_dir():
                    raise Skip("unknown service override folder")
                for override in item.iterdir():
                    if override.suffix == ".conf":
                        yield schedule_data(override)


def user_processes():
    return Path("/proc").glob("[0-9]*")


def activity(paths):
    """A positive reference blocks review. Absence is never proof a path is idle."""
    busy = {}
    needles = {path: os.fsencode(path) for path in paths}

    def check(data, reason):
        for path, needle in needles.items():
            if needle in data:
                busy[path] = reason

    for content in scheduled_files():
        check(content, "local service or scheduled command")
    denied = 0
    for proc in user_processes():
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            check((proc / "cmdline").read_bytes(), "running command")
            for ref in (proc / "cwd", proc / "exe", *(proc / "fd").iterdir()):
                try:
                    check(os.fsencode(os.readlink(ref)), "working folder or open file")
                except FileNotFoundError:
                    continue
            check((proc / "maps").read_bytes(), "mapped file")
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:
            denied += 1
    return busy, denied


def git(repo, *args):
    """No optional index refresh, network, hooks, external diff or inherited Git context."""
    env = dict(PATH="/usr/bin:/bin", LC_ALL="C", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1",
               GIT_NO_REPLACE_OBJECTS="1", GIT_TERMINAL_PROMPT="0")
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c",
         "core.untrackedCache=false", "-c", "core.hooksPath=/dev/null", "-c",
         "core.filemode=true", "-c", "core.symlinks=true", "-c",
         "maintenance.auto=false", "-c", "gc.auto=0", "-C", str(repo), *args],
        capture_output=True, env=env, stdin=subprocess.DEVNULL, timeout=30)
    if args[0] == "merge-base" and result.returncode == 1 and not result.stderr:
        raise Skip("branch tip not merged into local and recorded origin defaults")
    if args[0] == "symbolic-ref" and result.returncode == 1 and not result.stderr:
        raise Skip("no recorded default branch")
    if result.returncode or result.stderr:
        raise OSError("Git verification failed")
    return result.stdout.decode("utf-8").rstrip("\n")


def registered(repo, path, branch):
    common = repo / ".git"
    if (common.resolve(strict=True) != common or not common.is_dir()
            or not (path / ".git").is_file() or (path / ".git").is_symlink()):
        raise Skip("not a normal linked worktree")
    listing = git(repo, "worktree", "list", "--porcelain", "-z")
    records = [row for row in listing.split("\0\0")
               if row.startswith(f"worktree {path}\0")]
    if len(records) != 1:
        raise Skip("not registered here")
    fields = dict(item.partition(" ")[::2] for item in records[0].split("\0"))
    if set(fields) != {"worktree", "branch", "HEAD"}:
        raise Skip("locked, detached, prunable or unknown worktree state")
    if fields["branch"] != "refs/heads/" + branch:
        raise Skip("Git and T3 branch records differ")
    admin = Path(git(path, "rev-parse", "--absolute-git-dir"))
    if (admin.parent != common / "worktrees" or admin.resolve(strict=True) != admin
            or git(path, "rev-parse", "--show-toplevel") != str(path)
            or git(path, "rev-parse", "--path-format=absolute", "--git-common-dir") != str(common)
            or Path((admin / "gitdir").read_text().rstrip("\n")) != path / ".git"):
        raise Skip("worktree registration does not round trip")
    refs = [fields["branch"], "refs/remotes/origin/HEAD"]
    refs += [prefix + base for prefix in ("refs/heads/", "refs/remotes/origin/")
             for base in ("main", "master")]
    locks = ["packed-refs.lock", "config.lock", "shallow.lock", *(ref + ".lock" for ref in refs)]
    if (any(os.path.lexists(admin / name) for name in GIT_BUSY)
            or any(os.path.lexists(common / name) for name in (*GIT_BUSY, *locks))):
        raise Skip("Git lock or operation in progress")
    if any(admin.glob("sharedindex.*")):
        raise Skip("split index")
    return fields["HEAD"]


def merge_evidence(repo, path, branch, tip):
    ref = git(repo, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    if ref not in ("refs/remotes/origin/main", "refs/remotes/origin/master"):
        raise Skip("unknown default branch")
    base = ref.rsplit("/", 1)[-1]
    if branch in ("main", "master") or git(repo, "rev-parse", "refs/heads/" + branch) != tip:
        raise Skip("default branch or branch tip changed")
    target = git(repo, "rev-parse", ref)
    if git(repo, "rev-parse", "refs/heads/" + base) != target:
        raise Skip("local and recorded origin defaults differ")
    git(repo, "merge-base", "--is-ancestor", tip, target)
    if git(path, "rev-parse", "HEAD") != tip:
        raise Skip("copy changed")
    return f"ancestor of local {base} and cached origin/{base} at {target}"


def clean(path):
    if any(k.startswith("filter.") for k in git(path, "config", "--name-only", "--list").splitlines()):
        raise Skip("custom Git filter")
    index = git(path, "ls-files", "-v", "--stage", "-z")
    if any(not entry.startswith(("H 100644 ", "H 100755 ", "H 120000 "))
           for entry in index.split("\0") if entry):
        raise Skip("hidden index flags, conflict or submodule")
    if git(path, "status", "--porcelain=v1", "-z", "--ignored=matching",
           "--untracked-files=all", "--ignore-submodules=none"):
        raise Skip("changed, untracked or ignored files")


def verify_tracked_files(path, tip):
    """Compare raw Git blobs, even if Git status trusts an old index timestamp."""
    for record in git(path, "ls-tree", "-r", "-z", tip).split("\0"):
        if not record:
            continue
        meta, name = record.split("\t", 1)
        mode, kind, expected = meta.split()
        item = path / name
        if (kind != "blob" or len(expected) not in (40, 64) or not item.is_relative_to(path)
                or ".." in item.parts or item.parent.resolve(strict=True) != item.parent):
            raise Skip("uncertain tracked path")
        st = item.lstat()
        algorithm = "sha1" if len(expected) == 40 else "sha256"
        blob = hashlib.new(algorithm, f"blob {st.st_size}\0".encode(), usedforsecurity=False)
        if mode == "120000" and stat.S_ISLNK(st.st_mode):
            blob.update(os.fsencode(os.readlink(item)))
        elif stat.S_ISREG(st.st_mode) and mode == ("100755" if st.st_mode & 0o100 else "100644"):
            with os.fdopen(os.open(item, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
                for block in iter(lambda: f.read(1024 * 1024), b""):
                    blob.update(block)
        else:
            raise Skip("tracked file type or permission changed")
        if blob.hexdigest() != expected or st.st_ctime_ns != item.lstat().st_ctime_ns:
            raise Skip("tracked contents differ from the retained commit")


def private_bytes(path, cutoff):
    """Allocated blocks inside this copy only. Omit multiply linked files."""
    device = path.stat().st_dev
    stack, total = [path], 0
    while stack:
        item = stack.pop()
        info = item.lstat()
        if info.st_dev != device or info.st_uid != os.getuid():
            raise Skip("different owner or disk")
        if max(info.st_ctime, info.st_mtime) > cutoff.timestamp():
            raise Skip("files changed within 48h")
        if item.name == ".git" and item.parent != path:
            raise Skip("nested checkout")
        if stat.S_ISDIR(info.st_mode):
            previous = len(stack)
            stack.extend(item.iterdir())
            if len(stack) == previous:
                raise Skip("empty directory cannot be restored by Git")
        elif stat.S_ISLNK(info.st_mode):
            link = item.resolve(strict=True)
            if not link.is_relative_to(path) or not link.is_file():
                raise Skip("uncertain link")
        elif not stat.S_ISREG(info.st_mode):
            raise Skip("special file")
        if stat.S_ISDIR(info.st_mode) or info.st_nlink == 1:
            total += info.st_blocks * 512
    return total


def folders(root):
    if root.resolve(strict=True) != root or not root.is_dir():
        raise Skip("unexpected T3 worktree root")
    for group in sorted(root.iterdir()):
        if group.is_symlink() or not group.is_dir() or os.path.lexists(group / ".git"):
            yield group
        else:
            yield from sorted(group.iterdir())


def scan(home, repos):
    moment = now()
    root = home / ".t3/worktrees"
    print(f"T3 finished copies | {moment.isoformat()} | 48h minimum | local review only")
    print("Recheck live remote, reviews, all processes, schedules and files before any decision.")
    try:
        paths = set(folders(root))
    except (OSError, Skip, RuntimeError):
        print("INCOMPLETE: cannot safely enumerate T3 folders.")
        return 1
    error, count, total, outside = 0, 0, 0, set()
    try:
        state, outside = owners(home / ".t3/userdata/statev2.sqlite", paths, moment)
        busy, denied = activity(paths)
        print(f"Process scope: current user. Inaccessible processes: {denied}.")
    except (OSError, Skip, RuntimeError, sqlite3.Error, subprocess.SubprocessError, ValueError, TypeError,
            KeyError, AttributeError) as exc:
        error = 1
        reason = exc if isinstance(exc, Skip) else Skip("local evidence unavailable or unsupported")
        state = dict.fromkeys(paths, reason)
        print("INCOMPLETE: required evidence missing.")
    for path in sorted(outside):
        print(f"SKIP {json.dumps(str(path))} | recorded T3 path outside worktree root")
    for path in sorted(paths):
        folder = json.dumps(str(path))
        try:
            if (path.parent.parent != root or path.is_symlink() or not path.is_dir()
                    or path.parent.name not in repos or path.resolve(strict=True) != path):
                raise Skip("mixed folder, link, unknown or excluded project")
            if isinstance(state[path], Skip):
                raise state[path]
            if path in busy:
                raise Skip(busy[path])
            branch, threads = state[path]
            repo = repos[path.parent.name]
            tip = registered(repo, path, branch)
            merged = merge_evidence(repo, path, branch, tip)
            clean(path)
            size = private_bytes(path, moment - GRACE)
            verify_tracked_files(path, tip)
            if registered(repo, path, branch) != tip:
                raise Skip("copy changed during review")
            if merge_evidence(repo, path, branch, tip) != merged:
                raise Skip("merge evidence changed during review")
            clean(path)  # A writer may have arrived while blocks were counted.
            if denied:
                error = 1
                print(f"SKIP {folder} | INCOMPLETE process access | {size} private bytes")
                print(f"  {json.dumps(branch)} at {tip} | {merged} | owners {json.dumps(threads)}")
                continue
            print(f"REVIEW {folder} | {size} private bytes | clean | {json.dumps(branch)} at {tip}")
            print(f"  {merged} | owners {json.dumps(threads)}")
            print("  No pending T3 work or known open review. Keep the branch and commit for recovery.")
            count += 1
            total += size
        except Skip as reason:
            print(f"SKIP {folder} | {reason}")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            error = 1
            print(f"SKIP {folder} | INCOMPLETE local file or Git evidence")
    print(f"{count} for review, {len(paths)+len(outside)-count} skipped, {total} private bytes for review.")
    print("Nothing removed. This list never authorizes removal.")
    return error


def report(home, discover_repos):
    """Keep the CLI bounded and discard partial output on timeout."""
    class Expired(Exception):
        pass

    def expire(signum, frame):
        raise Expired

    if signal.getitimer(signal.ITIMER_REAL)[0]:
        print("INCOMPLETE: cannot set a scan deadline.")
        return 1
    previous = signal.signal(signal.SIGALRM, expire)
    output = io.StringIO()
    try:
        signal.setitimer(signal.ITIMER_REAL, SCAN_SECONDS)
        with redirect_stdout(output):
            repos = {Path(p).name: Path(p) for p in discover_repos()}
            result = scan(home, repos)
    except Expired:
        print("INCOMPLETE: scan deadline exceeded. No partial results used.")
        return 1
    except (OSError, ValueError, RuntimeError):
        print("INCOMPLETE: local inspection failed. No partial results used.")
        return 1
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    print(output.getvalue(), end="")
    return result
