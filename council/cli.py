from __future__ import annotations
import argparse
import os
import sys
import time
from importlib.metadata import PackageNotFoundError, version as _pkg_version
from pathlib import Path

from . import __version__, plans
from .config import load_panels, Settings, truncate, resolve_budget, chair_for
from .engine import run_panel
from .files import text_files
from .router import pick_panel
from .synthesize import synthesize
from .render import render_markdown, render_run_banner, render_terminal


def _build_client(cmd: str, settings, paths=()):
    """The client for one real command, on the owner's plans. `paths` are the files it will read: they
    and the working directory decide if this work may go to Google."""
    config = plans.PlanConfig.from_settings(settings)
    google_ok = plans.google_allowed_for(config, os.getcwd(), paths)
    return plans.RunClient(plans.PlanClient(config, google_ok=google_ok), command=cmd)


def _input_paths(args) -> list[str]:
    """Every file or directory this command was told to read. `-` is stdin."""
    found = [getattr(args, "path", None), *(getattr(args, "file", None) or []), *(getattr(args, "files", None) or [])]
    return [p for p in found if p and p != "-"]


def _gather_context(question: str, files: list[str], cap: int) -> str:
    parts = [question] if question else []
    for fp in files or []:
        if fp == "-":
            parts.append("--- stdin ---\n" + sys.stdin.read())
        else:
            try:
                parts.append(f"--- {fp} ---\n" + Path(fp).read_text(errors="ignore"))
            except OSError as e:
                print(f"error: cannot read --file {fp}: {e}", file=sys.stderr)
                raise SystemExit(2)
    return truncate("\n\n".join(parts), cap)


def _read_for_review(path_arg: str, cap: int) -> str:
    """Read a file or directory into review text. Skips dotfiles (.env/.git),
    binary and unreadable files, and enforces the byte budget DURING collection
    so a huge tree can't build a giant string before truncation."""
    parts, used = [], 0
    for f in text_files(Path(path_arg)):
        try:
            # Bounded read: never pull more than the whole budget from one file,
            # so a single multi-GB file can't exhaust memory before truncation.
            with open(f, "r", errors="ignore") as fh:
                content = fh.read(cap + 1)
        except OSError:
            continue
        chunk = f"--- {f} ---\n{content}"
        parts.append(chunk)
        used += len(chunk.encode("utf-8", errors="ignore"))
        if used >= cap:
            parts.append(f"\n... [stopped collecting at {cap} bytes] ...")
            break
    return "\n\n".join(parts)


def _jev_shadow_section(review_text: str, path, clock=time.monotonic):
    """Display-only Jev signals for `council review` (council/signals.py). Returns a
    function for _run to call AFTER the chair has answered and the review is printed, so
    nothing here can reach the panel, the chair or the review text. It never raises and
    never changes the exit code: any failure means "no section", which is today's output.
    The whole step shares ONE time budget: the git probes that decide the scope count too."""
    def section(results, syn, panel_name) -> str:
        try:
            import os
            started = clock()
            from . import jev, signals
            from .gate import risk_tier
            from .render import render_jev_shadow
            from .routing import changed_paths, split_diff_by_type
            if not jev.shadow_enabled(os.environ):
                return ""
            repo = jev.scope_repo(os.getcwd(), path)
            if repo is None:                       # out of scope, or a repo we cannot name
                return ""
            sys.stdout.flush()                     # the review is out before Jev is asked anything
            # The gate's tier, computed as run_pr_review does (code slice of a diff). It only
            # labels a linked finding as eligible or not; without a diff there is no label.
            code_paths = changed_paths(split_diff_by_type(review_text)[0])
            sig = signals.collect(repo, results, syn, environ=os.environ, panel=panel_name,
                                  tier=risk_tier(code_paths) if code_paths else None,
                                  budget_seconds=signals.BUDGET_SECONDS - (clock() - started))
            return render_jev_shadow(sig) if sig is not None else ""
        except Exception:  # noqa: BLE001 - shadow mode must never break a review
            return ""
    return section


def _sweep_jev_repo(path):
    """The swept repository's name, for the scope rule of the display-only Jev note. One
    `council sweep` call walks one path, so the path names the repo. None (no Jev) when the
    shadow is off, or the path is not inside a git repository."""
    try:
        import os
        from . import jev
        return jev.repo_name(path) if jev.shadow_enabled(os.environ) else None
    except Exception:  # noqa: BLE001
        return None


def _start_run(client):
    """(the run's client or None for a plain test client, an exit code when the run cannot start)."""
    if not isinstance(client, plans.RunClient):
        return None, None
    problem = client.prepare()
    if problem:
        print(problem, file=sys.stderr)
        return client, plans.EXIT_INCOMPLETE
    return client, None


def _finish_run(run, report) -> int:
    problem = run.finish(report)
    if problem:
        print(problem, file=sys.stderr)
        return plans.EXIT_INCOMPLETE
    return 0


def _run(context, panel_name, settings, panels, client, rigor, fmt, *, task_type="chat", shadow=None):
    run, stopped = _start_run(client)
    if stopped is not None:
        return stopped
    router_model = settings.router_model if panel_name is None else None
    if panel_name is None:
        panel_name = pick_panel(context, panels, client,
                                router_model=settings.router_model,
                                default=settings.default_panel, task_type=task_type,
                                max_completion_tokens=settings.router_max_completion_tokens)
    if panel_name not in panels:
        print(f"error: unknown panel '{panel_name}'. Available: "
              f"{', '.join(panels)}.", file=sys.stderr)
        raise SystemExit(2)
    panel = panels[panel_name]
    rigor = rigor or panel.default_rigor
    # --rigor now buys something beyond rendering: `deep` gets a bigger output
    # ceiling for both the seats and the chair (see [settings.rigor.deep]).
    budget = resolve_budget(settings, panel, rigor)
    results = run_panel(panel, context, client, task_type=task_type, budget=budget)
    if run:
        run.relabel(panel, results)
    syn = synthesize(context, results, client, chair_model=chair_for(settings, panel),
                     task_type=task_type, max_completion_tokens=budget.chair)
    render = render_markdown if fmt == "md" else render_terminal
    report = None
    if run:
        report = run.report(panel, results, chair_model=chair_for(settings, panel),
                            chair_error=syn.error, router_model=router_model)
        print(render_run_banner(report, fmt) + "\n")
    print(f"[panel: {panel_name} · rigor: {rigor}]\n")
    print(render(context[:120], syn, results, rigor=rigor))
    if shadow is not None:                         # `review` only; display and log, nothing else
        try:
            section = shadow(results, syn, panel_name)
            if section:
                print("\n" + section)
        except Exception:  # noqa: BLE001 - not even a closed pipe may change the review's exit code
            pass
    return _finish_run(run, report) if report else 0


def main(argv=None, *, _settings: Settings = None, _panels=None, _client=None) -> int:
    p = argparse.ArgumentParser(prog="council")
    try:
        package_version = _pkg_version("council")
    except PackageNotFoundError:
        package_version = __version__
    p.add_argument("--version", action="version", version=f"%(prog)s {package_version}")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("ask", help="ask the council a question")
    a.add_argument("question")
    a.add_argument("--panel"); a.add_argument("--file", action="append")
    a.add_argument("--rigor", choices=["daily", "deep"]); a.add_argument("--format", default="term")
    a.add_argument("--panels")

    r = sub.add_parser("review", help="review a file / dir / diff")
    r.add_argument("path", nargs="?")
    r.add_argument("--diff", action="store_true")
    r.add_argument("--panel", default=None)
    r.add_argument("--rigor", choices=["daily", "deep"]); r.add_argument("--format", default="term")
    r.add_argument("--panels")

    c = sub.add_parser("compare", help="rank N candidate solutions, pick a winner")
    c.add_argument("--task", required=True, help="what the candidates are trying to do")
    c.add_argument("files", nargs="+", help="two or more candidate files")
    c.add_argument("--panel", default="code-review")
    c.add_argument("--format", default="term"); c.add_argument("--panels")

    sw = sub.add_parser("sweep", help="repo-wide security sweep")
    sw.add_argument("path", help="file or directory to sweep")
    sw.add_argument("--panel", default="red-team")
    sw.add_argument("--max-chunks", type=int, default=10)
    sw.add_argument("--min-conf", type=int, default=7)
    sw.add_argument("--format", default="term"); sw.add_argument("--panels")

    sub.add_parser("panels", help="list councils").add_argument("--panels", nargs="?")

    args = p.parse_args(argv)

    if _settings is not None:
        settings, panels, client = _settings, _panels, _client
    else:
        (settings, panels), client = load_panels(getattr(args, "panels", None)), None

    if args.cmd == "panels":
        for name, panel in panels.items():
            seats = ", ".join(m.name for m in panel.members)
            print(f"{name:14} {panel.description}\n{'':14} seats: {seats}")
        return 0

    # ask / review / compare / sweep actually call a model — build the client now.
    if client is None:
        if os.environ.get("BACKLOG_RUN") == "1":     # the runner reviews the work itself, outside the session
            print("council: refused inside a backlog-run worker session (BACKLOG_RUN=1).", file=sys.stderr)
            return 2
        client = _build_client(args.cmd, settings, _input_paths(args))
        with plans.child_cleanup():
            return _dispatch(args, settings, panels, client)
    return _dispatch(args, settings, panels, client)


def _dispatch(args, settings, panels, client) -> int:
    def judge_stdin(text):
        """The folder says nothing about piped text, so it goes to Google only when it is a diff of this repository."""
        if isinstance(client, plans.RunClient) and not plans.diff_is_from(os.getcwd(), text):
            client.plans.hold_google("the text on stdin is not a git diff of this repository")

    if args.cmd == "ask":
        if "-" in (args.file or []):
            judge_stdin("")
        ctx = _gather_context(args.question, args.file, settings.byte_cap)
        return _run(ctx, args.panel, settings, panels, client, args.rigor, args.format,
                    task_type="ask")

    if args.cmd == "review":
        import subprocess
        explicit_path = False
        if args.diff:
            try:
                proc = subprocess.run(["git", "diff"], capture_output=True,
                                      text=True, timeout=60)
            except subprocess.TimeoutExpired:
                print("error: `git diff` timed out", file=sys.stderr)
                return 2
            if proc.returncode != 0:
                print(f"error: `git diff` failed: {proc.stderr.strip()}", file=sys.stderr)
                return 2
            text = proc.stdout
        elif args.path == "-" or args.path is None:
            text = sys.stdin.read()
            judge_stdin(text)
        else:
            explicit_path = True
            text = _read_for_review(args.path, settings.byte_cap)
        if not text.strip():
            # An explicit path that matched nothing is likely an operator typo —
            # fail (exit 2) instead of silently passing. A clean `git diff` /
            # empty stdin is legitimately "nothing to do" → exit 0.
            if explicit_path:
                print(f"error: nothing readable to review at '{args.path}'.", file=sys.stderr)
                return 2
            print("Nothing to review (empty diff / no input).", file=sys.stderr)
            return 0
        ctx = truncate(f"Review this:\n\n{text}", settings.byte_cap)
        panel_name = args.panel
        if panel_name is None:
            # auto-pick by target: a single doc file -> spec-review; otherwise code-review.
            # (dirs / --diff / stdin span many files; the CI front-end splits those.)
            from .routing import classify_path
            if not args.diff and args.path not in (None, "-") and Path(args.path).is_file() \
                    and classify_path(args.path) == "doc":
                panel_name = "spec-review"
            else:
                panel_name = "code-review"
        return _run(ctx, panel_name, settings, panels, client, args.rigor, args.format,
                    shadow=_jev_shadow_section(text, args.path if explicit_path else None))

    if args.cmd == "compare":
        from .compare import run_compare
        if len(args.files) < 2:
            print("error: compare needs at least two candidate files.", file=sys.stderr)
            return 2
        if args.panel not in panels:
            print(f"error: unknown panel '{args.panel}'. Available: "
                  f"{', '.join(panels)}.", file=sys.stderr)
            return 2
        candidates, seen = [], {}
        for fp in args.files:
            try:
                text = Path(fp).read_text(errors="ignore")
            except OSError as e:
                print(f"error: cannot read {fp}: {e}", file=sys.stderr)
                return 2
            label = Path(fp).name
            if label in seen:  # disambiguate duplicate basenames
                seen[label] += 1
                label = f"{label}#{seen[label]}"
            else:
                seen[label] = 1
            candidates.append((label, truncate(text, settings.byte_cap // len(args.files))))
        run, stopped = _start_run(client)
        if stopped is not None:
            return stopped
        cmp_panel = panels[args.panel]
        res = run_compare(args.task, candidates, cmp_panel, client,
                          chair_model=chair_for(settings, cmp_panel),
                          budget=resolve_budget(settings, cmp_panel,
                                                cmp_panel.default_rigor),
                          on_votes=(lambda votes: run.relabel(cmp_panel, votes)) if run else None)
        from .render import render_comparison
        report = None
        if run:
            report = run.report(cmp_panel, res.votes, chair_model=chair_for(settings, cmp_panel),
                                chair_error=res.error or (None if res.winner else "it named no winner"))
            print(render_run_banner(report, args.format) + "\n")
        print(f"[compare · panel: {args.panel} · {len(candidates)} candidates]\n")
        print(render_comparison(args.task, res))
        return _finish_run(run, report) if report else 0

    if args.cmd == "sweep":
        from .sweep import chunk_repo, run_sweep
        from .render import render_sweep
        if args.panel not in panels:
            print(f"error: unknown panel '{args.panel}'. Available: "
                  f"{', '.join(panels)}.", file=sys.stderr)
            return 2
        chunks, dropped = chunk_repo(args.path, cap=settings.byte_cap,
                                     max_chunks=args.max_chunks)
        if not chunks:
            print(f"Nothing to scan at '{args.path}'.")
            return 0
        run, stopped = _start_run(client)
        if stopped is not None:
            return stopped
        sweep_panel = panels[args.panel]
        report = run_sweep(chunks, sweep_panel, client,
                           chair_model=chair_for(settings, sweep_panel), min_conf=args.min_conf,
                           budget=resolve_budget(settings, sweep_panel,
                                                 sweep_panel.default_rigor),
                           jev_repo=_sweep_jev_repo(args.path))
        report.dropped = dropped
        done = None
        if run:
            unread = f"{len(report.unread)} of {len(chunks)} files were not reviewed" if report.unread else None
            done = run.report(sweep_panel, report.seats, chair_model=chair_for(settings, sweep_panel),
                              chair_error=report.error, incomplete=unread)
            print(render_run_banner(done, "term") + "\n")
        print(f"[sweep · panel: {args.panel} · {report.chunks_scanned} files]\n")
        print(render_sweep(args.path, report))
        return _finish_run(run, done) if done else 0

    return 1


if __name__ == "__main__":  # `python -m council.cli ...` runs the same as the console script
    raise SystemExit(main())
