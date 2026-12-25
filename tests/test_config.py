import textwrap
import pytest
from council.config import load_panels, Settings, truncate


TOML = textwrap.dedent("""
[settings]
default_panel = "decision"
router_model = "rmodel"
chair_model = "cmodel"
byte_cap = 50

[panels.decision]
description = "weigh a choice"
default_rigor = "daily"
[[panels.decision.members]]
name = "Founder"
model = "m1"
system = "be a founder"
""")


def test_load_panels(tmp_path):
    f = tmp_path / "panels.toml"
    f.write_text(TOML)
    settings, panels = load_panels(f)
    assert isinstance(settings, Settings)
    assert settings.default_panel == "decision"
    assert panels["decision"].members[0].name == "Founder"
    assert panels["decision"].default_rigor == "daily"


def test_truncate_keeps_head_and_tail():
    out = truncate("x" * 100, cap=20)
    assert "truncated" in out
    assert len(out.encode()) < 100


def test_real_panels_include_spec_review():
    # loads the SHIPPED council/panels.toml (no path arg)
    settings, panels = load_panels()
    assert "spec-review" in panels
    p = panels["spec-review"]
    assert [m.name for m in p.members] == [
        "Editor", "Domain Skeptic", "Implementer", "Pre-mortem Adversary"]
    assert all(m.model and m.system for m in p.members)  # no empty models/personas


# ── per-panel chair (docs/council-chair-decision-2026-09-20.md) ────────────────────────────
# A panel may name its own chair. A panel that names none uses [settings] chair_model.
PANEL_CHAIR_TOML = TOML + textwrap.dedent("""
[panels.code-review]
description = "review code"
{chair_line}
[[panels.code-review.members]]
name = "Eng"
model = "m2"
system = "be an eng"
""")


def _load(tmp_path, chair_line):
    f = tmp_path / "panels.toml"
    f.write_text(PANEL_CHAIR_TOML.format(chair_line=chair_line))
    return load_panels(f)


def test_a_panel_can_name_its_own_chair(tmp_path):
    from council.config import chair_for
    settings, panels = _load(tmp_path, 'chair_model = "pchair"')
    assert panels["code-review"].chair_model == "pchair"
    assert chair_for(settings, panels["code-review"]) == "pchair"
    assert settings.chair_model == "cmodel"                  # the global chair is untouched


def test_a_panel_without_its_own_chair_uses_the_global_chair(tmp_path):
    from council.config import chair_for
    settings, panels = _load(tmp_path, "")
    assert panels["code-review"].chair_model is None
    assert panels["decision"].chair_model is None
    assert chair_for(settings, panels["code-review"]) == "cmodel"
    assert chair_for(settings, panels["decision"]) == "cmodel"


@pytest.mark.parametrize("chair_line", ['chair_model = ""', 'chair_model = "   "', "chair_model = 42",
                                        "chair_model = true", 'chair_model = ["pchair"]'])
def test_an_empty_or_non_string_panel_chair_is_no_override(tmp_path, chair_line):
    # An empty model name would match no route: treat it as "not set" instead.
    from council.config import chair_for
    settings, panels = _load(tmp_path, chair_line)
    assert panels["code-review"].chair_model is None
    assert chair_for(settings, panels["code-review"]) == "cmodel"


def test_shipped_panels_swap_the_chair_on_code_review_only():
    # Owner decision 2026-09-20: the bake-off tested the code-review panel only, so only
    # that panel gets the new chair. The path is explicit so a user override file in
    # ~/.config/council/ cannot change what this test reads.
    from importlib.resources import files
    from council.config import chair_for
    settings, panels = load_panels(str(files("council") / "panels.toml"))
    assert settings.chair_model == "claude-chair"
    assert chair_for(settings, panels["code-review"]) == "codex-chair"
    others = {name: chair_for(settings, p) for name, p in panels.items() if name != "code-review"}
    assert set(others) == {"decision", "brainstorm", "red-team", "spec-review"}
    assert set(others.values()) == {"claude-chair"}
    assert all(p.chair_model is None for name, p in panels.items() if name != "code-review")
