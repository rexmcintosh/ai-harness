from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from tools.regress import harness


FIXTURES = Path(__file__).parents[1] / "tools" / "regress" / "fixtures"


def test_committed_fixtures_are_complete_and_match_their_manifest():
    fixtures = harness.load_fixtures(FIXTURES)

    # `fixtures/` holds the pinned golden set AND the chair bake-off's own case;
    # every committed fixture must still hash-validate.
    assert [fixture.fixture_id for fixture in fixtures] == ["aris-pr1", "baw-pr11", "stw-pr11"]
    assert {f.fixture_id: f.expected_blocking for f in fixtures} == {
        "aris-pr1": 0, "baw-pr11": 2, "stw-pr11": 0,
    }
    assert all(len(fixture.base) == 40 and len(fixture.head) == 40 for fixture in fixtures)
    for fixture in fixtures:
        harness.validate_fixture(fixture)


def test_context_uses_fixed_head_files_and_required_anchors():
    fixtures = {fixture.fixture_id: fixture for fixture in harness.load_fixtures(FIXTURES)}

    aris = harness.gather_file_context(fixtures["aris-pr1"])
    assert "--- src/pages/work.astro ---" in aris
    assert "widths={[672, 1008, 1344]}" in aris
    assert "--- package.json ---" in aris
    assert "--- .gitignore ---" in aris
    assert "--- .nvmrc ---" in aris

    swimtrack = harness.gather_file_context(fixtures["stw-pr11"])
    assert "--- tools/i18n/translate.mjs ---" in swimtrack
    assert "process.loadEnvFile(path)" in swimtrack
    assert '"node": ">=22.12.0"' in swimtrack
    assert "--- .gitignore ---" in swimtrack
    assert "--- .nvmrc ---" not in swimtrack


def test_context_caps_each_file_and_the_total(tmp_path):
    fixture_dir = tmp_path / "fixture"
    (fixture_dir / "head" / "src").mkdir(parents=True)
    (fixture_dir / "head" / "src" / "large.py").write_text("x" * 50_000)
    (fixture_dir / "head" / "package.json").write_text("y" * 50_000)
    (fixture_dir / "change.diff").write_text(
        "diff --git a/src/large.py b/src/large.py\n"
        "--- a/src/large.py\n+++ b/src/large.py\n@@ -1 +1 @@\n-a\n+b\n"
    )
    harness.write_manifest(
        fixture_dir,
        fixture_id="synthetic",
        repo="example.invalid/repo",
        pr=1,
        base="a" * 40,
        head="b" * 40,
        expected_blocking=0,
    )
    fixture = harness.load_fixture(fixture_dir)

    context = harness.gather_file_context(fixture, per_file_cap=40_000, total_cap=60_000)

    assert len(context.encode()) <= 60_000
    assert context.count("x") <= 40_000
    assert context.count("y") <= 40_000


@pytest.mark.parametrize(
    ("record", "expected_verdict"),
    [
        ({"blocking": 0, "unavailable": False, "error": None}, "pass"),
        ({"blocking": 1, "unavailable": False, "error": None}, "fail"),
        ({"blocking": 0, "unavailable": True, "error": None}, "fail"),
        ({"blocking": 0, "unavailable": False, "error": "review failed"}, "fail"),
    ],
)
def test_result_grading_fails_closed(record, expected_verdict):
    result = harness.grade_records([record])

    assert result["verdict"] == expected_verdict


@pytest.mark.parametrize(
    "record",
    [
        {},
        {"blocking": False, "unavailable": False, "error": None},
        {"blocking": -1, "unavailable": False, "error": None},
        {"blocking": 0, "unavailable": 0, "error": None},
        {"blocking": 0, "unavailable": None, "error": None},
    ],
)
def test_result_grading_rejects_malformed_records(record):
    assert harness.grade_records([record])["verdict"] == "fail"


def test_manifest_schema_and_integer_types_are_strict(tmp_path):
    fixture_dir = tmp_path / "synthetic"
    (fixture_dir / "head").mkdir(parents=True)
    (fixture_dir / "change.diff").write_text(
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-a\n+b\n"
    )
    harness.write_manifest(
        fixture_dir,
        fixture_id="synthetic",
        repo="example.invalid/repo",
        pr=1,
        base="a" * 40,
        head="b" * 40,
        expected_blocking=0,
    )
    manifest = fixture_dir / "manifest.json"
    payload = json.loads(manifest.read_text())
    payload["schema_version"] = 2
    payload["source"]["pr"] = True
    manifest.write_text(json.dumps(payload))

    with pytest.raises(ValueError, match="manifest"):
        harness.load_fixture(fixture_dir)


def _synthetic_snapshot_with_its_own_tests(tmp_path):
    fixture_dir = tmp_path / "synthetic"
    (fixture_dir / "head" / "tests").mkdir(parents=True)
    (fixture_dir / "head" / "tests" / "test_archived.py").write_text("def test_archived():\n    assert True\n")
    (fixture_dir / "change.diff").write_text(
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-a\n+b\n"
    )
    harness.write_manifest(
        fixture_dir,
        fixture_id="synthetic",
        repo="example.invalid/repo",
        pr=1,
        base="a" * 40,
        head="b" * 40,
        expected_blocking=0,
    )
    harness.validate_fixture(harness.load_fixture(fixture_dir))
    return fixture_dir


def test_validation_rejects_generated_bytecode_like_any_other_extra_file(tmp_path):
    """Archived tests stay out of pytest discovery (pyproject.toml `norecursedirs`).

    That is the whole correction. The validator must keep rejecting the bytecode
    a stray import leaves behind, not learn to look past `__pycache__`.
    """
    fixture_dir = _synthetic_snapshot_with_its_own_tests(tmp_path)
    cache = fixture_dir / "head" / "tests" / "__pycache__"
    cache.mkdir()
    (cache / "test_archived.cpython-312-pytest-9.0.3.pyc").write_bytes(b"\x00")

    with pytest.raises(ValueError, match="snapshot files differ from manifest"):
        harness.validate_fixture(harness.load_fixture(fixture_dir))


def test_validation_rejects_a_symlink_inside_the_snapshot(tmp_path):
    fixture_dir = _synthetic_snapshot_with_its_own_tests(tmp_path)
    try:
        os.symlink(fixture_dir / "head" / "tests" / "test_archived.py", fixture_dir / "head" / "linked.py")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"this platform cannot create a symlink here: {exc!r}")

    with pytest.raises(ValueError, match="snapshot contains symlink"):
        harness.validate_fixture(harness.load_fixture(fixture_dir))


@pytest.mark.skipif(shutil.which("git") is None, reason="fixture checkout validation requires git")
def test_fixture_attributes_preserve_bytes_with_autocrlf_checkout(tmp_path):
    source = tmp_path / "source"
    checkout = tmp_path / "checkout"
    source.mkdir()
    shutil.copy(Path(__file__).parents[1] / ".gitattributes", source / ".gitattributes")
    fixture_source = FIXTURES / "stw-pr11"
    fixture_copy = source / "tools" / "regress" / "fixtures" / "stw-pr11"
    shutil.copytree(fixture_source, fixture_copy)
    expected = {
        path.relative_to(source): path.read_bytes()
        for path in fixture_copy.rglob("*")
        if path.is_file()
    }
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    subprocess.run(["git", "-C", str(source), "config", "user.name", "Fixture Test"], check=True)
    subprocess.run(["git", "-C", str(source), "config", "user.email", "fixture@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(source), "add", "."], check=True)
    subprocess.run(["git", "-C", str(source), "commit", "-qm", "fixture"], check=True)
    subprocess.run(["git", "clone", "-qn", str(source), str(checkout)], check=True)
    subprocess.run(["git", "-C", str(checkout), "config", "core.autocrlf", "true"], check=True)
    subprocess.run(["git", "-C", str(checkout), "checkout", "-q"], check=True)

    for relative, original_bytes in expected.items():
        assert (checkout / relative).read_bytes() == original_bytes, relative
    fixtures = harness.load_fixtures(checkout / "tools" / "regress" / "fixtures")
    harness.validate_fixture(fixtures[0])
