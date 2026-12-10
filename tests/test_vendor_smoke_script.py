"""`scripts/probes/vendor_smoke.py`, as far as the fake agy takes it. The owner's review of
46f4cf6 found its `agy.session_env` call still had the two arguments of before ee618f9: a
TypeError before the first turn. Its `Client` is built and initialized here against the fake
agy, so a change to what it calls fails a test (pyright also checks the script now)."""

import importlib.util
import os
from pathlib import Path
from types import ModuleType

from cluster import home

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "probes" / "vendor_smoke.py"


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("vendor_smoke", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_smoke_client_starts_agy_acp_and_initializes(fake_agy, cluster_home, tmp_path):
    smoke = _script()
    tree, g = tmp_path / "tree", tmp_path / "gemini"
    for d in (tree, g / "config", g / "antigravity-cli"):
        d.mkdir(parents=True)
    c = smoke.Client(tree, g, tmp_path / "acp.jsonl")
    try:
        init = c.call("initialize", {"protocolVersion": 1, "clientCapabilities": {},
                                     "clientInfo": {"name": "smoke", "version": "1"}}, wait=30)
        assert (init["result"].get("agentCapabilities") or {}).get("loadSession")
    finally:
        c.acp.close_stdin()
        c.acp.p.wait(10)


def test_the_smoke_env_filters_path_against_the_real_cluster_home(fake_agy, cluster_home,
                                                                  tmp_path, monkeypatch):
    """Built as the holder builds it: a PATH entry under the cluster home this machine uses
    is dropped (a session may write there), the user's own dirs stay"""
    inside = home.cluster_home() / "bin"
    inside.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PATH", f"{inside}{os.pathsep}{os.environ['PATH']}")
    smoke = _script()
    tree, g = tmp_path / "tree", tmp_path / "gemini"
    tree.mkdir()
    g.mkdir()
    env = smoke.smoke_env(tree, g)
    path = env["PATH"].split(os.pathsep)
    assert str(inside) not in path
    assert "/usr/bin" in path
    assert env["ZDOTDIR"].startswith(str(tmp_path))
