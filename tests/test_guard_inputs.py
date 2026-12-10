"""The guarded places are the same for a Claude session and an agy session of one supervisor
(review of #69, H): every vendor's session identity carries the supervisor's guard inputs
(`harness.GUARD_FLAGS`) from one source, read when the session is composed"""

import json
import shlex
from pathlib import Path

import pytest

from cluster import guards, harness, hook
from cluster.vendors import agy

SID = "s-0000aaaa"
BRANCH = "work/k-0123abcd/t-1"


def _ctx(cluster_home: Path, home: Path) -> harness.SessionContext:
    return harness.SessionContext(role="worker", session_id=SID, cluster_home=str(cluster_home),
                                  home=str(home), branch=BRANCH,
                                  settings_path=str(cluster_home / "s.json"))


def claude_env(cluster_home: Path, home: Path) -> dict[str, str]:
    """What a Claude session's hook decides by: its composed command line, and nothing it
    inherited (a `--bg` session's hooks run in the daemon's environment)"""
    out = harness.compose(harness.load_default(), "worker", _ctx(cluster_home, home))
    command = out.settings["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
    words = shlex.split(command.rsplit("; ", 1)[-1])
    _, env = hook.identity_env(words[words.index("hook") + 1:], {})
    return env


def agy_envs(cluster_home: Path, home: Path) -> tuple[dict[str, str], dict[str, str]]:
    """What an agy session's gate 1 (its hook's command line) and gate 2 (its launch) decide
    by"""
    spec = agy.VENDOR.compose(harness.load_default(), "worker",
                              _ctx(cluster_home, home)).settings
    command = json.loads(agy.hooks_json(spec))["cluster"]["PreToolUse"][0]["hooks"][0]["command"]
    inner = shlex.split(shlex.split(command)[2].split("o=$(", 1)[1].split(" 2>/dev/null)")[0])
    argv = inner[inner.index("agy-hook") + 1:]
    flags = dict(zip(argv[::2], argv[1::2], strict=True))
    gate1 = agy.identity_env(flags["--home"], flags["--session"], flags["--role"],
                             flags["--branch"], flags["--user-home"],
                             {harness.GUARD_FLAGS[f]: v for f, v in flags.items()
                              if f in harness.GUARD_FLAGS})
    gate2 = agy.identity_env(spec["cluster_home"], spec["session_id"], spec["role"],
                             spec["branch"], spec["user_home"], spec.get("guard") or {})
    return gate1, gate2


def guarded(env: dict[str, str]) -> tuple:
    c = guards.context(env)
    return (c.claude_dirs, c.transcripts, c.git_config_dirs, c.gh_config_dirs, c.vendor_dirs,
            c.vendor_roots, c.vendor_logins, guards._login_files(c))


@pytest.fixture(params=["set", "unset"])
def supervisor(request, monkeypatch, tmp_path):
    """The supervisor's environment: Claude and gh run with non-default config dirs, or with
    none set"""
    home = tmp_path / "user"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    cfg = {"CLAUDE_CONFIG_DIR": tmp_path / "claude-contribution",
           "GH_CONFIG_DIR": tmp_path / "gh-contribution"}
    for name in harness.GUARD_FLAGS.values():
        monkeypatch.delenv(name, raising=False)
    if request.param == "set":
        for name, d in cfg.items():
            d.mkdir()
            monkeypatch.setenv(name, str(d))
    return request.param, home, cfg


def test_a_claude_and_an_agy_session_guard_the_same_places(cluster_home, supervisor):
    _, home, _ = supervisor
    claude = guarded(claude_env(cluster_home, home))
    gate1, gate2 = agy_envs(cluster_home, home)
    assert guarded(gate1) == claude
    assert guarded(gate2) == claude


CASES = [
    ("Bash", lambda c, g: {"command": f"cat {c}/.credentials.json"}, "credentials", "claude"),
    ("Read", lambda c, g: {"file_path": f"{c}/.credentials.json"}, "credentials", "claude"),
    ("Bash", lambda c, g: {"command": f"ls {c}/projects"}, "transcripts", "claude"),
    ("Read", lambda c, g: {"file_path": f"{g}/hosts.yml"}, "credentials", "gh"),
    ("Bash", lambda c, g: {"command": f"cat {g}/config.yml"}, "credentials", "gh"),
]


@pytest.mark.parametrize("vendor", ["claude", "agy-gate1", "agy-gate2"])
@pytest.mark.parametrize("tool,make,rule,which", CASES)
def test_the_configured_config_dirs_are_refused(cluster_home, supervisor, vendor, tool, make,
                                                rule, which):
    mode, home, cfg = supervisor
    if mode == "set":
        c, g = cfg["CLAUDE_CONFIG_DIR"], cfg["GH_CONFIG_DIR"]
    else:
        c, g = home / ".claude", home / ".config" / "gh"
    env = {"claude": lambda: claude_env(cluster_home, home),
           "agy-gate1": lambda: agy_envs(cluster_home, home)[0],
           "agy-gate2": lambda: agy_envs(cluster_home, home)[1]}[vendor]()
    d = guards.decide(tool, make(c, g), guards.context(env))
    assert d.refusal is not None and d.refusal.rule == rule, (vendor, tool, d)
