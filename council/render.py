from __future__ import annotations
from .models import Finding, MemberResult, Synthesis, ComparisonResult, SweepReport

_MIN_CONF = {"daily": 8, "deep": 2}


def gate_findings(findings: list[Finding], *, rigor: str):
    """Return (shown, demoted). Critical always shown. daily: >=8 shown, 5-7 demoted,
    <5 dropped. deep: >=2 shown (treat 2-7 as tentative), <2 dropped."""
    shown, demoted = [], []
    floor = _MIN_CONF.get(rigor, 8)
    for f in findings:
        if f.severity == "critical" or f.confidence >= floor:
            shown.append(f)
        elif rigor == "daily" and f.confidence >= 5:
            demoted.append(f)
        # else dropped
    return shown, demoted


def _finding_line(f: Finding, tentative=False) -> str:
    tag = " _(tentative)_" if (tentative or f.confidence < 8) else ""
    return f"- `{f.severity}` (c{f.confidence}) {f.point}{tag}"


def render_markdown(question: str, syn: Synthesis, results: list[MemberResult],
                    *, rigor: str = "daily") -> str:
    out = ["## Council", "", f"**Question:** {question}", ""]
    out += [f"### Recommendation (confidence {syn.confidence}/10)", "", syn.recommendation, ""]
    if syn.blocking_findings:
        out += [f"### 🚫 Blocking findings ({len(syn.blocking_findings)}) — chair-confirmed, gate the merge", ""]
        for b in syn.blocking_findings:
            sev = f"`{b.severity}` " if b.severity else ""
            why = f" — _{b.why}_" if b.why else ""
            out.append(f"- {sev}{b.point}{why}")
        out.append("")
    if syn.consensus:
        out += ["**Consensus:**"] + [f"- {c}" for c in syn.consensus] + [""]
    if syn.cross_panel_themes:
        out += ["**Cross-panel themes:**"] + [f"- {t}" for t in syn.cross_panel_themes] + [""]
    for d in syn.disagreements:
        out += [f"**Disagreement — {d.topic}** _({d.type})_", f"- positions: {d.positions}"]
        if d.type == "user-challenge":
            out += [f"- what we might be missing: {d.what_we_might_miss}",
                    f"- if we're wrong, the cost is: {d.if_wrong_cost}"]
        elif d.resolution:
            out += [f"- chair's call: {d.resolution}"]
        out += [""]
    out += ["---", "", "<details><summary>Raw panel</summary>", ""]
    for r in results:
        out += [f"#### {r.member} · {r.model} — {r.stance}", "", f"_{r.headline}_", ""]
        if r.error:
            out += [f"_errored: {r.error}_", ""]
            continue
        shown, demoted = gate_findings(r.findings, rigor=rigor)
        out += [_finding_line(f) for f in shown]
        if demoted:
            out += ["", "<sub>lower-confidence:</sub>"] + [_finding_line(f, True) for f in demoted]
        if r.suggestions:
            out += [""] + [f"- _(suggestion)_ {s}" for s in r.suggestions]
        out += [""]
    out += ["</details>"]
    return "\n".join(out)


def render_terminal(question: str, syn: Synthesis, results: list[MemberResult],
                    *, rigor: str = "daily") -> str:
    # Reuse markdown; terminals render it fine. Strip the <details> wrappers.
    md = render_markdown(question, syn, results, rigor=rigor)
    return md.replace("<details><summary>Raw panel</summary>", "── Raw panel ──").replace("</details>", "")


def render_comparison(task: str, res: ComparisonResult) -> str:
    """Render a `council compare` result: winner + rationale on top, the chair's
    ranking and grafts, then each panelist's independent vote below."""
    out = ["## Council — compare", "", f"**Task:** {task}", ""]
    if res.error:
        out += [f"_comparison unavailable: {res.error}_", "", "── Raw votes ──", ""]
    else:
        out += [f"### Winner: {res.winner}  (confidence {res.confidence}/10)", "",
                res.rationale, ""]
        if res.ranking:
            out += [f"**Ranking:** {' > '.join(res.ranking)}", ""]
        if res.grafts:
            out += ["**Graft from the runners-up:**"] + [f"- {g}" for g in res.grafts] + [""]
        out += ["── Panel votes ──", ""]
    for v in res.votes:
        if v.error:
            out += [f"#### {v.member} · {v.model} — errored", f"_{v.error}_", ""]
            continue
        out += [f"#### {v.member} · {v.model} — pick: {v.pick}",
                f"ranking: {' > '.join(v.ranking)}" if v.ranking else "",
                f"_{v.rationale}_", ""]
    return "\n".join(out)


def render_sweep(path: str, rep: SweepReport) -> str:
    """Render a `council sweep` report: chair summary on top, findings worst-first,
    and an explicit coverage line (scanned / dropped — never a silent cap)."""
    out = ["## Council — security sweep", "", f"**Target:** {path}", ""]
    out += [f"### Summary", "", rep.summary, ""]
    if rep.error:
        out += [f"_summary error: {rep.error}_", ""]
    if rep.findings:
        out += [f"### Findings ({len(rep.findings)})", ""]
        for f in rep.findings:
            loc = ", ".join(f.locations)
            src = ", ".join(f.sources)
            out.append(f"- `{f.severity}` (c{f.confidence}) {f.point}  "
                       f"_— {loc} · raised by {src}_")
        out.append("")
    else:
        out += ["_No findings above the confidence gate._", ""]
    out += [f"---", f"Coverage: scanned {rep.chunks_scanned} file(s); "
            f"{rep.dropped} eligible file(s) dropped by the chunk cap."]
    if rep.unread:
        out.append(f"**NOT reviewed** (the seats failed): {', '.join(rep.unread)}")
    out += _sweep_jev_note(rep)
    return "\n".join(out)


def _sweep_jev_note(rep: SweepReport) -> list[str]:
    """Shadow note, only when Jev grouped something. It goes after the coverage line and no
    line starts with "- ": security-sweep.sh counts those lines as findings and cuts its
    phone summary at the "### Findings" header."""
    try:
        groups = (rep.jev_shadow or {}).get("groups") or []
        parts = []
        for g in groups:
            score = f"{g['p_min']:.2f}" if g["p_min"] == g["p_max"] else f"{g['p_min']:.2f} to {g['p_max']:.2f}"
            parts.append(" + ".join(f"finding {n}" for n in g["findings"]) + f" ({score})")
        if not parts:
            return []
        return ["", "### Jev shadow note (display only; the findings above are unchanged)",
                "Jev would also group: " + "; ".join(parts) + ". Numbers count the findings above, from 1."]
    except Exception:  # noqa: BLE001
        return []


def render_combined(sections, *, rigor: str = "daily") -> str:
    """Render multiple review sections into one comment body.

    sections: list of (title, advisory_note, question, syn, results).
    Each section gets a header, an optional italic note, then the standard
    synthesis-on-top markdown.
    """
    out = ["# Council Review", ""]
    for title, note, question, syn, results in sections:
        out.append(f"## {title}")
        if note:
            out += ["", f"_{note}_"]
        out += ["", render_markdown(question, syn, results, rigor=rigor), ""]
    return "\n".join(out)


def render_run_banner(report, fmt: str = "md") -> str:
    """The first thing in every report, whatever the format: which seat ran on what, how much model
    spread it really had, and whether it is a usable result. A run in which a plan was out, or did not
    answer one call, says so in its first line. Printed above the council's own output, so everything that reads a saved review below it
    still reads what it always read."""
    used = ", ".join(report.families) or "none"
    if report.incomplete:
        title = "COUNCIL RUN INCOMPLETE"
    elif report.out or report.moved:
        title = "COUNCIL RUN, REDUCED PANEL"
    else:
        title = "Council run"
    lines = [f"Out: {why.rstrip('.')}. Its calls went to another plan." for _tool, why in sorted(report.out.items())]
    lines += [f"One call moved: {why}. It went to another plan." for why in report.moved]
    lines += [f"Note: {why}." for why in report.held]
    lines += [f"Model families that answered: {len(report.families)} ({used}).",
              f"Result: INCOMPLETE: {report.incomplete}. This is not a passed review." if report.incomplete
              else "Result: complete. It counts as a council review.",
              "Seats:"]
    seats = [f"{row.label}: {row.where}{' (failed)' if row.failed else ''}" for row in report.rows]
    if fmt == "md":
        mark = "⚠️ " if report.incomplete or report.out or report.moved else ""
        return "\n".join([f"> **{mark}{title}**", ">"] + [f"> {line}  " for line in lines]
                         + [f"> - {seat}" for seat in seats])
    rule = "=" * 60
    return "\n".join([f"=== {title} {rule[len(title) + 5:]}"] + lines + [f"  {seat}" for seat in seats] + [rule])


JEV_SHADOW_TITLE = "### Jev shadow signals (display only; not used by the chair or the gate)"


def _join_names(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def render_jev_shadow(sig, *, chair_status: str | None = None) -> str:
    """The shadow section for a `council.signals.JevSignals`. It names finding ids, seat
    names, labels and numbers only, so it can sit in any saved review. It always goes LAST,
    after the raw panel, so nothing that reads the review above it changes."""
    by_id = {f["id"]: f for f in sig.findings}
    out = [JEV_SHADOW_TITLE, "",
           f"_A second reading by a small model ({sig.model}). It changed nothing above. "
           f"F1.2 means seat 1, finding 2, in the order the chair saw them._", ""]
    if sig.verdict:
        line = f"- Jev reads the chair's verdict as: **{sig.verdict['label']}** ({sig.verdict['confidence']:.2f})"
        out.append(line + (f"; the chair's own review_status: {chair_status}" if chair_status else ""))
    for c in sig.clusters:
        names = [f"{fid} ({by_id.get(fid, {}).get('seat', '?')})" for fid in c["findings"]]
        score = f"{c['p_min']:.2f}" if c["p_min"] == c["p_max"] else f"{c['p_min']:.2f} to {c['p_max']:.2f}"
        out.append(f"- {_join_names(names)} look like the same problem ({score}); "
                   f"raised by {c['seats']} of {sig.seats_answered} seats")
    if not sig.clusters and sig.pairs_asked:
        out.append(f"- No two seats raised the same problem ({sig.pairs_asked} pairs checked, cut {sig.cut:.2f})")
    if sig.pairs_asked < sig.pairs_total:
        which = "the most severe first" if sig.truncated else "the rest was skipped"
        out.append(f"- Only {sig.pairs_asked} of {sig.pairs_total} finding pairs were checked, {which}")
    for link in sig.block_sources:
        head = f"- Block {link['block'] + 1} -> "
        if link["source"] == "none":
            tail = f"({link['confidence']:.2f})" if link["confidence"] is not None else "(the panel raised no findings)"
            out.append(f"{head}none of the panel findings {tail}")
            continue
        f = by_id.get(link["source"], {})
        note = {True: ", eligible at this tier", False: ", not eligible at this tier"}.get(link.get("eligible"), "")
        out.append(f"{head}{link['source']} ({f.get('seat', '?')}, {f.get('severity', '?')} c{f.get('confidence', '?')}"
                   f"{note}) ({link['confidence']:.2f})")
    if sig.errors:
        out.append(f"- {sig.errors} Jev call{'s' if sig.errors != 1 else ''} failed; those answers are missing")
    if sig.budget_exhausted:
        out.append(f"- The time budget ran out after {sig.calls} calls; the rest was skipped")
    if len(out) == 4:
        out.append("- Nothing to report")
    return "\n".join(out)
