import contextlib
import json
import os
import signal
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
from fakes.fake_codex import FAKE_MODELS_CACHE, FakeCodex
from fakes.fake_gh import FakeGh
from homeguard import REAL_CLUSTER_HOME, REAL_HOME, REAL_HOME_WRITES

from cluster import db
from cluster.cli import main

FAKES = Path(__file__).parent / "fakes"
BLOCKED = ("claude", "codex", "agy", "gh")
SERIAL_RUN = "uv run pytest -n 0 -m serial"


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
    """Every test: `claude`, `codex` and `gh` on PATH are stubs that fail loudly, until a test
    asks for a fake; the Claude, Codex and gh config directories point at empty scratch
    directories"""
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
    monkeypatch.setenv("CODEX_HOME", str(root / "codex-home"))
    # the model catalog a real `codex` keeps there, which direct tool mode copies (D70)
    (root / "codex-home").mkdir()
    (root / "codex-home" / "models_cache.json").write_text(json.dumps(FAKE_MODELS_CACHE))
    for var in ("GH_TOKEN", "GITHUB_TOKEN", "GH_REPO", "CODEX_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    # a suite run from a Claude Code session must not record that session as a project
    # lead (`thin_client.leadcost`): the ids it would find are the running session's
    for var in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_PID", "CLAUDECODE"):
        monkeypatch.delenv(var, raising=False)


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
    _assert_isolated(tmp_path)
    before = len(REAL_HOME_WRITES)
    yield
    _assert_isolated(tmp_path)
    assert REAL_HOME_WRITES[before:] == [], "the code under test wrote the real cluster home"


def _assert_isolated(tmp_path: Path) -> None:
    from cluster import home as home_mod

    root = tmp_path.resolve()
    home = os.environ.get("HOME")
    assert home and Path(home).resolve().is_relative_to(root), f"HOME={home} left the tmp dir"
    # a test may unset `$CLUSTER_HOME` (the `~/.cluster` default): it then resolves in HOME
    resolved = home_mod.cluster_home().resolve()
    assert resolved.is_relative_to(root) and resolved != REAL_CLUSTER_HOME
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
def fake_codex(tmp_path, monkeypatch, cluster_home) -> Iterator[FakeCodex]:
    """The fake `codex` first on PATH, with its own state (scripted turns per session). Every
    session host left under the test's cluster home is killed afterwards"""
    state = tmp_path / "fake-codex"
    monkeypatch.setenv("PATH", f"{FAKES}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CODEX_STATE", str(state))
    yield FakeCodex(state)
    from cluster import host, layout

    for d in layout.hosts_root(cluster_home).glob("clusters/*/*"):
        pid = host.live_pid(d)
        if pid is not None:
            with contextlib.suppress(OSError):
                os.killpg(pid, signal.SIGKILL)
        child = host.read_json(d / "state.json").get("child")  # the turn has its own group
        if isinstance(child, dict) and isinstance(child.get("pid"), int):
            # the test's own turn: its group (the CLI leads it; its orphans stay in it)
            for pid in host.group_members(child["pid"]):
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)


@pytest.fixture
def fake_agy(tmp_path, monkeypatch, cluster_home) -> Iterator[FakeAgy]:
    """The fake `agy` first on PATH, with its own state (scripted turns per session). Every
    session host left under the test's cluster home is killed afterwards"""
    state = tmp_path / "fake-agy"
    monkeypatch.setenv("PATH", f"{FAKES}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_AGY_STATE", str(state))
    yield FakeAgy(state)
    from cluster import host, layout

    for d in layout.hosts_root(cluster_home).glob("clusters/*/*"):
        pid = host.live_pid(d)
        if pid is not None:
            with contextlib.suppress(OSError):
                os.killpg(pid, signal.SIGKILL)
        child = host.read_json(d / "state.json").get("child")
        if isinstance(child, dict) and isinstance(child.get("pid"), int):
            for pid in host.group_members(child["pid"]):
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)


@pytest.fixture
def fake_gh(tmp_path, monkeypatch) -> FakeGh:
    """The fake `gh` first on PATH, with its own state; repositories are added per test"""
    state = tmp_path / "fake-gh"
    state.mkdir()
    monkeypatch.setenv("PATH", f"{FAKES}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GH_STATE", str(state))
    monkeypatch.delenv("GH_REPO", raising=False)
    return FakeGh(state)
