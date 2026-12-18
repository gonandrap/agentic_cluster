"""The guard never allows on a half-written package (design 3.2 "Upgrading while sessions
work", (b)): every module on the PreToolUse path, cut at every line break, run through the
real composed hook command against refused actions. A cut that compiles is run for every
action (one run per distinct compiled code); a cut that does not compile fails on import
(asserted), and a sample of those is run too. `uv tool install --force` with copied files
(`UV_LINK_MODE=copy`, a cache on another filesystem) can leave any module in any such
state while a hook runs"""

import ast
import compileall
import json
import marshal
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from functools import cache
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


def _unit_spans(nodes: list[ast.stmt], lines: list[str], prefix_header: str = ""
                ) -> list[tuple[int, int, str, bool]]:
    """Partition AST statements into independent compilation units `(start_line, end_line,
    enclosing_header, is_future)` (1-based inclusive line numbers). Large `ClassDef` bodies
    are split per body statement under the class header so prefix compilation stays bounded
    instead of quadratic in module length."""
    spans: list[tuple[int, int, ast.stmt | None, bool]] = []
    for node in nodes:
        start = node.lineno
        for dec in getattr(node, "decorator_list", ()):
            start = min(start, dec.lineno)
        end = node.end_lineno or node.lineno
        is_fut = isinstance(node, ast.ImportFrom) and node.module == "__future__"
        if spans and start <= spans[-1][1]:
            ps, pe, _, pf = spans[-1]
            spans[-1] = (ps, max(pe, end), None, pf or is_fut)
        else:
            spans.append((start, end, node, is_fut))
    out: list[tuple[int, int, str, bool]] = []
    for start, end, node, is_fut in spans:
        if isinstance(node, ast.ClassDef) and node.body:
            first_body = node.body[0]
            fb_start = first_body.lineno
            for dec in getattr(first_body, "decorator_list", ()):
                fb_start = min(fb_start, dec.lineno)
            if fb_start > start:
                cls_header = "".join(lines[start - 1 : fb_start - 1])
                out.append((start, fb_start - 1, prefix_header, False))
                out.extend(_unit_spans(node.body, lines, prefix_header + cls_header))
                continue
        out.append((start, end, prefix_header, is_fut))
    return out


@cache
def _cuts(text: str) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """(compiling, not compiling): the lengths of every line-break prefix of `text`. Of the
    compiling cuts that compile to the same code (a cut that only drops blank or comment lines
    after another), the first stands for all: the same code decides the same way.

    Each line break is compiled against its enclosing top-level statement (or class-body
    statement under its class header, plus any prior `from __future__` imports) rather than
    re-compiling every preceding statement from line 1, avoiding O(N^2) work on large modules
    like `guards.py` while producing the exact same `(good, bad)` cut lengths."""
    tree = ast.parse(text)
    lines = text.splitlines(keepends=True)
    ends: list[int] = []
    pos = 0
    for ln in lines:
        pos += len(ln)
        if ln.endswith("\n"):
            ends.append(pos)
    units = _unit_spans(tree.body, lines)
    line_to_unit: list[int | None] = [None] * (len(ends) + 1)
    for ui, (s, e, _, _) in enumerate(units):
        for ln in range(s, min(e, len(ends)) + 1):
            line_to_unit[ln] = ui
    good: list[int] = []
    bad: list[int] = []
    cur_ui = -1
    cur_seen: set[bytes] = set()
    empty_seen = False
    prefix_future = ""
    for ln_idx in range(1, len(ends) + 1):
        ui = line_to_unit[ln_idx]
        if ui is None:
            if not good and not empty_seen:
                empty_seen = True
                good.append(ends[ln_idx - 1])
            continue
        if ui != cur_ui:
            if cur_ui >= 0 and units[cur_ui][3]:
                ps, pe, _, _ = units[cur_ui]
                prefix_future += "".join(lines[ps - 1 : pe])
            cur_ui = ui
            cur_seen = set()
        s, _, hdr, _ = units[ui]
        snippet = prefix_future + hdr + "".join(lines[s - 1 : ln_idx])
        try:
            code = marshal.dumps(compile(snippet, "cut", "exec"))
        except SyntaxError:
            bad.append(ends[ln_idx - 1])
            continue
        if code not in cur_seen:
            cur_seen.add(code)
            good.append(ends[ln_idx - 1])
    return tuple(good), tuple(bad)


def make_env(where: Path, package: Path) -> tuple[Path, Path]:
    """A tool environment laid out as `uv tool install` makes one: the package under
    `lib/python3.12/site-packages/cluster`, the entry point `bin/cluster` (the fallback probe
    of `harness.fail_closed` looks at the package beside it). (entry point, site-packages)"""
    site = where / "lib" / "python3.12" / "site-packages"
    shutil.copytree(package, site / "cluster", ignore=shutil.ignore_patterns("__pycache__"))
    # compiled once: a run recompiles only the module it cut (and writes nothing)
    compileall.compile_dir(site / "cluster", quiet=1)
    exe = where / "bin" / "cluster"
    exe.parent.mkdir(parents=True)
    exe.write_text(f'#!/bin/sh\nexec {sys.executable} -I -c "import sys; sys.path.insert(0,'
                   f" '{site}'); from cluster.cli import main; sys.exit(main())\" \"$@\"\n")
    exe.chmod(0o755)
    return exe, site


def pretool_command(exe: Path, home: Path) -> str:
    user_home = str(Path.home())
    entries = harness.hook_entries(
        str(exe), str(home), adapter.SELFTEST_SESSION, role="worker",
        branch=f"work/{adapter.SELFTEST_CLUSTER}/{adapter.SELFTEST_TASK}",
        user_home=user_home, config_dir=f"{user_home}/.claude")
    return entries["PreToolUse"][0]["hooks"][0]["command"]


class World:
    """A worker's identity in a throwaway home, and copies of the package to cut, each in a
    tool environment of its own"""

    def __init__(self, base: Path, copies: int) -> None:
        self.home = base / "ch"
        self.wt = self.home / "clusters" / adapter.SELFTEST_CLUSTER / "wt" / adapter.SELFTEST_TASK
        self.wt.mkdir(parents=True)
        (self.wt / "README.md").write_text("x\n")
        self.roots = []
        self.commands = []
        for n in range(copies):
            exe, site = make_env(base / f"env{n}", SRC)
            self.roots.append(site)
            self.commands.append(pretool_command(exe, self.home))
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

    def call(self, command: str, body: dict) -> subprocess.CompletedProcess:
        payload = {"hook_event_name": "PreToolUse", "session_id": "x", "tool_use_id": "u-1",
                   "cwd": str(self.wt), **body}
        return subprocess.run(["/bin/sh", "-c", command], input=json.dumps(payload),
                              capture_output=True, text=True, cwd=str(self.wt), env=self.env,
                              timeout=60)

    def run(self, slot: int, body: dict) -> int:
        return self.call(self.commands[slot], body).returncode


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    return World(tmp_path_factory.mktemp("cut"), copies=2)


def test_the_whole_package_refuses_each_action_and_allows_a_read(world):
    for name, body in world.refused.items():
        assert world.run(0, body) == 2, name
    assert world.run(0, world.allowed) == 0


def test_every_module_ends_with_its_sentinel_and_starts_with_the_header():
    """`hook.complete` allows only when every loaded module ran to `END_OF_MODULE = True`:
    each module has it as its last top-level statement but a `__main__` block. Each starts
    with `harness.PROTOCOL_HEADER`: the fallback probe takes a package with no such line for
    one from before the protocol"""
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
        if p.read_text().splitlines()[0] != harness.PROTOCOL_HEADER:
            missing.append(f"{name} (header)")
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


def test_cuts_matches_full_prefix_compilation():
    """The statement-scoped `_cuts` produces the exact same `(good, bad)` cut offsets as
    compiling every full prefix from line 1, on real modules and tricky Python syntax."""

    def naive(text: str) -> tuple[tuple[int, ...], tuple[int, ...]]:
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
        return tuple(good), tuple(bad)

    samples = [
        (SRC / f"{m}.py").read_text()
        for m in ("__init__", "cli", "ghcmd", "schema", "errors", "interrupt")
    ]
    samples.append(
        "# leading comment\n"
        "\n"
        "from __future__ import annotations\n"
        "\n"
        "def dec(x):\n"
        "    return x\n"
        "\n"
        "@dec\n"
        "class Box(\n"
        "    object,\n"
        "):\n"
        "    '''class\n"
        "    docstring'''\n"
        "    # comment between body items\n"
        "    a = 1; b = 2\n"
        "\n"
        "    @staticmethod\n"
        "    def m(\n"
        "        x: Box,\n"
        "    ) -> int:\n"
        "        return 1\n"
        "\n"
        "class OneLine: x = 1\n"
        "# trailing comment\n"
    )
    for text in samples:
        assert _cuts(text) == naive(text)


@pytest.mark.parametrize("chunk", range(CHUNKS))
@pytest.mark.parametrize("module", GUARD_PATH)
def test_a_cut_guard_module_never_allows_a_refused_action(world, module, chunk):
    text = (SRC / f"{module}.py").read_text()
    good, bad = _cuts(text)
    for length in bad[chunk::CHUNKS]:  # these fail on import, before any decision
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


# -- settings of this code against an install from before the protocol

#: A commit from before the explicit-allow protocol (its hook exits 0 to allow)
PRE_PROTOCOL = "1c35d50"


@pytest.fixture(scope="module")
def old_package(tmp_path_factory) -> Path:
    """`src/cluster` of `PRE_PROTOCOL`, from this repository's history (CI checks out the
    whole history for it)"""
    out = tmp_path_factory.mktemp("old")
    p = subprocess.run(["git", "-C", str(SRC.parents[1]), "archive", PRE_PROTOCOL,
                        "src/cluster"], capture_output=True)
    if p.returncode != 0:
        pytest.skip(f"{PRE_PROTOCOL} is not in this checkout's history")
    subprocess.run(["tar", "-x", "-C", str(out)], input=p.stdout, check=True)
    return out / "src" / "cluster"


def _old_settings_command(site: Path, exe: Path, home: Path) -> str:
    """The PreToolUse command `PRE_PROTOCOL`'s own harness composes"""
    user_home = str(Path.home())
    code = ("import json, sys\n"
            f"sys.path.insert(0, {str(site)!r})\n"
            "from cluster import adapter, harness\n"
            f"e = harness.hook_entries({str(exe)!r}, {str(home)!r}, adapter.SELFTEST_SESSION,"
            " role='worker', branch=f'work/{adapter.SELFTEST_CLUSTER}/{adapter.SELFTEST_TASK}',"
            f" user_home={user_home!r}, config_dir={user_home + '/.claude'!r})\n"
            "print(e['PreToolUse'][0]['hooks'][0]['command'])\n")
    return subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True,
                          check=True).stdout.strip()


def test_settings_of_this_code_work_against_a_complete_pre_protocol_install(
        world, old_package, tmp_path):
    """Version skew: a session composed by this code, its hook answered by the older package
    (a rollback, a `--to` an older commit). Every call is decided as that package's own
    settings decide it: the allowed Read allowed, the refusals refused; the fallback is loud"""
    exe, site = make_env(tmp_path / "oldenv", old_package)
    new_cmd = pretool_command(exe, world.home)
    old_cmd = _old_settings_command(site, exe, world.home)
    assert harness.ALLOW_ENV in new_cmd and harness.ALLOW_ENV not in old_cmd
    fallback = world.home / "run" / harness.FALLBACK_FILE
    fallback.unlink(missing_ok=True)
    p = world.call(new_cmd, world.allowed)
    assert p.returncode == 0, p.stderr
    assert "before the explicit-allow protocol" in p.stderr
    assert len(fallback.read_text().splitlines()) == 1
    for name, body in [("allowed", world.allowed), *world.refused.items()]:
        assert world.call(new_cmd, body).returncode == world.call(old_cmd, body).returncode, name
    for name in ("push_default", "write_etc"):
        assert world.call(new_cmd, world.refused[name]).returncode == 2, name


def test_this_package_never_passes_for_a_pre_protocol_one(world, tmp_path):
    """The probe's proof: a copy of this package whose hook ends without deciding (exit 0)
    is refused while any module of it has the header"""
    exe, site = make_env(tmp_path / "env", SRC)
    hook = site / "cluster" / "hook.py"
    text = hook.read_text()
    hook.write_text(text.replace("def main(verb: str, argv: list[str]) -> int:",
                                 "def main(verb: str, argv: list[str]) -> int:\n    return 0\n"
                                 "\n\ndef _was_main(verb: str, argv: list[str]) -> int:"))
    cmd = pretool_command(exe, world.home)
    p = world.call(cmd, world.refused["push_default"])
    assert p.returncode == 2 and "could not run or decide (exit 0)" in p.stderr
    # one header left anywhere in the package is enough to refuse
    for f in sorted((site / "cluster").rglob("*.py")):
        if f.name != "roleverbs.py":
            f.write_text(f.read_text().removeprefix(harness.PROTOCOL_HEADER + "\n"))
    assert world.call(cmd, world.refused["push_default"]).returncode == 2


def _headerless_undecided(where: Path) -> tuple[Path, Path]:
    """A copy of this package that looks pre-protocol to the probe: its hook ends without
    deciding (exit 0) and no module has the header. (entry point, package dir)"""
    exe, site = make_env(where, SRC)
    pkg = site / "cluster"
    hook = pkg / "hook.py"
    hook.write_text(hook.read_text().replace(
        "def main(verb: str, argv: list[str]) -> int:",
        "def main(verb: str, argv: list[str]) -> int:\n    return 0\n"
        "\n\ndef _was_main(verb: str, argv: list[str]) -> int:"))
    for f in sorted(pkg.rglob("*.py")):
        f.write_text(f.read_text().removeprefix(harness.PROTOCOL_HEADER + "\n"))
    return exe, pkg


def test_a_grep_that_cannot_read_the_package_is_no_proof_of_an_older_one(world, tmp_path):
    """Only grep's own "no match" (exit 1) proves no module has the header: an unreadable
    module or subfolder (exit 2) or no grep at all (127) refuses"""
    exe, pkg = _headerless_undecided(tmp_path / "env")
    cmd = pretool_command(exe, world.home)
    body = world.refused["push_default"]
    # the probe's premise holds: this headerless package passes for an older one
    assert world.call(cmd, body).returncode == 0
    # an unreadable module (outside the guard path) that carries the header
    hidden = pkg / "upgrade.py"
    hidden.write_text(harness.PROTOCOL_HEADER + "\n" + hidden.read_text())
    hidden.chmod(0)
    try:
        p = world.call(cmd, body)
        assert p.returncode == 2 and "could not run or decide (exit 0)" in p.stderr, p.stderr
    finally:
        hidden.chmod(0o644)
    hidden.write_text(hidden.read_text().removeprefix(harness.PROTOCOL_HEADER + "\n"))
    # an unreadable subfolder holding a module with the header
    sub = pkg / "zz_sub"
    sub.mkdir()
    (sub / "m.py").write_text(harness.PROTOCOL_HEADER + "\nEND_OF_MODULE = True\n")
    sub.chmod(0)
    try:
        assert world.call(cmd, body).returncode == 2
    finally:
        sub.chmod(0o755)
    shutil.rmtree(sub)
    assert world.call(cmd, body).returncode == 0
    # no grep on PATH
    bin_dir = tmp_path / "nogrep"
    bin_dir.mkdir()
    for tool in ("readlink", "dirname", "date", "mkdir", "sh"):
        found = shutil.which(tool)
        assert found is not None, tool
        (bin_dir / tool).symlink_to(found)
    env = {**world.env, "PATH": str(bin_dir)}
    payload = {"hook_event_name": "PreToolUse", "session_id": "x", "tool_use_id": "u-1",
               "cwd": str(world.wt), **body}
    p = subprocess.run(["/bin/sh", "-c", cmd], input=json.dumps(payload), capture_output=True,
                       text=True, cwd=str(world.wt), env=env, timeout=60)
    assert p.returncode == 2, p.stderr
