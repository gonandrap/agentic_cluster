import atexit
import json
import os
import sqlite3
import tempfile
import zlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import homeguard
import pytest
from fakes.fake_agy import FakeAgy
from fakes.fake_claude import FakeClaude
from fakes.fake_codex import FakeCodex
from fakes.fake_gh import FakeGh
from gitfix import scrub_git_config
from holder_cleanup import sweep_basetemp, teardown_holders
from homeguard import REAL_CLUSTER_HOME, REAL_HOME, REAL_HOME_WRITES

from cluster import db
from cluster.cli import main
from cluster.vendors import holder

FAKES = Path(__file__).parent / "fakes"
BLOCKED = ("claude", "gh", "agy", "codex")
SERIAL_RUN = "uv run pytest -n 0 -m serial"

_SESSION_CONFIG: pytest.Config | None = None
_KNOWN_BASETEMP: Path | None = None
_ATEXIT_REGISTERED = False


def _initialized_basetemp(config: pytest.Config | None) -> Path | None:
    """Return pytest's basetemp only if already initialized, without creating a new temp dir."""
    if config is not None:
        factory = getattr(config, "_tmp_path_factory", None)
        basetemp = getattr(factory, "_basetemp", None)
        if isinstance(basetemp, Path):
            return basetemp
    return _KNOWN_BASETEMP


def _atexit_sweep() -> None:
    sweep_basetemp(_initialized_basetemp(_SESSION_CONFIG))


def _shard(config: pytest.Config, items: list[pytest.Item]) -> None:
    """`TEST_SHARD=i/n` (CI's matrix) keeps the tests whose node id hashes to shard i of n; a
    stable hash, so every xdist worker of a shard deselects the same tests"""
    spec = os.environ.get("TEST_SHARD")
    if not spec:
        return
    i, n = (int(x) for x in spec.split("/"))
    keep, drop = [], []
    for item in items:
        (keep if zlib.crc32(item.nodeid.encode()) % n == i - 1 else drop).append(item)
    if drop:
        config.hook.pytest_deselected(items=drop)
        items[:] = keep


def pytest_configure(config: pytest.Config) -> None:
    """Every test's tmp directory lies outside the guards' write area. On Linux the system
    temp dir is `/tmp`, a write area (`guards.TMP_ROOTS`): a test's cluster home and the
    "outside" places it names would all be writable there, as they are not on macOS
    (`/private/var/folders`). Then pytest's temp root moves to the user's cache directory
    (`PYTEST_DEBUG_TEMPROOT`, which xdist's workers inherit through `--basetemp`)"""
    global _SESSION_CONFIG, _ATEXIT_REGISTERED
    _SESSION_CONFIG = config
    os.environ[holder.TEST_OWNER_ENV] = holder.format_test_owner()
    if not _ATEXIT_REGISTERED:
        atexit.register(_atexit_sweep)
        _ATEXIT_REGISTERED = True

    from cluster import guards

    if config.option.basetemp or os.environ.get("PYTEST_DEBUG_TEMPROOT"):
        return
    temp = os.path.realpath(tempfile.gettempdir())
    if not any(temp == r or temp.startswith(r + "/") for r in guards.TMP_ROOTS):
        return
    cache = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    root = Path(cache) / "agentic-cluster-pytest"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(root)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    sweep_basetemp(_initialized_basetemp(session.config))


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """`serial` tests assert wall-clock bounds or race real writers: other xdist workers
    loading the machine would make them flaky, so a parallel run skips them and they run in a
    second, serial invocation"""
    _shard(config, items)
    if not hasattr(config, "workerinput"):  # not an xdist worker: a serial run, keep them all
        return
    skip = pytest.mark.skip(reason=f"serial: run with `{SERIAL_RUN}`")
    for item in items:
        if item.get_closest_marker("serial"):
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def no_real_claude_or_gh(tmp_path_factory, monkeypatch):
    """Every test: `claude` and `gh` on PATH are stubs that fail loudly, until a test asks for
    a fake; the Claude and gh config directories point at empty scratch directories"""
    global _KNOWN_BASETEMP
    _KNOWN_BASETEMP = tmp_path_factory.getbasetemp()
    root = tmp_path_factory.mktemp("guard")
    bin_dir = root / "bin"
    bin_dir.mkdir()
    for name in BLOCKED:
        stub = bin_dir / name
        stub.write_text(f"#!/bin/sh\necho 'the real {name} is blocked in tests: use the "
                        f"fake_{name} fixture' >&2\nexit 127\n")
        stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(root / "claude-config"))
    monkeypatch.setenv("GH_CONFIG_DIR", str(root / "gh-config"))
    for var in ("GH_TOKEN", "GITHUB_TOKEN", "GH_REPO", "CODEX_HOME"):
        monkeypatch.delenv(var, raising=False)
    # a suite run from a Claude Code session must not record that session as a project
    # lead (`thin_client.leadcost`): the ids it would find are the running session's
    for var in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_PID", "CLAUDECODE"):
        monkeypatch.delenv(var, raising=False)
    # a suite run as an order's local test command inherits `queuestate.test_env()`'s git
    # config overrides (`origin`'s push URL pointing nowhere): the tests' own local remotes
    # must still take pushes, so every injected count, key, value and parameter goes
    scrub_git_config(monkeypatch)


@pytest.fixture(autouse=True)
def no_machine_install_dirs(monkeypatch):
    """Every test: a CLI is installed only if it is on the PATH the test gives (in-process
    guards), never because this machine has it in `/opt/homebrew/bin`"""
    from cluster import harness

    monkeypatch.setattr(harness, "INSTALL_DIRS", ())
    monkeypatch.setattr(harness, "HOME_INSTALL_DIRS", ())
    harness.cli_installed.cache_clear()
    yield
    harness.cli_installed.cache_clear()


@pytest.fixture(autouse=True)
def fresh_version_cache():
    """Every test: no `--version` result kept from another test (`vendors.read_version`
    keys on the binary, and the fakes are one file whose version is configured per test)"""
    from cluster import vendors

    vendors.clear_version_cache()
    yield
    vendors.clear_version_cache()


@pytest.fixture(autouse=True)
def cluster_home(tmp_path, monkeypatch) -> Path:
    """Every test gets its own `$CLUSTER_HOME`; nothing touches `~/.cluster`. Every other
    `CLUSTER_*` variable is removed: a suite run inside a cluster session (its settings put
    `CLUSTER_SESSION`, `CLUSTER_ROLE` and `CLUSTER_BRANCH` in every Bash call) must not make
    the verbs under test act as that session"""
    for var in [v for v in os.environ if v.startswith("CLUSTER_")]:
        monkeypatch.delenv(var)
    home = tmp_path / "cluster-home"
    monkeypatch.setenv("CLUSTER_HOME", str(home))
    # a repository source no test reaches the network through (`pushtree`: an agy push
    # fetches the tree it would start from); a missing local path fails at once
    monkeypatch.setenv("CLUSTER_REPO_SOURCE", str(tmp_path / "no-such-source" / "{repo}"))
    # the process table `units.claude_in_units` reads: empty, unless a test fakes one (the
    # host's own `claude` processes never decide a test)
    from cluster import units

    proc = tmp_path / "fake-proc"
    proc.mkdir(exist_ok=True)
    monkeypatch.setattr(units, "PROC_ROOT", proc)
    return home


homeguard.install()


@pytest.fixture(autouse=True)
def never_the_real_home(tmp_path, cluster_home, monkeypatch):
    """Every test runs with `HOME` and `$CLUSTER_HOME` inside its own tmp directory, so the code
    under test cannot resolve the user's `~/.cluster` (a real supervisor may be writing there
    meanwhile: the guard checks where the tests point, never that directory's contents). Behind
    it, `homeguard`'s audit hook fails the test if the process tried to write there anyway (a
    hard-coded path)"""
    fake_home = tmp_path / "test-user-home"
    fake_home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_home / ".config"))
    monkeypatch.setenv("CLUSTER_REGISTRY", str(fake_home / ".config" / "cluster" / "homes.json"))
    _assert_isolated(tmp_path)
    before = len(REAL_HOME_WRITES)
    yield
    _assert_isolated(tmp_path)
    assert REAL_HOME_WRITES[before:] == [], "the code under test wrote the real cluster home"


def _assert_isolated(tmp_path: Path) -> None:
    from cluster import home as home_mod
    from cluster import registry

    root = tmp_path.resolve()
    home = os.environ.get("HOME")
    assert home and Path(home).resolve().is_relative_to(root), f"HOME={home} left the tmp dir"
    # a test may unset `$CLUSTER_HOME` (the `~/.cluster` default): it then resolves in HOME
    resolved = home_mod.cluster_home().resolve()
    assert resolved.is_relative_to(root) and resolved != REAL_CLUSTER_HOME
    reg = registry.registry_path().resolve()
    assert reg.is_relative_to(root), f"CLUSTER_REGISTRY={reg} left the tmp dir"
    assert Path.home().resolve() != REAL_HOME


@pytest.fixture
def conn(cluster_home) -> Iterator[sqlite3.Connection]:
    """A connection to this test's store, created and migrated"""
    c = db.connect()
    yield c
    c.close()


@pytest.fixture
def cli(capsys) -> Callable[..., tuple[int, dict[str, Any]]]:
    """Run `cluster <args> --json` in process; returns (exit code, the one printed object)"""

    def run(*args: str) -> tuple[int, dict[str, Any]]:
        capsys.readouterr()
        code = main([*args, "--json"])
        lines = capsys.readouterr().out.strip().splitlines()
        assert len(lines) == 1, lines
        return code, json.loads(lines[0])

    return run


@pytest.fixture
def fake_claude(tmp_path, monkeypatch) -> Iterator[FakeClaude]:
    """The fake `claude` first on PATH, with its own state and Claude config directory"""
    state, config = tmp_path / "fake-claude", tmp_path / "claude-config"
    monkeypatch.setenv("PATH", f"{FAKES}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CLAUDE_STATE", str(state))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    fake = FakeClaude(state, config)
    yield fake
    fake.kill_all()


@pytest.fixture
def fake_gh(tmp_path, monkeypatch) -> FakeGh:
    """The fake `gh` first on PATH, with its own state; repositories are added per test"""
    state = tmp_path / "fake-gh"
    state.mkdir()
    monkeypatch.setenv("PATH", f"{FAKES}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GH_STATE", str(state))
    monkeypatch.delenv("GH_REPO", raising=False)
    return FakeGh(state)


@pytest.fixture
def fake_agy(tmp_path, monkeypatch, cluster_home) -> Iterator[FakeAgy]:
    """The fake `agy` first on PATH, with its own state; its version passed the self-test.
    At the end every fake and every agy holder of the test is gone"""
    from cluster.vendors import agy

    state = tmp_path / "fake-agy"
    monkeypatch.setenv("PATH", f"{FAKES}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_AGY_STATE", str(state))
    fake = FakeAgy(state)
    from cluster.vendors import agy_selftest

    cache = agy_selftest.cache_file(cluster_home, agy.VERIFIED_VERSION)
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({"version": agy.VERIFIED_VERSION, "passed": True}))
    sub_cache = agy_selftest.cache_file(cluster_home, agy.VERIFIED_VERSION, subcluster=True)
    sub_cache.write_text(json.dumps({"version": agy.VERIFIED_VERSION, "passed": True}))
    yield fake
    teardown_holders(agy.agy_root(cluster_home), "agy", fake, grace=20.0, kill_fake_first=True)


@pytest.fixture
def fake_codex(tmp_path, monkeypatch, cluster_home) -> Iterator[FakeCodex]:
    """The fake `codex` first on PATH, with its own state; the user's Codex login and model
    catalog in `~/.codex`, and its version passed the self-test. At the end every fake and
    every codex holder of the test is gone"""
    from cluster.vendors import codex, codex_selftest, codex_vendor

    state = tmp_path / "fake-codex"
    monkeypatch.setenv("PATH", f"{FAKES}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CODEX_STATE", str(state))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    fake = FakeCodex(state)
    assert Path(os.environ["HOME"]).resolve() != REAL_HOME  # never the user's own ~/.codex
    user = Path(os.environ["HOME"]) / ".codex"
    user.mkdir(parents=True, exist_ok=True)
    (user / "auth.json").write_text('{"fake": true}')
    (user / "models_cache.json").write_text(json.dumps({"models": [
        {"slug": "gpt-test", "tool_mode": "code"}]}))
    cache = codex_selftest.cache_file(cluster_home, codex_vendor.VERIFIED_VERSION)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"version": codex_vendor.VERIFIED_VERSION, "passed": True}))
    yield fake
    teardown_holders(codex.codex_root(cluster_home), "codex", fake, grace=30.0,
                     kill_fake_first=False)
