"""Sort captured messages before any model runs: drop, ignore, or look."""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFAULT_PATH = Path(__file__).with_name("rules.toml")
ACTIONS = ("ignore", "look")
CHECK_SOURCE = "alert-watch-check"


@dataclass(frozen=True)
class Rule:
    name: str
    action: str
    source: str | None
    text: str | None


def load_rules(path: Path | None = None) -> list[Rule]:
    raw = tomllib.loads(Path(path or DEFAULT_PATH).read_text(encoding="utf-8"))
    rules = []
    for r in raw.get("rule") or []:
        rule = Rule(name=str(r["name"]), action=str(r["action"]),
                    source=r.get("source"), text=r.get("text"))
        if rule.action not in ACTIONS:
            raise ValueError(f"alert-watch rule {rule.name!r}: action must be one of {ACTIONS}")
        if not rule.source and not rule.text:
            raise ValueError(f"alert-watch rule {rule.name!r}: needs a source or a text pattern")
        for pattern in (rule.source, rule.text):
            if pattern:
                re.compile(pattern)
        rules.append(rule)
    return rules


def is_own_source(source: str) -> bool:
    return source.startswith("alert-watch") and source != CHECK_SOURCE


# A watchdog page (watchdog/run-watchdog.sh): its header, the direct path's footer,
# and one line per issue, "[WARN] <check>: ..." (direct) or "<emoji> <check>: ..."
# (the investigator's message). Indented lines are that issue's details.
_WATCHDOG_SOURCE = re.compile(r"run-watchdog\.sh|watchdog\.run\b")
_WATCHDOG_HEADER = re.compile(r"^(?:\S{1,3}\s+)?Watchdog\b|^\(sent without the AI investigator")
_WATCHDOG_ISSUE = re.compile(r"^(?:\[[A-Z]+\]\s+|\S{1,3}\s+)?([\w.:-]+):\s")


def watchdog_only_about_alert_watch(source: str, text: str) -> bool:
    """A watchdog page whose every issue is the `alertwatch` check. A run on it
    cannot help (alert-watch would be explaining itself, 2026-12-06: one failure
    became three messages), so it is not looked at. Any other line, or any other
    check, and it is looked at as before."""
    if not _WATCHDOG_SOURCE.search(source):
        return False
    issues = 0
    for line in text.splitlines():
        if not line.strip() or line[:1].isspace() or _WATCHDOG_HEADER.match(line.strip()):
            continue
        m = _WATCHDOG_ISSUE.match(line.strip())
        if not m or m.group(1) != "alertwatch":
            return False
        issues += 1
    return issues > 0


def classify(entry: dict, rules: list[Rule]) -> tuple[str, str]:
    source = str(entry.get("source") or "")
    text = str(entry.get("text") or "")
    if is_own_source(source):
        return "drop", "own-source"
    if watchdog_only_about_alert_watch(source, text):
        return "ignore", "watchdog-about-alert-watch"
    for rule in rules:
        if rule.source and not re.search(rule.source, source):
            continue
        if rule.text and not re.search(rule.text, text, re.IGNORECASE | re.MULTILINE):
            continue
        return rule.action, rule.name
    return "look", "default"
