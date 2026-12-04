import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from fakes.fake_claude import FakeClaude
from fakes.fake_gh import FakeGh

FAKES = Path(__file__).parent / "fakes"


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
