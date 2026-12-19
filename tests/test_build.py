"""`cluster.build`: the installed version and commit, read from the package's dist-info; the
label the UI shows. A `uv tool install git+…@<ref>` records the commit in `direct_url.json`; an
editable or source install records none, and the label is then the version alone."""

import json
import tomllib
from importlib import metadata
from pathlib import Path

import pytest

from cluster import __version__, build

ROOT = Path(__file__).resolve().parents[1]
SHA = "0123456789abcdef0123456789abcdef01234567"


def dist_info(tmp_path: Path, version: str, direct_url: object | None) -> metadata.Distribution:
    info = tmp_path / f"agentic_cluster-{version}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.3\nName: agentic-cluster\nVersion: {version}\n")
    if direct_url is not None:
        (info / "direct_url.json").write_text(
            direct_url if isinstance(direct_url, str) else json.dumps(direct_url))
    return metadata.PathDistribution(info)


@pytest.fixture
def installed_as(monkeypatch, tmp_path):
    def install(version: str, direct_url: object | None) -> None:
        dist = dist_info(tmp_path, version, direct_url)

        def distribution(name: str) -> metadata.Distribution:
            assert name == build.DIST
            return dist
        monkeypatch.setattr(build.metadata, "distribution", distribution)
    return install


def test_a_git_install_reports_its_version_and_commit(installed_as):
    installed_as("0.2.0", {"url": "https://github.com/gonandrap/agentic_cluster",
                           "vcs_info": {"vcs": "git", "commit_id": SHA,
                                        "requested_revision": "v0.2.0"}})
    assert build.installed() == ("0.2.0", SHA)
    assert build.info() == {"version": "0.2.0", "commit": SHA,
                            "label": "agentic_cluster 0.2.0 (0123456)"}


def test_an_editable_install_reports_the_version_alone(installed_as):
    installed_as("0.2.0", {"url": "file:///src/agentic_cluster", "dir_info": {"editable": True}})
    assert build.info() == {"version": "0.2.0", "commit": None,
                            "label": "agentic_cluster 0.2.0"}


@pytest.mark.parametrize("direct_url", [None, "", "not json", "[1]", {"vcs_info": "x"},
                                        {"vcs_info": {"commit_id": 7}}])
def test_no_or_unreadable_direct_url_degrades_to_the_version(installed_as, direct_url):
    installed_as("0.3.1", direct_url)
    assert build.info() == {"version": "0.3.1", "commit": None,
                            "label": "agentic_cluster 0.3.1"}


def test_no_package_metadata_is_this_codes_version(monkeypatch):
    def missing(name: str) -> metadata.Distribution:
        raise metadata.PackageNotFoundError(name)
    monkeypatch.setattr(build.metadata, "distribution", missing)
    assert build.info() == {"version": __version__, "commit": None,
                            "label": f"agentic_cluster {__version__}"}


def test_the_version_in_code_is_the_packages():
    """`cluster --version` prints `__version__`; the release bumps it with pyproject.toml
    (docs/release.md)"""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert __version__ == project["version"]
