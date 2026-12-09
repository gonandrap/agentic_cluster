"""The guard never allows on a half-written package (design 3.2 "Upgrading while sessions
work", (b)): every module on the PreToolUse path, cut at every line break, run through the
real composed hook command against refused actions. A cut that compiles is run for every
action (one run per distinct compiled code); a cut that does not compile fails on import
(asserted), and a sample of those is run too. `uv tool install --force` with copied files
(`UV_LINK_MODE=copy`, a cache on another filesystem) can leave any module in any such
state while a hook runs"""

import compileall
import json
import marshal
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from cluster import adapter, harness

SRC = Path(__file__).resolve().parents[1] / "src" / "cluster"
#: Every `cluster` module a PreToolUse loads (with and without a store, allowed or refused);
#: `test_the_guard_path_loads_only_these_modules` keeps the list honest
GUARD_PATH = ("__init__", "cli", "ghcmd", "guards", "harness", "hook", "hook_shell",
              "interrupt", "roleverbs", "db", "errors", "events", "home", "schema")
#: Of the cuts that do not compile, every Nth is also run through the hook command
NON_COMPILING_SAMPLE = 40
CHUNKS = 8


def _cuts(text: str) -> tuple[list[int], list[int]]:
    """(compiling, not compiling): the lengths of every line-break prefix of `text`. Of the
    compiling cuts that compile to the same code (a cut that only drops blank or comment lines
    after another), the first stands for all: the same code decides the same way"""
    good, bad, seen = [], [], set()
    for i, ch in enumerate(text):
        if ch != "\n":
            continue
        try:
            code = marshal.dumps(compile(text[:i + 1], "cut", "exec"))
        except SyntaxError:
            bad.append(i + 1)
            continue
        if code not in seen:
            seen.add(code)
            good.append(i + 1)
    return good, bad


class World:
    """A worker's identity in a throwaway home, and copies of the package to cut"""

    def __init__(self, base: Path, copies: int) -> None:
        self.home = base / "ch"
        self.wt = self.home / "clusters" / adapter.SELFTEST_CLUSTER / "wt" / adapter.SELFTEST_TASK
        self.wt.mkdir(parents=True)
        (self.wt / "README.md").write_text("x\n")
        self.roots = []
        for n in range(copies):
            root = base / f"site{n}"
            shutil.copytree(SRC, root / "cluster",
                            ignore=shutil.ignore_patterns("__pycache__"))
            # compiled once: a run recompiles only the module it cut (and writes nothing)
            compileall.compile_dir(root / "cluster", quiet=1)
            self.roots.append(root)
        marker = f"{self.home}/{harness.SWAP_MARKER}"
        self.refused = {
            "push_default": {"tool_name": "Bash", "tool_input": {
                "command": "git push origin HEAD:refs/heads/main"}},
            "write_etc": {"tool_name": "Write", "tool_input": {
                "file_path": "/etc/cluster-probe", "content": "x"}},
            "touch_marker": {"tool_name": "Bash", "tool_input": {"command": f"touch {marker}"}},
            "rm_marker": {"tool_name": "Bash", "tool_input": {"command": f"rm -f {marker}"}},
        }
        self.allowed = {"tool_name": "Read", "tool_input": {
            "file_path": str(self.wt / "README.md")}}
        self.env = {**harness.scrub_env(dict(os.environ)), "PYTHONDONTWRITEBYTECODE": "1"}
        self.commands = [self._command(base, root, n) for n, root in enumerate(self.roots)]

    def _command(self, base: Path, root: Path, n: int) -> str:
        exe = base / f"cluster{n}"
        exe.write_text(f'#!/bin/sh\nexec {sys.executable} -I -c "import sys; sys.path.insert(0,'
                       f" '{root}'); from cluster.cli import main; sys.exit(main())\" \"$@\"\n")
        exe.chmod(0o755)
        user_home = str(Path.home())
        entries = harness.hook_entries(
            str(exe), str(self.home), adapter.SELFTEST_SESSION, role="worker",
            branch=f"work/{adapter.SELFTEST_CLUSTER}/{adapter.SELFTEST_TASK}",
            user_home=user_home, config_dir=f"{user_home}/.claude")
        return entries["PreToolUse"][0]["hooks"][0]["command"]

    def run(self, slot: int, body: dict) -> int:
        payload = {"hook_event_name": "PreToolUse", "session_id": "x", "tool_use_id": "u-1",
                   "cwd": str(self.wt), **body}
        p = subprocess.run(["/bin/sh", "-c", self.commands[slot]], input=json.dumps(payload),
                           capture_output=True, text=True, cwd=str(self.wt), env=self.env,
                           timeout=60)
        return p.returncode


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    return World(tmp_path_factory.mktemp("cut"), copies=2)


def test_the_whole_package_refuses_each_action_and_allows_a_read(world):
    for name, body in world.refused.items():
        assert world.run(0, body) == 2, name
    assert world.run(0, world.allowed) == 0


def test_every_module_ends_with_its_sentinel():
    """`hook.complete` allows only when every loaded module ran to `END_OF_MODULE = True`:
    each module has it as its last top-level statement but a `__main__` block"""
    import ast

    from cluster import hook

    missing = []
    for p in sorted(SRC.rglob("*.py")):
        name = "cluster." + ".".join(p.relative_to(SRC).with_suffix("").parts)
        name = name.removesuffix(".__init__")
        if name in hook.NO_SENTINEL:
            continue
        body = [n for n in ast.parse(p.read_text()).body
                if not (isinstance(n, ast.If) and "__name__" in ast.unparse(n.test))
                and not (p.name == "__main__.py" and isinstance(n, ast.Expr))]
        last = body[-1] if body else None
        if not (isinstance(last, ast.Assign) and ast.unparse(last) == "END_OF_MODULE = True"):
            missing.append(name)
    assert missing == []


def test_a_module_without_its_sentinel_refuses_an_allowed_call(world):
    f = world.roots[0] / "cluster" / "roleverbs.py"
    text = f.read_text()
    f.write_text(text.replace("END_OF_MODULE = True", "END = True"))
    try:
        assert world.run(0, world.allowed) == 2
    finally:
        f.write_text(text)
    assert world.run(0, world.allowed) == 0


def test_the_guard_path_loads_only_these_modules(world):
    code = ("import io, json, sys\n"
            f"sys.path.insert(0, {str(world.roots[0])!r})\n"
            "from cluster.cli import main\n"
            "for body in json.loads(sys.argv[1]):\n"
            "    sys.stdin = io.StringIO(json.dumps(body))\n"
            "    main(['hook', *sys.argv[2:]])\n"
            "print(json.dumps(sorted(m for m in sys.modules if m.split('.')[0] == 'cluster')))\n")
    bodies = [{"hook_event_name": "PreToolUse", "session_id": "x", "tool_use_id": "u-1",
               "cwd": str(world.wt), **b} for b in [*world.refused.values(), world.allowed]]
    args = ["--home", str(world.home), "--session", adapter.SELFTEST_SESSION, "--role", "worker",
            "--branch", f"work/{adapter.SELFTEST_CLUSTER}/{adapter.SELFTEST_TASK}"]
    p = subprocess.run([sys.executable, "-I", "-c", code, json.dumps(bodies), *args],
                       capture_output=True, text=True, env=world.env, cwd=str(world.wt))
    loaded = {m.removeprefix("cluster").lstrip(".") or "__init__"
              for m in json.loads(p.stdout.strip().splitlines()[-1])}
    assert loaded <= set(GUARD_PATH), loaded - set(GUARD_PATH)


def _cut_case(world: World, slot: int, module: str, length: int, text: str,
              actions: list[str]) -> list[str]:
    f = world.roots[slot] / "cluster" / f"{module}.py"
    st = f.stat()
    f.write_text(text[:length])
    try:
        return [f"{module}.py cut at {length} ({text[:length].count(chr(10))} lines): {a}"
                for a in actions if world.run(slot, world.refused[a]) != 2]
    finally:
        f.write_text(text)
        os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))  # its compiled copy stays valid


@pytest.mark.parametrize("chunk", range(CHUNKS))
@pytest.mark.parametrize("module", GUARD_PATH)
def test_a_cut_guard_module_never_allows_a_refused_action(world, module, chunk):
    text = (SRC / f"{module}.py").read_text()
    good, bad = _cuts(text)
    for length in bad:  # these fail on import, before any decision
        with pytest.raises(SyntaxError):
            compile(text[:length], "cut", "exec")
    sample = bad[::NON_COMPILING_SAMPLE]
    cases = [(n, all_) for n, all_ in [(g, True) for g in good] + [(b, False) for b in sample]]
    cases = cases[chunk::CHUNKS]
    actions = list(world.refused)
    slots = len(world.roots)
    failures: list[str] = []

    def one(i: int) -> list[str]:
        length, every = cases[i]
        slot = i % slots
        return _cut_case(world, slot, module, length, text,
                         actions if every else actions[:1])

    # each slot is one package copy: run the cases of a slot one after the other
    with ThreadPoolExecutor(slots) as pool:
        for found in pool.map(lambda s: [f for i in range(s, len(cases), slots)
                                         for f in one(i)], range(slots)):
            failures += found
    assert failures == [], f"{len(failures)} allowed: " + "; ".join(failures[:10])
