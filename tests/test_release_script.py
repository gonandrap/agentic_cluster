"""`scripts/release.py` (docs/release.md): its pure steps, on this repository's own files where
they read one. Neither git, gh nor uv runs here: the script's commands are exercised by its
`--dry-run` against a real checkout, not in the suite."""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "release.py"


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("release_script", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rel = _script()

CHANGELOG = """# Changelog

Add a line under `## [Unreleased]` in your PR.

## [Unreleased]

### Added

- a verb

## [0.2.0] - 2026-12-20

### Fixed

- a bug

## [0.1.0]

Never tagged.
"""


@pytest.mark.parametrize(("spec", "want"), [
    ("patch", "0.2.1"), ("minor", "0.3.0"), ("major", "1.0.0"), ("0.2.5", "0.2.5"),
    ("1.0.0", "1.0.0"),
])
def test_next_version(spec, want):
    assert rel.next_version("0.2.0", spec) == want


@pytest.mark.parametrize("spec", ["0.2.0", "0.1.9", "v0.3.0", "0.3", "next"])
def test_next_version_refuses_a_version_not_above_or_not_xyz(spec):
    with pytest.raises(rel.Refused):
        rel.next_version("0.2.0", spec)


def test_section_reads_a_body_without_its_heading():
    assert rel.section(CHANGELOG, "Unreleased") == "### Added\n\n- a verb"
    assert rel.section(CHANGELOG, "0.2.0") == "### Fixed\n\n- a bug"
    assert rel.section(CHANGELOG, "0.1.0") == "Never tagged."
    assert rel.section(CHANGELOG, "9.9.9") is None


def test_roll_dates_unreleased_under_a_fresh_empty_one():
    out = rel.roll_changelog(CHANGELOG, "0.3.0", "2027-01-02")
    assert rel.section(out, "Unreleased") == ""
    assert rel.section(out, "0.3.0") == "### Added\n\n- a verb"
    assert "## [0.3.0] - 2027-01-02\n" in out
    assert "Add a line under `## [Unreleased]` in your PR." in out  # prose is not a heading
    assert rel.section(out, "0.2.0") == "### Fixed\n\n- a bug"


def test_roll_refuses_an_empty_unreleased_or_a_version_already_there():
    rolled = rel.roll_changelog(CHANGELOG, "0.3.0", "2027-01-02")
    with pytest.raises(rel.Refused, match="empty"):
        rel.roll_changelog(rolled, "0.4.0", "2027-01-03")
    with pytest.raises(rel.Refused, match="already"):
        rel.roll_changelog(CHANGELOG, "0.2.0", "2027-01-03")
    with pytest.raises(rel.Refused, match="no `## \\[Unreleased\\]`"):
        rel.roll_changelog("# Changelog\n", "0.3.0", "2027-01-03")


def test_this_repositorys_files_take_the_bump():
    """What `prepare` edits, on the real files: one version line each, and the lock's own
    entry; the CHANGELOG has a release ready to cut"""
    pyproject = (ROOT / "pyproject.toml").read_text()
    current = rel.pyproject_version(pyproject)
    bumped = rel.one_sub(rel._PYPROJECT_VERSION, pyproject, "9.8.7", "pyproject.toml")
    assert rel.pyproject_version(bumped) == "9.8.7"
    assert bumped.replace('"9.8.7"', f'"{current}"', 1) == pyproject
    init = (ROOT / rel.INIT).read_text()
    assert rel.init_version(init) == current
    assert rel.init_version(rel.one_sub(rel._INIT_VERSION, init, "9.8.7", "init")) == "9.8.7"
    lock = (ROOT / "uv.lock").read_text()
    moved = rel.lock_bumped(lock, "9.8.7")
    assert 'name = "agentic-cluster"\nversion = "9.8.7"' in moved
    assert len(moved.splitlines()) == len(lock.splitlines())
    assert sum(a != b for a, b in zip(moved.splitlines(), lock.splitlines(), strict=True)) == 1
    changelog = (ROOT / "CHANGELOG.md").read_text()
    assert rel.section(changelog, "Unreleased")
    rel.roll_changelog(changelog, rel.next_version(current, "minor"), "2027-01-01")


def test_release_notes_add_the_merged_prs_and_a_compare_link():
    notes = rel.release_notes("### Fixed\n\n- a bug\n", "- Fix it (#9) (abc1234)\n",
                              "v0.2.0", "v0.2.1")
    assert notes == ("### Fixed\n\n- a bug\n\n## Merged since v0.2.0\n\n"
                     "- Fix it (#9) (abc1234)\n\n**Full changelog**: "
                     "https://github.com/gonandrap/agentic_cluster/compare/v0.2.0...v0.2.1\n")
    # the first release: no previous tag, no log of the whole history
    assert rel.release_notes("- everything\n", "", None, "v0.2.0") == "- everything\n"


def test_ci_verdict_ships_only_a_completed_success():
    url = "https://github.com/x/y/actions/runs/1"
    sha = "f" * 40
    assert rel.ci_verdict([{"status": "completed", "conclusion": "success", "url": url}],
                          sha) is None
    assert "no `ci` run" in rel.ci_verdict([], sha)
    assert "still in_progress" in rel.ci_verdict(
        [{"status": "in_progress", "conclusion": "", "url": url}], sha)
    for bad in ("failure", "cancelled", "skipped"):
        assert f"concluded {bad}" in rel.ci_verdict(
            [{"status": "completed", "conclusion": bad, "url": url}], sha)


def test_bad_arguments_exit_2(capsys):
    with pytest.raises(SystemExit) as exc:
        rel.main(["publish"])
    assert exc.value.code == 2
    capsys.readouterr()
