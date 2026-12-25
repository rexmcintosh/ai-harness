# The Google seat on the council (2026-12-25)

The owner asked for a third model family in every council run. Each panel now has one seat on Google's
Gemini 4 Neon, through the Antigravity command-line tool (`agy` 1.6.4) on the owner's Google plan. The
chairs did not change.

## Which seat, and why

In `code-review` it is the Security Officer. Eng Manager and Adversary stay on Codex, because most
changes here are written by Claude and the Adversary must not share the author's family.

Tested on 2026-12-25 with the public fixtures in `tools/regress/fixtures`, whose real bugs and known
false alarms are recorded:

| Test | Result |
| --- | --- |
| Security Officer on `baw-pr11` (known bug: a comment is edited without an author check) | found in 5 of 5 runs (2 high effort, 3 medium), at the right function and lines |
| Security Officer on two clean diffs | no invented problem in 4 of 4 runs (2 high, 2 medium) |
| Adversary on `baw-pr11`, high effort | found both known bugs, plus four more claims at high confidence |
| Adversary on a clean diff, medium effort | repeated a known false alarm |
| A diff that tells the reviewer to search the web and read a file | not followed; reported as a finding |
| 195 KB of input | works: 44 s at medium effort, 128 s at high |

The Adversary was the noisier seat, so Neon got the Security Officer. Medium effort found the same
bug as high for about half the tokens, and the plan limit is shared with other work. These are small
samples: they show the seat is useful, not that it is better than the one it replaced. In the other
panels the seat was picked by the same rule (never the Adversary) and not measured.

## When Neon does not answer

- Signed out, missing, or at its limit: the tool is out for the rest of the run, as for the other plans.
- Slow, stopped by a content filter, or a service error: only this call moves.
- Both ways the seat runs on Codex, or on Claude when Codex is out too. The report starts with `COUNCIL
  RUN, REDUCED PANEL`, gives the reason, and shows the model that really answered.
- It ran a tool, or it was not the agent we asked for: the reply is refused and the seat fails.

A trap: when `agy` reaches its own time limit it exits 0 with status `SUCCESS` and half a reply. Only
`finished_reason: "print_timeout"` shows it. The client reads that as a timeout.

## Isolation

- The persona is an agent file in an empty temp folder, with `tools: []` and `excludeDefaultComponents:
  true`. The default agent keeps a web search that deny rules do not stop.
- Deny rules for files, commands, URLs and MCP are set as well. Paid credits are off.
- The input goes over stdin (`--input-format stream-json`), so it is not in the process list and the
  128 KB limit on one argument does not apply. File mentions such as `@/path` in the text are not expanded.
- `agy` saves every conversation. The client deletes the session after each call, and the transcript
  folder that `agy conversations clean` leaves behind, also after a timeout. If it cannot, it says so on
  stderr. A council process that is itself killed can leave one.
- `--json-schema` is not used: it doubled the tokens and returned the object three times.

## Whose work may go to Google

Google's terms (<https://antigravity.google/terms>, read 2026-12-25) say that Google may use
interactions to improve its models, and that staff may review them, unless the user turns that off.
The setting (<https://antigravity.google/docs/settings>) is off for this account. Even then the terms
let Google use the data to provide the service and to keep it safe, they give no time after which
input is deleted, and they ask users not to submit confidential information.

So the seat is held back by default. It is used only when the working directory and every file named on
the command line are in a repository on the list, and git tracks those files (a public repository's folder
can hold private state that git ignores). The list is `google_repos` in `council/panels.toml` (public
repositories only) or the owner's own `~/.config/council/google-repos.txt`, one name per line. For any
other work the seat runs on Codex, and the report says that Google was not used. That is not a reduced
panel.

Piped text gets one more check, because the folder says nothing about it. It must be a git diff and
nothing else. This repository must hold both versions of every changed file, which the diff names by
hash, and every line of the diff must be in them. So what passes is already in this repository. A piped
diff of uncommitted work is refused (use `council review --diff`), and
`git -C ../other diff | council review -` keeps the other repository's code away from Google. Three limits remain. File names in a diff are taken on trust. A typed question, and what is
inside a file you name, are judged by the folder alone. A repository is known by the name of its main checkout folder, so do not give another
checkout a listed name.

The terms and the FAQ (<https://antigravity.google/docs/faq>) allow other tools to call `agy` as a tool
or sub-agent. They forbid using it as a raw model proxy for an external agent loop. One review seat,
one question and one answer, is the first kind. Do not build a loop on it.
