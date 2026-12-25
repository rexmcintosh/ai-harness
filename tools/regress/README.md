# Council review fixtures

Three historical pull requests with known answers, kept byte for byte. Tests and experiments read them
(`tests/test_regress.py`, `tests/test_gate_policy_replay.py`, `tools/jev_council/`). No tool here makes a
model call.

| Fixture | Source | Expected blocking findings |
|---|---|---|
| `aris-pr1` | aris-management-website PR 1 | 0 |
| `stw-pr11` | swimtrack-website PR 11 | 0 |
| `baw-pr11` | this repository, PR 11 | 2 |

Each fixture holds its text diff, the relevant text files from the fixed head, and a manifest with SHA-256
and byte sizes. `.gitattributes` marks every fixture path as `-text`, so Git does not rewrite hashed bytes.
`harness.py` checks the hashes, builds the file context and grades records. `bakeoff_grade.py` and
`recover_panel.py` read saved evidence.

The live runner (council v0.4.0 on a paid API) and the chair bake-off were removed on 2026-12-25, when
council moved to the owner's plans. Results: `docs/council-regression-2026-07-23.md` and
`docs/chair-bakeoff-results-2026-09-12.md`.
