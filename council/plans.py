"""The council's client: every seat, chair and router call runs on one of the owner's plans, through
the `claude`, `codex` and `agy` (Google Gemini) command-line tools. No API key is used or needed.

When one plan cannot be used (its limit is reached, or the tool has no plan login), the call goes to
another plan and the report says so. The flags, models and measurements behind the isolation are
in docs/council-backup-mode-2026-11-04.md (claude, codex) and docs/council-neon-seat-2026-12-25.md (agy).
"""
from __future__ import annotations

import contextlib
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

TOOLS = ("claude", "codex", "agy")
MAIN_TOOLS = ("claude", "codex")     # either one can answer a whole run; agy holds seats only
EXIT_INCOMPLETE = 3       # no result: exit 2 stays "operator error", exit 0 stays "ran"
LOG_ENV = "COUNCIL_LOG"
DEFAULT_LOG = "~/.local/state/council/runs.jsonl"

_FAMILIES = {"claude": "Claude", "codex": "OpenAI", "agy": "Google"}
_CODEX_REFRESH_DAYS = 7   # Codex refreshes a token 8 days after the last refresh

# Exactly what a child may see. Everything else stays behind: ANTHROPIC_API_KEY and
# OPENAI_API_KEY would bill the API instead of the plan, other secrets have no business
# there, and CLAUDECODE / CLAUDE_CODE_* would mark a nested Claude Code session.
# Live-tested with only these set (env -i), on 2026-11-04.
ENV_ALLOW = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE")

_SECRET_WORDS = ("KEY", "TOKEN", "SECRET", "PASSWORD")

# `--safe-mode --setting-sources ""` still loads these built-in plugins (Claude Code 2.1.346);
# only an explicit enabledPlugins entry removes them. An update can bring a new one: the client then
# switches that one off too and asks once more. Adding it here saves that extra call.
CLAUDE_BUILTIN_PLUGINS = ("cc-plugin-agents-md", "cc-plugin-telemetry", "cc-plugin-privacy",
                          "cc-plugin-plugin-authoring", "cc-plugin-verbs")

# Codex features that add tools, hooks or plugins. On GPT-6 models these are not enough by
# themselves: the model catalog forces a JavaScript `exec` tool and sub-agents back on, which is
# what _codex_entry removes. Each run proves the outcome with `codex debug prompt-input`.
CODEX_DISABLED_FEATURES = ("shell_tool", "unified_exec", "plugins", "hooks", "multi_agent", "multi_agent_v2",
                           "apps", "image_generation", "browser_use", "computer_use", "view_image", "goals",
                           "skill_search", "tool_suggest", "shell_snapshot", "sleep_tool", "memories",
                           "workspace_dependencies", "code_mode", "code_mode_host")

# Item kinds a tool-free `codex exec` may emit. Anything else means a tool ran.
_CODEX_PLAIN_ITEMS = ("agent_message", "reasoning", "error")

# agy (Antigravity CLI 1.6.4, measured 2026-12-25). Deny rules alone are not enough: the default agent
# still has a web search, and about 10,000 tokens of its own instructions. An agent of our own with no
# tools and no default parts leaves only the persona and the message. The deny rules stay as a second lock.
_AGY_AGENT = "council-seat"
_AGY_AGENT_HEAD = (f"---\nname: {_AGY_AGENT}\ndescription: One council seat. Answers from the message alone.\n"
                   "tools: []\nexcludeDefaultComponents: true\n---\n")
_AGY_SETTINGS = {"useG1Credits": False,      # never paid credits after the plan limit
                 "permissions": {"deny": ["read_file(*)", "write_file(*)", "command(*)", "read_url(*)",
                                          "execute_url(*)", "mcp(*)"]}}
_AGY_PLAIN_STEPS = ("user_input", "agent_response", "error_message")     # anything else means a tool ran
_AGY_HOME = Path(".gemini") / "antigravity-cli"
_AGY_STOP_EARLY = 15      # seconds: agy ends by itself before the route's timeout, so its session can be deleted
GOOGLE_REPOS_FILE = "~/.config/council/google-repos.txt"     # the owner's own additions, one name per line

JSON_ONLY = "\n\nReturn only the JSON object. No prose around it and no code fences."

_LIMIT_WORDS = re.compile(r"usage[ _]limit|limit[ _]reached|hit your .{0,20}limit|rate[ _]limit|quota|too many requests|\b429\b", re.I)
_LOGIN_WORDS = re.compile(r"not logged in|/login|codex login|\b401\b|unauthorized|authentication|credentials were found", re.I)
_LOGIN_COMMAND = {"claude": "claude auth login", "codex": "codex login", "agy": "agy login"}

_DEBUG_TIMEOUT = 60       # seconds, for `codex debug ...` and `claude auth status`: local, no model call
_PREVIEW_SYSTEM = "sys"
_PREVIEW_USER = "hello"


class PlanError(RuntimeError):
    """One call failed. Engine, chair and router treat it as a failed seat."""


class ToolOut(PlanError):
    """This tool cannot answer on the plan now, whatever it is asked: its limit is reached, or it is
    missing or not logged in to the plan. Later calls in this run skip the tool. A refused or broken
    reply is not one: that seat fails, so the reason is seen."""


class CallMoved(PlanError):
    """This one call failed, the tool may still answer the next one, and the call may go to the fallback.
    Only agy raises it (slow, a content filter, a service error): the one seat it holds must not be
    lost to a hiccup. The report names every such move."""


# --- the route table ---------------------------------------------------------------------

@dataclass(frozen=True)
class Route:
    tool: str
    model: str
    effort: str | None = None
    timeout: int = 900
    fallback: "Route | None" = None     # asked after a ToolOut or a CallMoved

    @property
    def label(self) -> str:
        return f"{self.tool}/{self.model}"


@dataclass
class PlanConfig:
    routes: list = field(default_factory=list)
    max_concurrent: int = 4
    google_repos: list = field(default_factory=list)     # whose work may go to Google; see google_allowed

    @classmethod
    def from_settings(cls, settings) -> "PlanConfig":
        raw = getattr(settings, "plans", None) or {}
        return cls(routes=list(raw.get("routes") or []),
                   max_concurrent=int(raw.get("max_concurrent", cls.max_concurrent)),
                   google_repos=list(raw.get("google_repos") or []))

    def route(self, name: str) -> Route | None:
        """The longest `match` that starts the model name, so an exact name beats a prefix. `*` is
        what is left. None means no mapping: never guess a model."""
        name = str(name)
        matches = [r for r in self.routes if r["match"] != "*" and name.startswith(r["match"])]
        chosen = max(matches, key=lambda r: len(r["match"])) if matches else next(
            (r for r in self.routes if r["match"] == "*"), None)
        return None if chosen is None else _route(chosen, chosen["match"])


def _route(raw: dict, match: str) -> Route:
    if raw["tool"] not in TOOLS:
        raise ValueError(f"council route {match!r} names unknown tool {raw['tool']!r}")
    other = raw.get("fallback")
    return Route(tool=raw["tool"], model=raw["model"], effort=raw.get("effort"),
                 timeout=int(raw.get("timeout", Route.timeout)),
                 fallback=_route(other, match) if other else None)


def google_allowed(config: PlanConfig, repo: str | None) -> bool:
    """May this repository's work go to Google? Only for an exact name on the list in panels.toml or in
    the owner's own file. Google's terms make no firm promise about how long input is kept or who sees
    it, so an unknown repository is refused."""
    if not repo:
        return False
    try:
        own = Path(GOOGLE_REPOS_FILE).expanduser().read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError, RuntimeError):
        own = []
    return repo in {*config.google_repos, *(line.strip() for line in own)}


def google_allowed_for(config: PlanConfig, cwd, paths=()) -> bool:
    """The same question for one command: the working directory and every named file must be in
    allowed repositories. A file outside any repository is refused too, because nothing says whose it is,
    and so is one that git does not track: a public repository's folder can hold private state files.
    For text on stdin the caller also asks diff_is_from."""
    try:
        from .jev import repo_name
        return all(google_allowed(config, repo_name(p)) for p in (cwd, *paths)) and all(map(_all_tracked, paths))
    except Exception:  # noqa: BLE001 - not knowing means "do not send"
        return False


def _all_tracked(path) -> bool:
    """Is everything a council command would read at `path` tracked by git? In a folder, hidden files are
    never read (council/files.py) and Python's compiled files are not text. A file named by itself is read
    whatever it is called."""
    target = Path(path).resolve()
    def skipped(name):
        return target.is_dir() and any(part.startswith(".") or part == "__pycache__" for part in Path(name).parts)
    done = subprocess.run(["git", "-C", str(target if target.is_dir() else target.parent), "ls-files", "--others",
                           "-z", "--", str(target)], capture_output=True, text=True, timeout=30)
    return done.returncode == 0 and all(skipped(name) for name in done.stdout.split("\0") if name)


_DIFF_HEAD = re.compile(r"diff --git |index [0-9a-f]+\.\.[0-9a-f]+( \d+)?$|(---|\+\+\+) |(old|new|new file|deleted file) mode \d+$"
                        r"|(dis)?similarity index \d+%$|(rename|copy) (from|to) ")


def diff_is_from(repo_dir, text: str) -> bool:
    """Is this text a git diff of the repository at `repo_dir`, and nothing else? A git diff names each
    changed file's old and new contents by hash. This repository must hold both, and every line of the
    diff must be in them, so whatever passes is already in this repository. File names are the only part
    taken on trust. A diff of work that is not committed is refused, because its new contents are not
    stored yet (`council review --diff` is the way for that), and so is one with a binary file, a bare
    rename or a bare mode change."""
    def contents(name) -> list[str]:
        if not name.strip("0"):                       # a new or a deleted file
            return []
        done = subprocess.run(["git", "-C", str(repo_dir), "cat-file", "blob", name], capture_output=True, timeout=30)
        if done.returncode != 0:
            raise LookupError(name)
        return [line.rstrip("\r") for line in done.stdout.decode("utf-8", "replace").split("\n")]

    before, *sections = re.split(r"^(?=diff --git )", text.rstrip("\n"), flags=re.M)
    if before or not sections:
        return False
    try:
        for section in sections:
            head, *hunks = re.split(r"^(?=@@ )", section.rstrip("\n"), flags=re.M)
            found = re.search(r"^index ([0-9a-f]{7,64})\.\.([0-9a-f]{7,64})", head, re.M)
            if not (found and hunks and all(map(_DIFF_HEAD.match, head.rstrip("\n").split("\n")))):
                return False
            old, new = map(contents, found.groups())
            sides = {" ": set(old) & set(new), "-": set(old), "+": set(new), "\\": {" No newline at end of file"}}
            for hunk in hunks:
                first, *lines = hunk.rstrip("\n").split("\n")
                place = re.match(r"@@ -[\d,]+ \+[\d,]+ @@ ?(.*)", first)      # git repeats an old line after the @@
                if not place or not any(place[1].strip() in line for line in old or [""]):
                    return False
                if not all(line[1:].rstrip("\r") in sides.get(line[:1], ()) for line in lines):
                    return False
        return True
    except (LookupError, OSError, subprocess.SubprocessError):
        return False


# --- finding and running a child ----------------------------------------------------------

def find_tool(name: str, environ) -> str | None:
    """The tool on the given PATH, else where it is normally installed: cron and service
    shells often lack the nvm directory that holds `codex`."""
    found = shutil.which(name, path=environ.get("PATH") or "")
    if found:
        return found
    home = environ.get("HOME") or ""
    candidates = [os.path.join(home, ".local", "bin", name)]
    candidates += sorted(glob.glob(os.path.join(glob.escape(home), ".nvm", "versions", "node", "*", "bin", name)),
                         reverse=True)
    return next((c for c in candidates if os.path.isfile(c) and os.access(c, os.X_OK)), None)


_live: set = set()
_live_lock = threading.RLock()    # reentrant: the signal handler can land on a thread already holding it
_stopping = threading.Event()
_spawn_state = threading.local()


def _kill_group(proc) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


def run_child(argv, *, input, env, cwd, timeout):
    """subprocess.run, with one difference that matters: `codex` is a node shim around a native
    binary, so killing only the direct child on a timeout leaves the binary running and holding
    the output pipe. Each child gets its own session and the whole group goes when it is done."""
    with _live_lock:                 # one step, so a stop cannot fall between the check and the start
        if _stopping.is_set():
            raise OSError("council is shutting down")
        _spawn_state.active = True   # the chair runs on the main thread, where signal handlers run
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    env=env, cwd=cwd, text=True, encoding="utf-8", errors="replace",
                                    start_new_session=True)
            _live.add(proc)
        finally:
            _spawn_state.active = False
    if _stopping.is_set():           # a signal landed during that step; its handler left this to us
        _kill_group(proc)
        with _live_lock:
            _live.discard(proc)
        signum = getattr(_spawn_state, "signum", None)
        if signum:
            _spawn_state.signum = None
            raise SystemExit(128 + signum)
        raise OSError("council is shutting down")
    try:
        try:
            out, err = proc.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            _kill_group(proc)
            with contextlib.suppress(subprocess.TimeoutExpired):
                exc.output = proc.communicate(timeout=5)[0]
            raise
        return subprocess.CompletedProcess(argv, proc.returncode, out, err)
    finally:
        _kill_group(proc)
        with _live_lock:
            _live.discard(proc)


# --- the client ----------------------------------------------------------------------------

class PlanClient:
    """complete() through a command-line tool on a plan. `run` and `find` are injectable for tests.
    max_completion_tokens has no equivalent on these tools: it is accepted and not used."""

    def __init__(self, config: PlanConfig, *, environ=None, run=None, find=None, secrets=(),
                 google_ok: bool = False):
        self.config = config
        # Tools this run may not use at all. That is a standing choice, not a plan that is out.
        self.held: dict[str, str] = {}
        if not google_ok:
            self.hold_google("this repository is not on the list of work that may go to Google")
        self.moved: list[str] = []         # why single calls went to their fallback, in order
        self.environ = dict(os.environ if environ is None else environ)
        self._run = run or run_child
        self._find = find or find_tool
        # Defense in depth: anything in the environment named like a secret never rides along in a
        # prompt, however it got there (a diff that holds a key, `ask --file .env`).
        found = {v for k, v in self.environ.items()
                 if v and len(v) >= 8 and any(word in k.upper() for word in _SECRET_WORDS)}
        self._secrets = sorted(found | {s for s in secrets if s}, key=len, reverse=True)
        self._slots = threading.BoundedSemaphore(max(1, int(config.max_concurrent)))
        self._prepare_lock = threading.Lock()
        self._catalog = None
        self._proved: dict[str, str | None] = {}
        self._claude_login_problem: str | None = None
        self._claude_login_checked = False
        self._claude_stopped: str | None = None
        self.out: dict[str, str] = {}      # tool -> why it is out, for the rest of this run
        self._codex_stopped: str | None = None
        self._claude_first_lock = threading.Lock()
        self._claude_cleared = False
        self._plugins_off = set(CLAUDE_BUILTIN_PLUGINS)
        self._agy_stopped: str | None = None

    def hold_google(self, why: str) -> None:
        self.held.setdefault("agy", why)

    def available_tools(self) -> list[str]:
        """The tools found here that can hold a whole run."""
        return [t for t in MAIN_TOOLS if self._find(t, self.environ)]

    def chain(self, model) -> list[Route]:
        """Who may answer for this model name, in order: its route, then the fallbacks."""
        route, found = self.config.route(model), []
        while route:
            found.append(route)
            route = route.fallback
        return [r for r in found if r.tool not in self.held]

    def _scrub(self, text):
        for secret in self._secrets:
            text = text.replace(secret, "<redacted>")
        return text

    def _failure(self, tool: str, text: str, other=PlanError) -> PlanError:
        """A tool's failure text as an error, naming the two failures a person can act on. `other` is
        the error for the rest."""
        short = self._scrub(" ".join(str(text).split()))[:300]
        if _LIMIT_WORDS.search(text):
            return ToolOut(f"{tool}: plan limit reached ({short})")
        if _LOGIN_WORDS.search(text):
            return ToolOut(f"{tool}: not logged in ({short}). Run `{_LOGIN_COMMAND[tool]}`.")
        return other(f"{tool}: {short}")

    def complete(self, model, system, user, **kwargs):
        return self.answer(model, system, user, **kwargs)[0]

    def answer(self, model, system, user, *, json_mode=True, task_type="chat",
               max_completion_tokens=None) -> tuple[str, Route]:
        """The reply, and the route that really gave it."""
        if self.config.route(model) is None:
            raise PlanError(f"no route for model {model!r}; add one under [settings.plans] in panels.toml")
        system_text = self._scrub(system) + (JSON_ONLY if json_mode else "")
        user_text = self._scrub(user)
        failed = []
        for route in self.chain(model):
            try:
                return self._ask(route, system_text, user_text), route
            except (ToolOut, CallMoved) as exc:
                failed.append(exc)
                if isinstance(exc, CallMoved):
                    self.moved.append(str(exc))
            except PlanError as exc:
                failed.append(exc)
                break
        if not failed:
            raise PlanError(f"no tool may answer for model {model!r} here ({'; '.join(self.held.values())})")
        raise type(failed[-1])("; then ".join(map(str, failed))) from None

    def _ask(self, route: Route, system_text: str, user_text: str) -> str:
        with self._slots:
            if route.tool in self.out:          # known out in this run: do not start another child
                raise ToolOut(self.out[route.tool])
            try:
                tool_path = self._find(route.tool, self.environ)
                if not tool_path:
                    raise ToolOut(f"{route.tool}: command not found on PATH or in the usual places")
                call = {"claude": self._claude, "codex": self._codex, "agy": self._agy}[route.tool]
                return call(tool_path, route, system_text, user_text)
            except ToolOut as exc:
                self.out.setdefault(route.tool, str(exc))
                raise

    def _child_env(self, tool_path: str, **extra) -> dict:
        env = {k: self.environ[k] for k in ENV_ALLOW if self.environ.get(k)}
        env.setdefault("LANG", "C.UTF-8")
        # The node shim needs `node`, which sits next to it.
        tool_dir = os.path.dirname(tool_path)
        parts = [p for p in env.get("PATH", "").split(":") if p and p != tool_dir]
        env["PATH"] = ":".join([tool_dir, *parts])
        env.update(extra)
        return env

    def _call(self, tool: str, route_timeout: int, argv, *, input, env, cwd):
        try:
            return self._run(argv, input=input, env=env, cwd=cwd, timeout=route_timeout)
        except subprocess.TimeoutExpired as exc:
            failure = PlanError(f"{tool}: timed out after {route_timeout}s")
            failure.output = exc.output           # what it said before it was stopped
            raise failure from None
        except OSError as exc:
            raise PlanError(f"{tool}: could not start ({exc})") from None

    # --- claude ---------------------------------------------------------------------------

    def _prove_claude_login(self, tool_path) -> None:
        """Before the first model call: is the login these children will use the plan? A reply
        can only report who it billed after the charge has happened. Local, no model call, and
        run with the child's own environment, because that is what decides the answer."""
        with self._prepare_lock:
            if not self._claude_login_checked:
                self._claude_login_problem = self._inspect_claude_login(tool_path)
                self._claude_login_checked = True
            problem = self._claude_login_problem
        if problem:
            raise ToolOut(problem)

    def _inspect_claude_login(self, tool_path) -> str | None:
        with _workspace() as (_root, cwd):
            try:
                done = self._call("claude", _DEBUG_TIMEOUT, [tool_path, "auth", "status"], input="",
                                  env=self._child_env(tool_path), cwd=cwd)
            except PlanError as exc:
                return f"{exc}; which login claude would bill cannot be proved, so it was not used"
        try:
            status = json.loads(done.stdout)
            logged_in, method = status["loggedIn"], status["authMethod"]
        except (ValueError, KeyError, TypeError):
            return "claude: which login it would bill cannot be proved (unreadable `claude auth status`); not used"
        if not logged_in:
            return "claude: not logged in. Run `claude auth login`."
        if method != "claude.ai":
            return f"claude: this login ({method}) is not the plan and would bill the API; not used"
        return None

    def _claude(self, tool_path, route, system_text, user_text) -> str:
        self._prove_claude_login(tool_path)
        # Paid overage shows only in a reply, so the first call runs alone: parallel seats would
        # all be charged before it could stop them. Packaged panels hold one Claude seat at most.
        if not self._claude_cleared:
            with self._claude_first_lock:
                if not self._claude_cleared:
                    text = self._run_claude(tool_path, route, system_text, user_text)
                    self._claude_cleared = True
                    return text
        return self._run_claude(tool_path, route, system_text, user_text)

    def _run_claude(self, tool_path, route, system_text, user_text) -> str:
        done = self._claude_child(tool_path, route, system_text, user_text)
        new = self._new_builtin_plugins(done.stdout)
        if new:                            # that reply is dropped: it was not isolated
            self._plugins_off |= new
            print(f"council: claude loaded {', '.join(sorted(new))}, a built-in plugin this version does not know. It is "
                  "off now and the call runs again. Add it to CLAUDE_BUILTIN_PLUGINS.", file=sys.stderr)
            done = self._claude_child(tool_path, route, system_text, user_text)
        return self._read_claude(done)

    def _new_builtin_plugins(self, stdout) -> set:
        """Built-in plugins this client does not switch off yet, when they are the only thing wrong
        with a reply. Any other finding, paid overage included, is left for _read_claude to refuse."""
        events = list(_json_lines(stdout))
        init = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), None)
        plugins = (init or {}).get("plugins")
        if not isinstance(plugins, list) or not plugins or self._claude_setup_problem({**init, "plugins": []}):
            return set()
        if any((e.get("rate_limit_info") or {}).get("isUsingOverage") for e in events):
            return set()
        names = {p["name"] for p in plugins if isinstance(p, dict) and p.get("name")
                 and p.get("source") == f"{p['name']}@builtin"}
        return names if len(names) == len(plugins) and not names & self._plugins_off else set()

    def _claude_child(self, tool_path, route, system_text, user_text):
        if self._claude_stopped:
            raise self._claude_stop()
        with _workspace() as (root, cwd):
            system_file = root / "system.txt"
            system_file.write_text(system_text, encoding="utf-8")
            plugins_off = {"enabledPlugins": {f"{p}@builtin": False for p in sorted(self._plugins_off)}}
            argv = [tool_path, "-p", "--output-format", "stream-json", "--verbose",
                    "--model", route.model, *(["--effort", route.effort] if route.effort else []),
                    "--tools", "", "--strict-mcp-config", "--setting-sources", "", "--safe-mode",
                    "--disable-slash-commands", "--no-session-persistence", "--permission-mode", "dontAsk",
                    "--settings", json.dumps(plugins_off), "--system-prompt-file", str(system_file)]
            try:
                return self._call("claude", route.timeout, argv, input=user_text,
                                  env=self._child_env(tool_path), cwd=cwd)
            except PlanError as exc:
                self._claude_stopped = f"claude: stopped after a call that never reported its setup ({exc})"
                raise

    def _read_claude(self, done) -> str:
        init = result = None
        overage = rejected = False
        for event in _json_lines(done.stdout):
            kind = event.get("type")
            if kind == "system" and event.get("subtype") == "init":
                init = event
            elif kind == "result":
                result = event
            elif kind == "rate_limit_event":
                info = event.get("rate_limit_info") or {}
                overage = overage or bool(info.get("isUsingOverage"))
                rejected = rejected or info.get("status") == "rejected"
        # Checked whatever the reply says, because a failed call came from the same setup. The charge
        # for this call cannot be undone, so no later seat may add to it.
        # A call that reported nothing (a crash, say) leaves billing and isolation unknown, and the
        # init event comes first on any call that really started, so an API failure still has one.
        self._claude_stopped = self._claude_setup_problem(init) or self._claude_stopped
        if overage:
            self._claude_stopped = "claude: plan limit reached and a reply used paid overage; refused"
            self.out.setdefault("claude", self._claude_stopped)
        if result is None or result.get("is_error") or result.get("subtype") != "success" or done.returncode != 0:
            reason = str((result or {}).get("result") or done.stderr or done.stdout or f"exit {done.returncode}")
            if rejected:
                raise ToolOut(f"claude: plan limit reached ({self._scrub(' '.join(reason.split()))[:200]})")
            raise self._failure("claude", reason)
        if self._claude_stopped:
            raise self._claude_stop()
        text = str(result.get("result") or "")
        if not text.strip():
            raise PlanError("claude: empty reply")
        return text

    def _claude_stop(self) -> PlanError:
        """Paid overage means the plan is out, so the other tool may answer. A setup that cannot be
        trusted is not that: it stays a failed seat, so a person sees it."""
        return (ToolOut if "claude" in self.out else PlanError)(self._claude_stopped)

    @staticmethod
    def _claude_setup_problem(init) -> str | None:
        """Claude Code states its whole setup in the first event of every reply. A reply from a
        child that was not isolated, or that billed an API key, is thrown away."""
        if init is None:
            return "claude: no setup report (init event) in the last reply, so its isolation cannot be proved; refused"
        problems = []
        for key in ("tools", "mcp_servers", "plugins", "skills"):
            found = init.get(key)
            if not isinstance(found, list):      # a changed event must not read as "nothing loaded"
                problems.append(f"{key} not reported")
            elif found:
                names = [x.get("name") if isinstance(x, dict) else x for x in found]
                problems.append(f"{key} {names}")
        if init.get("apiKeySource") != "none":
            problems.append(f"billed through {init.get('apiKeySource')}")
        if problems:
            return "claude: child was not isolated (" + "; ".join(problems) + "); reply refused"
        return None

    # --- codex ----------------------------------------------------------------------------

    def _codex_login(self) -> Path:
        """Only a ChatGPT login is the plan. An API key in auth.json would bill the API. Reads
        two fields and repeats no value."""
        real_home = self.environ.get("CODEX_HOME") or os.path.join(self.environ.get("HOME") or "~", ".codex")
        auth = Path(real_home).expanduser().resolve() / "auth.json"
        try:
            try:
                data = json.loads(auth.read_text())
            except ValueError:               # Codex writes this file in place: a refresh may be mid-write
                time.sleep(0.5)
                data = json.loads(auth.read_text())
        except FileNotFoundError:
            raise ToolOut("codex: not logged in (no auth.json). Run `codex login`.") from None
        except (OSError, ValueError):
            raise PlanError(f"codex: cannot read {auth}. Run `codex login`.") from None
        if not isinstance(data, dict) or data.get("OPENAI_API_KEY") or data.get("auth_mode") != "chatgpt":
            raise ToolOut("codex: this login is an API key, which would bill the API instead of the plan; refused")
        return auth

    @contextlib.contextmanager
    def _codex_home(self, auth: Path):
        """A workspace plus a private CODEX_HOME holding only the login. The real home is where
        AGENTS.md, skills, MCP servers and config.toml live, and --ignore-user-config only skips
        config.toml: from the real home a one-line prompt cost 4,367 input tokens, from this one
        138. auth.json is a symlink so a token refresh lands in the one real file (checked with
        fake tokens and a fake server: this Codex writes through the link)."""
        kept = []
        with _workspace(keep=lambda: bool(kept)) as (root, cwd):
            home = root / "home"
            home.mkdir()
            link = home / "auth.json"
            link.symlink_to(auth)
            installation = auth.with_name("installation_id")
            if installation.exists():
                (home / "installation_id").symlink_to(installation)
            try:
                yield root, cwd, home
            finally:
                # If a later Codex replaces the link instead, that file holds the only live
                # refresh token, because the old one is spent. It must outlive this directory.
                if link.is_file() and not link.is_symlink() and not self._save_replaced_login(link, auth):
                    kept.append(root)

    def _save_replaced_login(self, link: Path, auth: Path) -> bool:
        """Move a replaced login file back. If that fails (a full disk, say), it stays where it is,
        because it may hold the only live refresh token, and no further Codex call spends the old
        one from the real file."""
        try:
            _replace_private(auth, link.read_bytes())
            return True
        except OSError:
            for leftover in ("system.txt", "catalog.json"):       # only the login needs to stay
                with contextlib.suppress(OSError):
                    (link.parents[1] / leftover).unlink()
            self._codex_stopped = f"codex: a newer login could not be saved to {auth}; see {link}"
            print(f"council: could not update {auth}. A newer Codex login is saved at {link} . "
                  "Copy it over that file, or run `codex login`.", file=sys.stderr)
            return False

    @staticmethod
    def _codex_flags(root: Path, *, effort=None) -> list[str]:
        settings = [f"model_instructions_file={json.dumps(str(root / 'system.txt'))}",
                    f"model_catalog_json={json.dumps(str(root / 'catalog.json'))}",
                    'web_search="disabled"', 'approval_policy="never"', "project_doc_max_bytes=0",
                    "skills.bundled.enabled=false", "include_environment_context=false",
                    "include_permissions_instructions=false", "include_apps_instructions=false",
                    "include_collaboration_mode_instructions=false",
                    "tools.experimental_request_user_input.enabled=false", "tools.update_plan.enabled=false"]
        if effort:
            settings.append(f"model_reasoning_effort={json.dumps(effort)}")
        flags = [part for value in settings for part in ("-c", value)]
        return flags + [part for feature in CODEX_DISABLED_FEATURES for part in ("--disable", feature)]

    def _codex_entry(self, tool_path, auth, model) -> dict:
        """This model's catalog entry with the fields that grant tools removed."""
        with self._prepare_lock:
            if self._catalog is None:
                def read_catalog():
                    with self._codex_home(auth) as (_root, cwd, home):
                        return self._call("codex", _DEBUG_TIMEOUT, [tool_path, "debug", "models"], input="",
                                          env=self._child_env(tool_path, CODEX_HOME=str(home)), cwd=cwd)
                done = self._alone_if_refresh_due(auth, _DEBUG_TIMEOUT, read_catalog)
                try:
                    self._catalog = {m["slug"]: m for m in json.loads(done.stdout)["models"]}
                except (ValueError, KeyError, TypeError):
                    raise self._failure("codex", done.stderr or "unreadable model catalog") from None
        entry = self._catalog.get(model)
        if entry is None:
            raise PlanError(f"codex: model {model} is not in this tool's model catalog; "
                              "change it under [settings.plans] in panels.toml")
        entry = dict(entry)
        for name in ("tool_mode", "multi_agent_version", "multi_agent_reasoning_effort",
                     "apply_patch_tool_type", "web_search_tool_type"):
            entry.pop(name, None)
        entry.update(shell_type="disabled", experimental_supported_tools=[], supports_search_tool=False)
        return entry

    def _prove_codex(self, tool_path, auth, route, entry) -> None:
        """Before the first model call on each model, ask Codex what the model would see. It runs
        locally and costs nothing. A Codex update that brings tools back stops here instead of
        reaching a review. The result is kept, so a refusal repeats without another look."""
        with self._prepare_lock:
            if route.model not in self._proved:
                self._proved[route.model] = self._inspect_codex(tool_path, auth, route, entry)
            problem = self._proved[route.model]
        if problem:
            raise PlanError(problem)

    def _inspect_codex(self, tool_path, auth, route, entry) -> str | None:
        def preview():
            with self._codex_home(auth) as (root, cwd, home):
                (root / "system.txt").write_text(_PREVIEW_SYSTEM, encoding="utf-8")
                (root / "catalog.json").write_text(json.dumps({"models": [entry]}), encoding="utf-8")
                argv = [tool_path, "debug", "prompt-input", *self._codex_flags(root, effort=route.effort), "-c",
                        f"model={json.dumps(route.model)}", _PREVIEW_USER]
                return self._call("codex", _DEBUG_TIMEOUT, argv, input="",
                                  env=self._child_env(tool_path, CODEX_HOME=str(home)), cwd=cwd)
        try:
            done = self._alone_if_refresh_due(auth, _DEBUG_TIMEOUT, preview)
        except PlanError as exc:
            return f"{exc}; codex isolation cannot be proved, so it was not used"
        try:
            items = json.loads(done.stdout)
            if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
                raise ValueError("not a list of items")
        except ValueError:
            return "codex: could not read its prompt preview, so its isolation cannot be proved; not used"
        listed = [item.get("tools") for item in items if item.get("type") == "additional_tools"]
        if not all(isinstance(tools, list) and all(isinstance(t, dict) for t in tools) for tools in listed):
            return "codex: could not read the tool list in its prompt preview, so its isolation cannot be proved; not used"
        tools = [name for found in listed for name in _tool_names(found)]
        if tools:
            return f"codex: tools are still exposed ({', '.join(tools)[:200]}); not used"
        # Exactly the two texts it was given. Text added to either message would still reach the model.
        seen = [(item.get("role"), _message_text(item)) for item in items if item.get("type") != "additional_tools"]
        if seen != [("developer", _PREVIEW_SYSTEM), ("user", _PREVIEW_USER)]:
            return f"codex: unexpected context in the prompt preview (roles {[role for role, _ in seen]}); not used"
        return None

    def _codex(self, tool_path, route, system_text, user_text) -> str:
        auth = self._codex_login()
        entry = self._codex_entry(tool_path, auth, route.model)
        self._prove_codex(tool_path, auth, route, entry)
        return self._alone_if_refresh_due(auth, route.timeout, lambda: self._run_codex(
            tool_path, route, auth, entry, system_text, user_text))

    def _alone_if_refresh_due(self, auth: Path, wait_seconds: int, call):
        """Seats start together. A login due a refresh would have each child spend the same refresh
        token, and the last to write could leave a dead one in the real auth.json. So the first
        child runs alone, its refresh lands, and the others see a fresh token and need none. This
        wraps every Codex child, because `codex debug models` refreshes too (checked with fake
        tokens). It spans council processes but not Codex sessions started outside council."""
        if self._codex_stopped:
            raise PlanError(self._codex_stopped)
        if _codex_refresh_due(auth):
            with self._refresh_gate(auth, wait_seconds):
                if self._codex_stopped:      # the holder this call waited for may have lost the login
                    raise PlanError(self._codex_stopped)
                if _codex_refresh_due(auth):
                    return call()
        return call()

    @contextlib.contextmanager
    def _refresh_gate(self, auth: Path, wait_seconds: int):
        """A lock file beside the login it protects, polled so that a stop or a stuck holder cannot
        hang a seat. Without a usable lock the seat fails: one failed seat is cheaper than the
        owner's Codex login."""
        import fcntl
        try:
            fd = os.open(auth.resolve().with_name(".council-refresh.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            raise PlanError(f"codex: login is due a refresh and the refresh lock is unusable ({exc})") from None
        try:
            deadline = time.monotonic() + wait_seconds
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if _stopping.is_set() or time.monotonic() > deadline:
                        raise PlanError(f"codex: waited {wait_seconds}s for another token refresh") from None
                    time.sleep(0.1)
            yield
        finally:
            os.close(fd)              # also releases the lock

    def _run_codex(self, tool_path, route, auth, entry, system_text, user_text) -> str:
        with self._codex_home(auth) as (root, cwd, home):
            (root / "system.txt").write_text(system_text, encoding="utf-8")
            (root / "catalog.json").write_text(json.dumps({"models": [entry]}), encoding="utf-8")
            argv = [tool_path, "exec", "--json", "--ephemeral", "--ignore-user-config", "--ignore-rules",
                    "--skip-git-repo-check", "--sandbox", "read-only", "--color", "never",
                    "-m", route.model, *self._codex_flags(root, effort=route.effort), "-"]
            done = self._call("codex", route.timeout, argv, input=user_text,
                              env=self._child_env(tool_path, CODEX_HOME=str(home)), cwd=cwd)
        return self._read_codex(done)

    def _read_codex(self, done) -> str:
        text = failed = last_error = None
        used_tools = []
        for event in _json_lines(done.stdout):
            kind = event.get("type")
            if kind in ("item.started", "item.completed"):
                item = event.get("item") or {}
                if item.get("type") == "agent_message":
                    text = item.get("text")
                elif item.get("type") not in _CODEX_PLAIN_ITEMS:
                    used_tools.append(str(item.get("type")))
            elif kind == "turn.failed":
                failed = (event.get("error") or {}).get("message") or "turn failed"
            elif kind == "error":
                last_error = event.get("message")
        if used_tools:
            raise PlanError(f"codex: child used a tool ({', '.join(sorted(set(used_tools)))}); reply refused")
        if failed or done.returncode != 0:
            raise self._failure("codex", failed or last_error or done.stderr or f"exit {done.returncode}")
        if not str(text or "").strip():
            raise PlanError("codex: empty reply")
        return text


    # --- agy ------------------------------------------------------------------------------

    def _agy(self, tool_path, route, system_text, user_text) -> str:
        if self._agy_stopped:
            raise PlanError(self._agy_stopped)
        with _workspace() as (_root, cwd):
            agents = Path(cwd) / ".agents" / "agents"
            agents.mkdir(parents=True)
            (agents / f"{_AGY_AGENT}.md").write_text(_AGY_AGENT_HEAD + system_text, encoding="utf-8")
            argv = [tool_path, "--model", route.model, "--agent", _AGY_AGENT,
                    "--input-format", "stream-json", "--output-format", "stream-json",
                    "--disable-slash-commands", "--settings", json.dumps(_AGY_SETTINGS),
                    "--print-timeout", f"{max(1, route.timeout - _AGY_STOP_EARLY)}s"]
            message = json.dumps({"event": "user", "message": {"content": user_text}}) + "\n"
            env = self._child_env(tool_path)
            try:
                done = self._call("agy", route.timeout, argv, input=message, env=env, cwd=cwd)
            except PlanError as exc:
                events = list(_json_lines(getattr(exc, "output", None)))
                self._forget_agy(tool_path, events, env, cwd)
                self._check_agy(events, route)        # a tool that hangs must not pass for a slow reply
                raise CallMoved(str(exc)) from None
            events = list(_json_lines(done.stdout))
            self._forget_agy(tool_path, events, env, cwd, started=not _LOGIN_WORDS.search(done.stderr or ""))
        return self._read_agy(done, events, route)

    def _forget_agy(self, tool_path, events, env, cwd, *, started=True) -> None:
        """agy keeps every conversation on disk and has no switch for it. Delete this one: its own
        `clean` leaves the transcript in brain/, so that folder goes too. A copy that stays behind
        never changes the review, but it is said."""
        if not started and not any(e.get("conversation_id") for e in events):      # signed out: no session
            return
        home = Path(env.get("HOME") or "~").expanduser() / _AGY_HOME
        try:
            found = str(uuid.UUID(str(next(e["conversation_id"] for e in events if e.get("conversation_id")))))
            cleaned = self._call("agy", _DEBUG_TIMEOUT, [tool_path, "conversations", "clean", "--yes", found],
                                 input="", env=env, cwd=cwd).returncode == 0
            transcript = home / "brain" / found
            shutil.rmtree(transcript, ignore_errors=True)
            if cleaned and not transcript.exists():
                return
        except (StopIteration, ValueError, PlanError):
            pass
        print(f"council: agy may have kept a copy of this call under {home}; it could not be deleted.", file=sys.stderr)

    def _check_agy(self, events, route) -> None:
        """What the child did and who it was, whatever the reply says. A wrong answer here is a changed
        tool, so no later seat is sent to it and the seat fails where a person sees it."""
        init = _last_event(events, "init")
        steps = {str((e.get("step_update") or {}).get("step_type")) for e in events if e.get("event") == "step_update"}
        if steps - set(_AGY_PLAIN_STEPS):
            self._agy_stopped = f"agy: child used a tool ({', '.join(sorted(steps - set(_AGY_PLAIN_STEPS)))}); reply refused"
        elif init and (init.get("agent"), init.get("model")) != (_AGY_AGENT, route.model):
            self._agy_stopped = (f"agy: ran agent {init.get('agent')!r} on model {init.get('model')!r}, not the "
                                 "locked-down seat it was asked for; reply refused")
        if self._agy_stopped:
            raise PlanError(self._agy_stopped)

    def _read_agy(self, done, events, route) -> str:
        self._check_agy(events, route)
        result = _last_event(events, "result")
        reason = result.get("finished_reason")
        if reason == "print_timeout":         # agy calls this a success, with half a reply or none
            raise CallMoved(f"agy: timed out after {max(1, route.timeout - _AGY_STOP_EARLY)}s")
        if done.returncode != 0 or result.get("status") != "SUCCESS" or reason:
            raise self._failure("agy", result.get("error") or done.stderr or reason or f"exit {done.returncode}",
                                other=CallMoved)
        if not _last_event(events, "init"):
            raise PlanError("agy: no setup report in the reply, so its isolation cannot be proved; refused")
        text = str(result.get("response") or "")
        if not text.strip():
            raise CallMoved("agy: empty reply")
        return text


# --- one run ---------------------------------------------------------------------------------

def _failure_text(reason: str) -> str:
    return f"council: could not finish: {reason}. This is not a passed review."


def log_run(record: dict) -> None:
    """One line in the run log, one write, append only. Never prompts, diffs, errors or keys.
    Failing to log must never change a review."""
    try:
        path = Path(os.environ.get(LOG_ENV) or DEFAULT_LOG).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    except (OSError, TypeError, ValueError):
        print("council: could not write the run log; the result is not affected.", file=sys.stderr)


@dataclass
class SeatRow:
    label: str
    where: str
    error: str | None = None
    is_seat: bool = True

    @property
    def failed(self) -> bool:
        return self.error is not None


@dataclass
class RunReport:
    """What one run did, for the banner and the log."""
    panel: str
    rows: list
    families: list          # the model families whose answers this report really rests on
    out: dict = field(default_factory=dict)    # tool -> why its calls went to another plan
    moved: list = field(default_factory=list)  # why single calls went to their fallback
    held: list = field(default_factory=list)   # why a tool this panel names was not used, by choice
    chair_failed: bool = False
    incomplete: str | None = None   # why this run is not a usable result; None when it is


class RunClient:
    """One command's client: the plan client, plus a record of which tool and model gave each answer.
    Engine, chair, router and gate see one ordinary client."""

    def __init__(self, plans: PlanClient, *, command: str = "", now=None):
        self.plans = plans
        self.command = command
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self._asked: dict[tuple, str] = {}         # (model, system) -> "tool/model" asked first
        self._answered: dict[tuple, dict] = {}     # the same key -> every "tool/model" that answered, in order

    def prepare(self) -> str | None:
        """A failure message when the run cannot start at all, else None."""
        if not self.plans.available_tools():
            log_run(self._log_record(panel=None, seats={}, ok=0, failed=0, chair_ok=False))
            return _failure_text("neither the claude nor the codex command was found")
        return None

    def complete(self, model, system, user, **kwargs):
        route = next(iter(self.plans.chain(model)), None)
        with self._lock:                       # what was asked, until an answer says who gave it
            self._asked.setdefault((model, system), route.label if route else "no route")
        text, used = self.plans.answer(model, system, user, **kwargs)
        with self._lock:
            self._answered.setdefault((model, system), {})[used.label] = True
        return text

    def _where(self):
        """(model, system) and who answered it. A sweep asks one seat many times, so a plan that ran
        out half way gives "codex/x + claude/y"."""
        with self._lock:
            return [(key, " + ".join(self._answered.get(key) or [asked])) for key, asked in self._asked.items()]

    def _where_seat(self, member) -> str | None:
        # The engine adds an output format after the persona; two seats on one model differ by persona.
        return next((where for (model, system), where in self._where()
                     if model == member.model and system.startswith(member.system)), None)

    def _where_model(self, model) -> str | None:
        found = [where for (m, _system), where in self._where() if m == model]
        return found[-1] if found else None

    def relabel(self, panel, results) -> None:
        """Show the model that really answered, in the raw panel and to the chair."""
        members = {m.name: m for m in panel.members}
        for result in results:
            member = members.get(result.member)
            result.model = (self._where_seat(member) if member else None) or result.model

    def report(self, panel, results, *, chair_model, chair_error: str | None, router_model=None,
               incomplete: str | None = None) -> RunReport:
        rows = []
        router_where = self._where_model(router_model) if router_model else None
        if router_where:
            rows.append(SeatRow("Router", router_where, is_seat=False))
        members = {m.name: m for m in panel.members}
        for result in results:
            member = members.get(result.member)
            where = (self._where_seat(member) if member else None) or result.model
            rows.append(SeatRow(result.member, where, error=result.error or None))
        rows.append(SeatRow("Chair", self._where_model(chair_model) or "not reached",
                            error=chair_error, is_seat=False))
        answered = [row for row in rows if not row.failed and row.label != "Router" and row.where != "not reached"]
        families = list(dict.fromkeys(_family(where) for row in answered for where in row.where.split(" + ")))
        return RunReport(panel=panel.name, rows=rows, families=families, out=dict(self.plans.out),
                         moved=list(self.plans.moved), held=self._held(panel),
                         chair_failed=chair_error is not None,
                         incomplete=incomplete or _why_incomplete(rows, chair_error))

    def _held(self, panel) -> list[str]:
        first = {route.tool for route in (self.plans.config.route(m.model) for m in panel.members) if route}
        return [f"{_FAMILIES[tool]} was not used: {why}" for tool, why in self.plans.held.items() if tool in first]

    def _log_record(self, *, panel, seats, ok, failed, chair_ok) -> dict:
        return {"time": self._now().isoformat(timespec="seconds"), "command": self.command, "panel": panel,
                "seats": seats, "ok": ok, "failed": failed, "chair_ok": chair_ok, "out": sorted(self.plans.out)}

    def finish(self, report: RunReport) -> str | None:
        """Write the log row. Returns the failure message when this run is not a usable result."""
        seats = [row for row in report.rows if row.is_seat]
        failed = sum(row.failed for row in seats)
        log_run(self._log_record(panel=report.panel, seats={row.label: row.where for row in report.rows},
                                 ok=len(seats) - failed, failed=failed, chair_ok=not report.chair_failed))
        return _failure_text(report.incomplete) if report.incomplete else None


def _why_incomplete(rows, chair_error: str | None) -> str | None:
    """All seats down, at least half down (the same bar run_pr_review fails closed on), or no
    chair. Exit codes keep their meaning, so none of these may read as a pass."""
    seats = [row for row in rows if row.is_seat]
    failed = sum(row.failed for row in seats)
    if not seats:
        return "the panel has no seats"
    if failed == len(seats):
        return f"all {failed} seats failed"
    if failed * 2 >= len(seats):
        return f"{failed} of {len(seats)} seats failed"
    return f"the chair failed ({chair_error})" if chair_error is not None else None


def _family(where: str) -> str:
    """"codex/gpt-6.1-terra" -> OpenAI. An unknown name stays as it is."""
    tool = where.partition("/")[0]
    return _FAMILIES.get(tool, tool)


@contextlib.contextmanager
def child_cleanup():
    """Children run in their own sessions, so a signal aimed at council does not reach them, and
    SIGTERM kills Python without running a finally block. Ctrl-C would also wait on the seat
    threads, which wait on the children. So a signal stops the children first, then the run."""
    def stop(signum, _frame):
        _stop_children()
        if getattr(_spawn_state, "active", False):
            _spawn_state.signum = signum        # run_child finishes listing the child, then exits
        else:
            raise SystemExit(128 + signum)

    previous = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            previous[sig] = signal.signal(sig, stop)
    try:
        yield
    finally:
        _stop_children()
        _stopping.clear()
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _stop_children() -> None:
    _stopping.set()
    with _live_lock:
        procs = list(_live)
    for proc in procs:
        _kill_group(proc)


@contextlib.contextmanager
def _workspace(keep=lambda: False):
    """A private temp directory holding one empty `cwd`, gone afterward whatever happened, unless
    `keep` says a file in it must survive."""
    root = Path(tempfile.mkdtemp(prefix="council-run-"))
    try:
        cwd = root / "cwd"
        cwd.mkdir()
        yield root, str(cwd)
    finally:
        if not keep():
            shutil.rmtree(root, ignore_errors=True)


def _replace_private(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".council-tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def _codex_refresh_due(auth: Path) -> bool:
    """Is this login near the age where Codex refreshes it? Unknown counts as yes: the price of a
    wrong yes is one seat running before the others."""
    try:
        last = json.loads(auth.read_text())["last_refresh"]
        when = datetime.fromisoformat(re.sub(r"(\.\d{6})\d*", r"\1", str(last)).replace("Z", "+00:00"))
        return datetime.now(timezone.utc) - when > timedelta(days=_CODEX_REFRESH_DAYS)
    except (OSError, ValueError, KeyError, TypeError):
        return True


def _message_text(item: dict) -> str:
    content = item.get("content")
    if isinstance(content, list):
        return "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return str(content)


def _json_lines(stdout):
    for line in str(stdout or "").splitlines():
        with contextlib.suppress(ValueError):
            event = json.loads(line)
            if isinstance(event, dict):
                yield event


def _last_event(events, kind) -> dict:
    """The last agy event of this kind. Each one carries its content under its own name."""
    found = [e.get(kind) for e in events if e.get("event") == kind]
    return found[-1] if found and isinstance(found[-1], dict) else {}


def _tool_names(tools) -> list[str]:
    names = []
    for tool in tools:
        name = str(tool.get("name") or tool.get("type"))
        names += [f"{name}.{sub}" for sub in _tool_names(tool["tools"])] if tool.get("tools") else [name]
    return names
