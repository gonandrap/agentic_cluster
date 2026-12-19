"""Step 4: harness bundles and role definitions (design 3.4, 3.6)"""

import copy
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fakes.fake_claude import FakeClaude

from cluster import harness
from cluster.harness import ROLES, BundleError, SessionContext

GOLDEN = Path(__file__).parent / "golden"
UPDATE = os.environ.get("UPDATE_GOLDEN") == "1"
#: "A few hundred words" each: the start-context targets are 18K (lead) and 20K (worker)
# lead and worker carry the reopen rules (design 3.11) on top of their first budget
#: raised by 15 (lead, worker) and 5 (integrator) for naming who decided a question
WORD_LIMITS = {"lead": 535, "worker": 450, "reviewer": 400, "integrator": 405}

HOME = "/home/u"
CLUSTER_HOME = "/home/u/.cluster"
#: A repair integrator's worktree is on the PR's own head branch: here the worker's
BRANCHES = {"lead": "cluster/k-0000000a", "worker": "work/k-0000000a/t-0000000b",
            "reviewer": "cluster/k-0000000a", "integrator": "work/k-0000000a/t-0000000b"}


def ctx(role: str, settings_path: str | None = None, cluster_bin: str = "cluster",
        **kw) -> SessionContext:
    sid = f"s-{ROLES.index(role) + 1:08x}"
    return SessionContext(
        role=role, session_id=sid, cluster_home=CLUSTER_HOME, home=HOME,
        branch=BRANCHES[role], cluster_bin=cluster_bin,
        settings_path=settings_path or f"{CLUSTER_HOME}/clusters/k-0000000a/settings/{sid}.json",
        **kw)


def manifest() -> dict:
    return json.loads((harness.DEFAULT_BUNDLE_DIR / "manifest.json").read_text())


def bundle_copy(tmp_path: Path, mutate=None) -> Path:
    root = tmp_path / "bundle"
    shutil.copytree(harness.DEFAULT_BUNDLE_DIR, root)
    if mutate is not None:
        m = manifest()
        mutate(m)
        (root / "manifest.json").write_text(json.dumps(m))
    return root


# -- the default bundle


def test_default_bundle_validates_and_defines_four_roles():
    assert harness.validate_dir(harness.DEFAULT_BUNDLE_DIR) == []
    bundle = harness.load_default()
    assert bundle.ref == harness.DEFAULT_REF
    assert {r: a.name for r, a in bundle.agents.items()} == {
        r: f"cluster-{r}" for r in ROLES}
    # the integrator inherits the worker's model, effort and tools, with its own definition
    assert bundle.roles["integrator"]["deny_tools"] == bundle.roles["worker"]["deny_tools"]
    assert bundle.agents["integrator"].prompt != bundle.agents["worker"].prompt


@pytest.mark.parametrize("role", ROLES)
def test_role_definition_is_short(role):
    words = len(harness.load_default().agents[role].prompt.split())
    assert words <= WORD_LIMITS[role], f"{role}: {words} words"


@pytest.mark.parametrize("role", ROLES)
def test_role_definition_says_what_it_must_never_do(role):
    prompt = harness.load_default().agents[role].prompt
    for needle in ("default branch", ".claude/settings", "git config", "cluster home",
                   "~/.claude/projects"):
        assert needle in prompt, f"{role} lacks {needle!r}"
    assert "jarvis" not in prompt.lower()  # the cluster stands alone
    assert "pilot" not in prompt.lower() and "observer" not in prompt.lower()


def test_role_definitions_name_their_verbs():
    agents = harness.load_default().agents
    for verb in ("task new", "task send", "complete", "wait", "ask", "claim", "answer",
                 "escalate", "status --order"):
        assert f"cluster {verb}" in agents["lead"].prompt, verb
    for role in ("worker", "integrator"):
        assert "cluster ask" in agents[role].prompt
        assert "cluster delivered --pr" in agents[role].prompt
    # a task that needs no change is reported, not left idle; a lead asking for a check
    # says how to report it
    assert "Nothing to change after all: `cluster send lead" in agents["worker"].prompt
    assert "asking for a check, say how to report (`cluster send lead`)" in agents[
        "lead"].prompt
    assert "cluster review <n> --pass" in agents["reviewer"].prompt
    assert "cluster review <n> --fail" in agents["reviewer"].prompt


def test_role_definitions_hold_nothing_project_specific():
    for role, agent in harness.load_default().agents.items():
        assert not re.search(r"/home/|/Users/|github\.com/|<PROJECT>", agent.prompt), role


# -- required keys


@pytest.mark.parametrize("key", harness.MANIFEST_KEYS)
def test_missing_required_key_is_rejected(key):
    m = manifest()
    del m[key]
    assert f"missing required key: {key}" in harness.validate(m)


@pytest.mark.parametrize("key", harness.ROLE_KEYS)
def test_missing_required_role_key_is_rejected(key):
    m = manifest()
    del m["roles"]["worker"][key]
    assert f"roles.worker: missing required key: {key}" in harness.validate(m)


@pytest.mark.parametrize("role", ROLES)
def test_missing_role_is_rejected(role):
    m = manifest()
    del m["roles"][role]
    assert f"roles: missing required role: {role}" in harness.validate(m)


@pytest.mark.parametrize("key, value, message", [
    ("contract", 2, "contract: must be 1"),
    ("permission_mode", "yolo", "permission_mode: must be one of"),
    ("autocompact_window", 99_999, "autocompact_window: must be an integer >= 100000"),
    ("autocompact_window", True, "autocompact_window: must be an integer"),
    ("auto_continue", "yes", "auto_continue: must be true or false"),
    ("auto_mode", [], "auto_mode: must be an object"),
    ("user_memory", "some", "user_memory: must be exclude or include"),
    ("plugins", {"x@y": "on"}, "plugins: must map plugin ids"),
    ("rotation", {"soft_pct": 80, "hard_pct": 75}, "rotation: must be"),
    ("start_context_target", {"lead": 18000}, "start_context_target: must be"),
    ("ignore_paths", "*.log", "ignore_paths: must be a list"),
    ("name", "../x", "name: must be"),
    ("version", "", "version: must be"),
])
def test_bad_value_is_rejected(key, value, message):
    m = manifest()
    m[key] = value
    assert any(e.startswith(message) for e in harness.validate(m)), harness.validate(m)


def test_unknown_keys_are_rejected():
    m = manifest()
    m["extra"] = 1
    m["roles"]["lead"]["extra"] = 1
    m["roles"]["sub_lead"] = {}
    errors = harness.validate(m)
    assert "unknown key: extra" in errors
    assert "roles.lead: unknown key: extra" in errors
    assert "roles: unknown role: sub_lead" in errors


@pytest.mark.parametrize("agent", ["/etc/x.md", "agents/../../x.md", "lead.md", "agents/x.txt"])
def test_agent_path_must_stay_in_the_bundle(agent):
    m = manifest()
    m["roles"]["lead"]["agent"] = agent
    assert "roles.lead.agent: must be a path agents/<file>.md inside the bundle" in (
        harness.validate(m))


def test_only_the_integrator_inherits_and_only_from_the_worker():
    m = manifest()
    m["roles"]["reviewer"] = {"inherit": "worker"}
    m["roles"]["integrator"] = {"inherit": "lead"}
    errors = harness.validate(m)
    assert "roles.reviewer.inherit: only the integrator may inherit" in errors
    assert 'roles.integrator.inherit: must be "worker"' in errors


# -- refused keys


REFUSED_SETTINGS = sorted({*harness.REFUSED_SETTINGS, *(
    k for k in harness.FIRST_CLASS_SETTINGS if "." not in k)})


@pytest.mark.parametrize("where", ["settings", "roles.worker.settings"])
@pytest.mark.parametrize("key", REFUSED_SETTINGS)
def test_refused_settings_key(key, where):
    m = manifest()
    target = m["settings"] if where == "settings" else m["roles"]["worker"]["settings"]
    target[key] = False
    errors = harness.validate(m)
    assert any(e.startswith(f"{where}.{key}: refused: ") for e in errors), errors


@pytest.mark.parametrize("where", ["settings", "roles.lead.settings"])
def test_refused_permission_default_mode(where):
    m = manifest()
    target = m["settings"] if where == "settings" else m["roles"]["lead"]["settings"]
    target["permissions"] = {"defaultMode": "bypassPermissions", "deny": ["WebFetch"]}
    assert f"{where}.permissions.defaultMode: refused: the cluster writes it from " \
           "`permission_mode`" in harness.validate(m)


REFUSED_ENV = [*harness.REFUSED_ENV, "CLUSTER_SESSION", "CLUSTER_ROLE",
               "CLAUDE_CODE_SHELL_PREFIX", "CLAUDE_CODE_SIMPLE", "CLAUDE_CODE_SAFE_MODE",
               "CLAUDE_ENV_FILE", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
               "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_MODEL", "NODE_OPTIONS",
               "UV_NO_PROGRESS",
               "GH_TOKEN", "GH_CONFIG_DIR", "GIT_DIR", "GIT_CONFIG_GLOBAL", "LD_PRELOAD",
               "PYTHONPATH", "PYTHONSTARTUP"]


@pytest.mark.parametrize("where", ["settings", "roles.reviewer.settings"])
@pytest.mark.parametrize("key", REFUSED_ENV)
def test_refused_env_key(key, where):
    m = manifest()
    target = m["settings"] if where == "settings" else m["roles"]["reviewer"]["settings"]
    target["env"] = {key: "x"}
    errors = harness.validate(m)
    assert any(e.startswith(f"{where}.env.{key}: refused: ") for e in errors), errors


def test_refused_bypass_permission_mode():
    m = manifest()
    m["permission_mode"] = "bypassPermissions"
    assert harness.validate(m) == [
        "permission_mode: refused: bypassPermissions skips every permission check"]


@pytest.mark.parametrize("key", ["hooks", "permissionMode", "mcpServers", "model"])
def test_refused_agent_frontmatter_key(tmp_path, key):
    root = bundle_copy(tmp_path)
    path = root / "agents" / "worker.md"
    path.write_text(path.read_text().replace("---\n", f"---\n{key}: x\n", 1))
    errors = harness.validate_dir(root)
    assert any(e.startswith(f"agents file agents/worker.md: {key}: refused") for e in errors)


def test_agent_file_must_carry_its_cluster_name(tmp_path):
    root = bundle_copy(tmp_path)
    path = root / "agents" / "reviewer.md"
    path.write_text(path.read_text().replace("cluster-reviewer", "reviewer"))
    assert "agents file agents/reviewer.md: name must be cluster-reviewer" in (
        harness.validate_dir(root))


def test_missing_agent_file_and_bad_json(tmp_path):
    root = bundle_copy(tmp_path)
    (root / "agents" / "lead.md").unlink()
    assert harness.validate_dir(root) == ["agents file agents/lead.md: missing"]
    (root / "manifest.json").write_text("{nope")
    assert harness.validate_dir(root)[0].startswith("manifest.json: not JSON")
    with pytest.raises(BundleError):
        harness.load(root)


def test_allowed_pass_through_settings_validate():
    m = manifest()
    m["settings"] = {"permissions": {"allow": ["Bash(uv run pytest:*)"]},
                     "env": {"LANG": "C.UTF-8"}}
    m["roles"]["worker"]["settings"] = {"permissions": {"ask": ["Bash(rm:*)"],
                                                        "deny": ["WebFetch"]}}
    assert harness.validate(m) == []


# -- overlay and composition


def test_deep_merge_rules():
    base = {"a": {"x": 1, "l": [1, 2]}, "s": "base", "keep": True}
    over = {"a": {"y": 2, "l": [2, 3]}, "s": "over"}
    assert harness.deep_merge(base, over) == {
        "a": {"x": 1, "y": 2, "l": [1, 2, 3]}, "s": "over", "keep": True}
    assert base["a"]["l"] == [1, 2]


def test_overlay_precedence(tmp_path):
    """Bundle settings, then the role's, then the cluster's part; later wins"""
    def mutate(m):
        m["settings"] = {"env": {"LANG": "bundle", "TZ": "bundle"},
                         "permissions": {"deny": ["WebFetch"], "allow": ["Read"]}}
        m["roles"]["worker"]["settings"] = {
            "env": {"LANG": "role"},
            "permissions": {"deny": ["WebFetch", "Glob"]}}
    bundle = harness.load(bundle_copy(tmp_path, mutate))
    worker = harness.compose(bundle, "worker", ctx("worker")).settings
    assert worker["env"]["LANG"] == "role" and worker["env"]["TZ"] == "bundle"
    assert worker["env"]["CLUSTER_ROLE"] == "worker"
    assert worker["permissions"]["allow"] == ["Read"]
    deny = worker["permissions"]["deny"]
    assert deny[:2] == ["WebFetch", "Glob"] and deny.count("WebFetch") == 1
    assert deny[2:] == bundle.roles["worker"]["deny_tools"]
    # another role sees only the bundle layer
    lead = harness.compose(bundle, "lead", ctx("lead")).settings
    assert lead["env"]["LANG"] == "bundle" and "Glob" not in lead["permissions"]["deny"]


def test_integrator_overrides_on_top_of_inherit(tmp_path):
    def mutate(m):
        m["roles"]["integrator"] = {"inherit": "worker", "agent": "agents/integrator.md",
                                    "effort": "max"}
    bundle = harness.load(bundle_copy(tmp_path, mutate))
    flags = harness.compose(bundle, "integrator", ctx("integrator")).flags
    assert flags[flags.index("--effort") + 1] == "max"
    assert flags[flags.index("--model") + 1] == bundle.roles["worker"]["model"]


def _golden(name: str, data) -> None:
    path = GOLDEN / name
    text = json.dumps(data, indent=2, sort_keys=True) + "\n"
    if UPDATE:
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
    assert path.read_text() == text, f"{name} differs; rerun with UPDATE_GOLDEN=1 to review"


@pytest.mark.parametrize("role", ROLES)
def test_compose_snapshot(role, monkeypatch):
    for var in harness.GUARD_FLAGS.values():  # the golden files hold no machine's paths
        monkeypatch.delenv(var, raising=False)
    bundle = harness.load_default()
    out = harness.compose(bundle, role, ctx(role))
    assert out.settings_text == json.dumps(out.settings, indent=2, sort_keys=True) + "\n"
    flags = list(out.flags)
    agents = json.loads(flags[flags.index("--agents") + 1])
    assert agents == {f"cluster-{role}": bundle.agents[role].as_json()}
    flags[flags.index("--agents") + 1] = "<agents json>"
    _golden(f"settings-{role}.json", out.settings)
    _golden(f"launch-{role}.json", {"flags": flags, "env": out.env, "unset": list(out.unset)})
    # deterministic
    assert harness.compose(bundle, role, ctx(role)) == out


@pytest.mark.parametrize("role", ROLES)
def test_compose_invariants(role, monkeypatch):
    for var in harness.GUARD_FLAGS.values():  # the golden files hold no machine's paths
        monkeypatch.delenv(var, raising=False)
    m = manifest()
    out = harness.compose(harness.load_default(), role, ctx(role))
    s = out.settings
    assert s["disableAllHooks"] is False
    assert set(s["hooks"]) == set(harness.HOOK_EVENTS)
    for event, groups in s["hooks"].items():
        c = ctx(role)
        command = (f"cluster hook --home {CLUSTER_HOME} --session {c.session_id} --role {role}"
                   f" --branch {c.branch} --user-home {c.home} --config-dir {c.home}/.claude")
        wait = harness.swap_wait(CLUSTER_HOME)  # waits out an upgrade's swap
        if event == "PreToolUse":  # allows on ALLOW_EXIT only, fails closed otherwise
            command = harness.fail_closed(command, "cluster", CLUSTER_HOME, wait=wait)
            assert "cluster hook" not in command
        else:
            command = wait + command
        assert groups == [{"hooks": [{"type": "command", "command": command}]}], event
    assert "matcher" not in s["hooks"]["PreToolUse"][0]  # every tool: Bash, writes, mcp__*
    assert s["permissions"]["defaultMode"] == m["permission_mode"]
    assert s["autoCompactWindow"] == m["autocompact_window"]
    assert s["agent"] == f"cluster-{role}"
    assert s["includeGitInstructions"] is False
    assert s["disableClaudeAiConnectors"] is True and s["disableBundledSkills"] is True
    assert s["env"]["ENABLE_TOOL_SEARCH"] == "true"
    assert f"{HOME}/.claude/CLAUDE.md" in s["claudeMdExcludes"]
    assert f"{HOME}/.claude/rules/**" in s["claudeMdExcludes"]
    assert f"{HOME}/CLAUDE.md" in s["claudeMdExcludes"]
    assert "/CLAUDE.md" in s["claudeMdExcludes"]
    f = out.flags
    assert f[f.index("--agent") + 1] == f"cluster-{role}"
    assert f[f.index("--setting-sources") + 1] == "project"
    assert f[f.index("--settings") + 1] == ctx(role).settings_path
    assert f[f.index("--autocompact") + 1] == str(m["autocompact_window"])
    assert f[-1] == "--no-chrome"
    assert out.env == {k: v for k, v in s["env"].items() if k.startswith("CLUSTER_")}
    if role in ("lead", "reviewer"):
        assert {"Edit", "Write", "NotebookEdit"} <= set(s["permissions"]["deny"])
    # step 6: the built-in easel plugin's MCP server is the only one the other keys leave on
    assert s["enabledPlugins"]["cc-plugin-easel@builtin"] is False
    if role != "lead":
        # step 6: SendFeedback (~1.9K tokens) and Skill with the project's skill listing (~1.1K)
        assert {"SendFeedback", "Skill"} <= set(s["permissions"]["deny"])


def test_user_memory_include_writes_no_excludes(tmp_path):
    bundle = harness.load(bundle_copy(tmp_path, lambda m: m.update(user_memory="include")))
    assert harness.compose(bundle, "lead", ctx("lead")).settings["claudeMdExcludes"] == []


def test_chrome_on_drops_the_flag_and_order_overrides_model(tmp_path):
    bundle = harness.load(bundle_copy(tmp_path, lambda m: m.update(chrome=True)))
    out = harness.compose(bundle, "worker", ctx("worker", model="sonnet", effort="low"))
    assert "--no-chrome" not in out.flags
    assert out.flags[out.flags.index("--model") + 1] == "sonnet"
    assert out.settings["model"] == "sonnet" and out.settings["effortLevel"] == "low"


def test_compose_refuses_a_mismatched_or_relative_context():
    bundle = harness.load_default()
    with pytest.raises(ValueError):
        harness.compose(bundle, "lead", ctx("worker"))
    with pytest.raises(ValueError):
        harness.compose(bundle, "lead", ctx("lead", settings_path="settings/s.json"))


# -- installation and push check


def test_install_agents_writes_loadable_definitions(tmp_path):
    bundle = harness.load_default()
    paths = harness.install_agents(bundle, tmp_path)
    assert [p.name for p in paths] == [f"cluster-{r}.md" for r in ROLES]
    for role, path in zip(ROLES, paths, strict=True):
        meta, body = harness.parse_agent(path.read_text())
        assert meta["name"] == f"cluster-{role}"
        assert body == bundle.agents[role].prompt


def test_add_installs_immutably_and_ref_errors(tmp_path):
    home = tmp_path / "home"
    assert harness.ref_errors(home, None) == []          # the packaged default
    assert harness.ref_errors(home, "mine@2") == ["bundle mine@2: not installed "
                                                  "(cluster harness add <dir>)"]
    assert harness.ref_errors(home, "bad ref")[0].startswith("bundle reference")
    src = bundle_copy(tmp_path, lambda m: m.update(name="mine", version="2"))
    dest = harness.add(src, home)
    assert dest == home / "bundles" / "mine" / "2"
    assert harness.ref_errors(home, "mine@2") == []
    assert harness.add(src, home) == dest                # same content: no-op
    lead = src / "agents" / "lead.md"
    lead.write_text(lead.read_text() + "\nmore\n")
    with pytest.raises(BundleError, match="already installed"):
        harness.add(src, home)
    bad = bundle_copy(tmp_path / "b", lambda m: m["settings"].update(disableAllHooks=False))
    with pytest.raises(BundleError, match="disableAllHooks"):
        harness.add(bad, home)


def test_the_harness_verb_adds_a_bundle_and_refuses_a_bad_one(tmp_path, cluster_home, capsys):
    """`cluster harness` printed "not implemented" on the first real run"""
    from cluster.cli import main

    src = bundle_copy(tmp_path, lambda m: m.update(name="mine", version="3"))
    assert main(["harness", "add", str(src), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and out["ref"] == "mine@3"
    assert out["path"] == str(cluster_home / "bundles" / "mine" / "3")
    bad = bundle_copy(tmp_path / "b", lambda m: m["settings"].update(disableAllHooks=False))
    assert main(["harness", "add", str(bad), "--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["error"] == "bad_bundle" and any("disableAllHooks" in e for e in out["errors"])
    assert main(["harness", "init", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "bad_args"


def test_bundle_dir_is_shipped_in_the_wheel_layout():
    pkg = Path(harness.__file__).parent
    assert harness.DEFAULT_BUNDLE_DIR == pkg / "bundles" / "default"
    assert sorted(p.name for p in (harness.DEFAULT_BUNDLE_DIR / "agents").iterdir()) == [
        "integrator.md", "lead.md", "reviewer.md", "worker.md"]


# -- a fake-claude session under the composed settings and flags


def _hook_logger(tmp_path: Path) -> tuple[str, Path]:
    log = tmp_path / "hook.log"
    script = tmp_path / "bin" / "cluster"
    script.parent.mkdir()
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "event = json.load(sys.stdin)\n"
        f"with open({str(log)!r}, 'a') as f:\n"
        "    f.write(json.dumps({'argv': sys.argv[1:], 'event': event['hook_event_name'],\n"
        "        'tool': event.get('tool_name'), 'session': os.environ.get('CLUSTER_SESSION'),\n"
        "        'role': os.environ.get('CLUSTER_ROLE')}) + '\\n')\n"
        "a = sys.argv\n"
        "sys.exit(int(os.environ.get('CLUSTER_HOOK_ALLOW_EXIT', '0')))\n")
    script.chmod(0o755)
    return str(script), log


def _spawn(flags: list[str], cwd: Path, name: str) -> subprocess.CompletedProcess:
    return subprocess.run(["claude", "--bg", "-n", name, *flags, "--", "go"], cwd=cwd,
                          capture_output=True, text=True, timeout=30)


def test_fake_session_runs_the_registered_hook(fake_claude: FakeClaude, tmp_path):
    cluster_bin, log = _hook_logger(tmp_path)
    cwd = tmp_path / "wt"
    cwd.mkdir()
    bundle = harness.load_default()
    out = harness.compose(bundle, "worker", ctx(
        "worker", settings_path=str(tmp_path / "settings" / "s.json"), cluster_bin=cluster_bin))
    out.write()
    proc = _spawn(out.flags, cwd, "k-0000000a-worker-t-0000000b-1")
    assert proc.returncode == 0, proc.stderr
    key = "k-0000000a-worker-t-0000000b-1"
    assert fake_claude.bash(key, "echo hi").blocked is False
    fake_claude.tool(key, "Write", {"file_path": str(cwd / "x"), "content": "x"})
    fake_claude.tool(key, "mcp__github__merge_pull_request", {"pull_number": 1})
    fake_claude.end_turn(key)
    fake_claude.fail_turn(key)
    runs = [json.loads(x) for x in log.read_text().splitlines()]
    assert [(r["event"], r["tool"]) for r in runs] == [
        ("PreToolUse", "Bash"), ("PostToolUse", "Bash"),
        ("PreToolUse", "Write"), ("PostToolUse", "Write"),
        ("PreToolUse", "mcp__github__merge_pull_request"),
        ("PostToolUse", "mcp__github__merge_pull_request"),
        ("Stop", None), ("StopFailure", None)]
    assert all(r["argv"][:5] == ["hook", "--home", CLUSTER_HOME, "--session", "s-00000002"]
               and r["session"] == "s-00000002" and r["role"] == "worker" for r in runs)
    saved = fake_claude.respawn_flags(key) or []
    assert saved[saved.index("--settings") + 1] == out.settings_path


def test_fake_session_hook_exit_2_blocks_the_tool(fake_claude: FakeClaude, tmp_path):
    script = tmp_path / "refuse"
    script.write_text("#!/bin/sh\necho refused by cluster hook >&2\nexit 2\n")
    script.chmod(0o755)
    cwd = tmp_path / "clone"
    cwd.mkdir()
    out = harness.compose(harness.load_default(), "lead", ctx(
        "lead", settings_path=str(tmp_path / "s.json"), cluster_bin=str(script)))
    out.write()
    assert _spawn(out.flags, cwd, "lead-1").returncode == 0
    call = fake_claude.bash("lead-1", "git push origin main")
    assert call.blocked and "refused by cluster hook" in call.reason


@pytest.mark.parametrize("swap", ["cluster-nope", "cluster-reviewer"])
def test_fake_session_with_an_undefined_agent_runs_without_agent_type(
        fake_claude: FakeClaude, tmp_path, swap):
    """`--agents` carries only the session's own role, so another role's name is undefined.
    Step 6: the real CLI starts anyway, with the default prompt and no `agent_type`"""
    cwd = tmp_path / "wt"
    cwd.mkdir()
    out = harness.compose(harness.load_default(), "worker", ctx(
        "worker", settings_path=str(tmp_path / "s.json")))
    out.write()
    flags = copy.copy(out.flags)
    flags[flags.index("--agent") + 1] = swap
    assert _spawn(flags, cwd, "w-1").returncode == 0
    assert "agent_type" not in fake_claude.hook_payload("w-1")


def test_fake_session_finds_installed_agents_without_agents_flag(fake_claude, tmp_path):
    cwd = tmp_path / "clone"
    cwd.mkdir()
    bundle = harness.load_default()
    out = harness.compose(bundle, "lead", ctx("lead", settings_path=str(tmp_path / "s.json")))
    out.write()
    flags = list(out.flags)
    i = flags.index("--agents")
    del flags[i:i + 2]
    assert _spawn(flags, cwd, "l-1").returncode == 0
    assert "agent_type" not in fake_claude.hook_payload("l-1")
    harness.install_agents(bundle, cwd, ["lead"])
    assert _spawn(flags, cwd, "l-2").returncode == 0
    assert fake_claude.hook_payload("l-2")["agent_type"] == "cluster-lead"


# -- the pass-through allowlist (review of PR 5)


@pytest.mark.parametrize("key", ["otelHeadersHelper", "awsCredentialExport", "awsAuthRefresh",
                                 "gcpAuthRefresh", "statusLine", "fileSuggestion",
                                 "enableAllProjectMcpServers", "enabledMcpjsonServers",
                                 "cleanupPeriodDays", "autoMemoryEnabled",
                                 "someFutureSetting"])
@pytest.mark.parametrize("where", ["settings", "roles.lead.settings"])
def test_pass_through_refuses_keys_off_the_allowlist(key, where):
    m = manifest()
    target = m["settings"] if where == "settings" else m["roles"]["lead"]["settings"]
    target[key] = "x"
    errors = harness.validate(m)
    assert len(errors) == 1 and errors[0].startswith(f"{where}.{key}: refused: "), errors


@pytest.mark.parametrize("sub", ["additionalDirectories", "disableBypassPermissionsMode"])
def test_permissions_pass_only_allow_ask_deny(sub):
    m = manifest()
    m["settings"]["permissions"] = {sub: []}
    assert harness.validate(m) == [f"settings.permissions.{sub}: refused: not on the "
                                   "pass-through allowlist (permissions.allow, ask, deny)"]


def test_auto_mode_fields_are_allowlisted():
    m = manifest()
    m["auto_mode"] = {"environment": ["a scratch clone"], "soft_deny": ["x"], "rules": []}
    assert harness.validate(m) == ["auto_mode.rules: refused: not an autoMode field "
                                   "(allow, deny, environment, hard_deny, soft_deny)"]
    m["auto_mode"] = {"environment": "a scratch clone"}
    assert harness.validate(m) == ["auto_mode.environment: must be a list of strings"]


def test_check_tracked_settings(tmp_path):
    path = tmp_path / ".claude" / "settings.json"
    assert harness.check_tracked_settings(path) == []
    path.parent.mkdir()
    path.write_text(json.dumps({"permissions": {"allow": ["Read"]}, "disableAllHooks": True,
                                "env": {"CLAUDE_CODE_SIMPLE": "1"}}))
    assert [e.split(":")[0] for e in harness.check_tracked_settings(path)] == [
        "settings.json.disableAllHooks", "settings.json.env.CLAUDE_CODE_SIMPLE"]
    path.write_text("{")
    assert harness.check_tracked_settings(path)[0].startswith("settings.json: unreadable")


def test_auto_memory_is_off_in_every_session():
    for role in ROLES:
        out = harness.compose(harness.load_default(), role, ctx(role))
        assert out.settings["autoMemoryEnabled"] is False


def test_process_env_scrubs_hook_disabling_names_and_adds_no_identity():
    """No CLUSTER_* in the process: a call that starts the daemon would hand it to every later
    session, the user's own included; identity is in the settings file only"""
    out = harness.compose(harness.load_default(), "worker", ctx("worker"))
    base = {"PATH": "/usr/bin", "HOME": "/home/u", "GH_TOKEN": "t", "CLAUDE_CODE_SIMPLE": "1",
            "CLAUDE_CODE_SHELL_PREFIX": "/usr/bin/true", "CLAUDE_ENV_FILE": "/tmp/e",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "x", "CLUSTER_SESSION": "s-forged",
            "GIT_CONFIG_COUNT": "1", "PYTHONPATH": "/tmp", "BASH_ENV": "/tmp/b"}
    assert out.process_env(base) == {"PATH": "/usr/bin", "HOME": "/home/u", "GH_TOKEN": "t"}
    assert out.env.items() <= out.settings["env"].items()


def test_default_reviewer_effort_is_medium():
    roles = harness.load_default().roles
    assert (roles["lead"]["model"], roles["lead"]["effort"]) == ("opus", "high")
    assert (roles["worker"]["model"], roles["worker"]["effort"]) == ("opus", "high")
    assert (roles["reviewer"]["model"], roles["reviewer"]["effort"]) == ("opus", "medium")
    assert roles["integrator"]["effort"] == roles["worker"]["effort"]


def _hook_script(path: Path, body: str) -> str:
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return str(path)


def _run_hook(entries: dict, event: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["/bin/sh", "-c", entries[event][0]["hooks"][0]["command"]],
                          input="{}", capture_output=True, text=True)


@pytest.mark.parametrize(("body", "want_exit", "want_out"), [
    ("cat >/dev/null; echo '{\"ok\":1}'; exit 42", 0, '{"ok":1}'),  # allow, stdout kept
    ("cat >/dev/null; echo '{\"ok\":1}'; exit 0", 2, '{"ok":1}'),   # no decision: refused
    ("cat >/dev/null; echo refused >&2; exit 2", 2, ""),            # its own refusal
    ("cat >/dev/null; exit 1", 2, ""),                               # a crash fails closed
])
def test_the_pretooluse_command_passes_the_hooks_own_codes_and_stdout(tmp_path, body,
                                                                      want_exit, want_out):
    exe = _hook_script(tmp_path / "cluster", body)
    p = _run_hook(harness.hook_entries(exe, "/ch", "s-1"), "PreToolUse")
    assert (p.returncode, p.stdout.strip()) == (want_exit, want_out)


def test_the_pretooluse_command_fails_closed_when_the_binary_is_gone(tmp_path):
    """Removed mid-life (a reinstall, a venv rebuild): the shell's 127, which Claude Code
    would treat as a non-blocking error, becomes 2; not executable (126) too. PostToolUse
    and Stop keep failing open"""
    exe = _hook_script(tmp_path / "cluster", "cat >/dev/null; exit 42")
    entries = harness.hook_entries(exe, "/ch", "s-1")
    assert _run_hook(entries, "PreToolUse").returncode == 0
    os.chmod(exe, 0o644)
    p = _run_hook(entries, "PreToolUse")
    assert p.returncode == 2 and "exit 126" in p.stderr
    os.unlink(exe)
    p = _run_hook(entries, "PreToolUse")
    assert p.returncode == 2 and "could not run or decide (exit 127)" in p.stderr
    assert _run_hook(entries, "PostToolUse").returncode == 127
    assert _run_hook(entries, "Stop").returncode == 127


# -- subclusters, CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS scrub, and Mode A prompts


def test_role_subcluster_and_caps_manifest_validation(tmp_path):
    m = manifest()
    m["roles"]["worker"]["allow_subcluster"] = True
    m["roles"]["worker"]["max_subagents_per_turn"] = 3
    m["roles"]["worker"]["max_subagents_per_session"] = 10
    assert harness.validate(m) == []
    bundle = harness.load(bundle_copy(tmp_path, lambda d: d["roles"]["worker"].update(
        allow_subcluster=True, max_subagents_per_turn=3, max_subagents_per_session=10)))
    assert bundle.roles["worker"]["allow_subcluster"] is True
    assert bundle.roles["worker"]["max_subagents_per_turn"] == 3
    assert bundle.roles["worker"]["max_subagents_per_session"] == 10
    # integrator inherits from worker
    assert bundle.roles["integrator"]["allow_subcluster"] is True
    assert bundle.roles["integrator"]["max_subagents_per_turn"] == 3
    assert bundle.roles["integrator"]["max_subagents_per_session"] == 10
    # default bundle leaves allow_subcluster None and defaults caps to 4 and 12
    default = harness.load_default()
    for role in ROLES:
        assert default.roles[role]["allow_subcluster"] is None
        assert default.roles[role]["max_subagents_per_turn"] == 4
        assert default.roles[role]["max_subagents_per_session"] == 12


@pytest.mark.parametrize("key, value, needle", [
    ("allow_subcluster", "true", "roles.worker.allow_subcluster: must be true or false"),
    ("allow_subcluster", 1, "roles.worker.allow_subcluster: must be true or false"),
    ("max_subagents_per_turn", 0,
     "roles.worker.max_subagents_per_turn: must be a positive integer"),
    ("max_subagents_per_turn", -1,
     "roles.worker.max_subagents_per_turn: must be a positive integer"),
    ("max_subagents_per_turn", True,
     "roles.worker.max_subagents_per_turn: must be a positive integer"),
    ("max_subagents_per_session", 0,
     "roles.worker.max_subagents_per_session: must be a positive integer"),
    ("max_subagents_per_session", False,
     "roles.worker.max_subagents_per_session: must be a positive integer"),
    ("max_subagents_per_session", "12",
     "roles.worker.max_subagents_per_session: must be a positive integer"),
])
def test_bad_subcluster_role_keys_rejected(key, value, needle, tmp_path):
    m = manifest()
    m["roles"]["worker"][key] = value
    assert needle in harness.validate(m)
    with pytest.raises(BundleError):
        harness.load(bundle_copy(tmp_path, lambda d: d["roles"]["worker"].__setitem__(key, value)))


def test_resolve_allow_subcluster_precedence():
    assert harness.resolve_allow_subcluster({"allow_subcluster": None}, None) is False
    assert harness.resolve_allow_subcluster({"allow_subcluster": True}, None) is True
    assert harness.resolve_allow_subcluster({"allow_subcluster": True}, False) is False
    assert harness.resolve_allow_subcluster({"allow_subcluster": False}, True) is True


def test_claude_agent_deny_toggle_for_subclusters(tmp_path):
    default = harness.load_default()
    # Explicit False adds Agent to worker deny list
    w_off = harness.compose(default, "worker", ctx("worker", allow_subcluster=False))
    assert "Agent" in w_off.settings["permissions"]["deny"]
    # Explicit True removes Agent even for lead (which denies Agent in default bundle)
    l_on = harness.compose(default, "lead", ctx("lead", allow_subcluster=True))
    deny = set(l_on.settings["permissions"]["deny"])
    assert "Agent" not in deny
    assert set(harness.SUBCLUSTER_KEEP_DENIED) <= deny
    # Bundle-level allow_subcluster=False adds Agent; order True overrides it
    bundle_off = harness.load(bundle_copy(
        tmp_path / "off", lambda d: d["roles"]["worker"].update(allow_subcluster=False)))
    assert "Agent" in harness.compose(bundle_off, "worker", ctx("worker")).settings[
        "permissions"]["deny"]
    assert "Agent" not in harness.compose(
        bundle_off, "worker", ctx("worker", allow_subcluster=True)
    ).settings["permissions"]["deny"]
    # Bundle-level allow_subcluster=True removes Agent; order False overrides it
    bundle_on = harness.load(bundle_copy(
        tmp_path / "on", lambda d: d["roles"]["lead"].update(allow_subcluster=True)))
    assert "Agent" not in harness.compose(bundle_on, "lead", ctx("lead")).settings[
        "permissions"]["deny"]
    assert "Agent" in harness.compose(
        bundle_on, "lead", ctx("lead", allow_subcluster=False)
    ).settings["permissions"]["deny"]


def test_scrub_env_strips_experimental_agent_teams():
    env = {"PATH": "/usr/bin", "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1",
           "CLAUDE_CODE_SIMPLE": "1"}
    scrubbed = harness.scrub_env(env)
    assert scrubbed == {"PATH": "/usr/bin"}
    assert "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS" not in scrubbed


def test_mode_a_validation_contract_note_in_composed_prompts():
    from cluster.vendors import agy

    bundle = harness.load_default()
    # Worker with subagents enabled
    w = harness.compose(bundle, "worker", ctx("worker", validation_contract="outer_owns_review",
                                              allow_subcluster=True))
    w_prompt = json.loads(w.flags[w.flags.index("--agents") + 1])["cluster-worker"]["prompt"]
    assert "outer_owns_review" in w_prompt
    assert "Do NOT spawn a code-review subagent" in w_prompt
    assert "enabled for this role" in w_prompt
    # Integrator with subagents disabled
    i = harness.compose(bundle, "integrator",
                        ctx("integrator", validation_contract="outer_owns_review",
                            allow_subcluster=False))
    i_prompt = json.loads(i.flags[i.flags.index("--agents") + 1])["cluster-integrator"]["prompt"]
    assert "outer_owns_review" in i_prompt
    assert "disabled for this role" in i_prompt
    # Lead with worker subclusters enabled vs disabled
    l_on = harness.compose(bundle, "lead", ctx("lead", validation_contract="outer_owns_review",
                                               allow_subcluster=False,
                                               worker_allow_subcluster=True))
    l_on_prompt = json.loads(l_on.flags[l_on.flags.index("--agents") + 1])["cluster-lead"]["prompt"]
    assert "outer_owns_review" in l_on_prompt
    assert "Never create review-only tasks" in l_on_prompt
    assert "prefer coarser, cohesive tasks" in l_on_prompt
    l_off = harness.compose(bundle, "lead", ctx("lead", validation_contract="outer_owns_review",
                                                allow_subcluster=False,
                                                worker_allow_subcluster=False))
    l_off_prompt = json.loads(
        l_off.flags[l_off.flags.index("--agents") + 1])["cluster-lead"]["prompt"]
    assert "Worker subclusters (`allow_subcluster`) are disabled" in l_off_prompt
    # Reviewer prompt is untouched
    r = harness.compose(bundle, "reviewer", ctx("reviewer",
                                                validation_contract="outer_owns_review",
                                                allow_subcluster=False))
    r_prompt = json.loads(r.flags[r.flags.index("--agents") + 1])["cluster-reviewer"]["prompt"]
    assert r_prompt == bundle.agents["reviewer"].prompt
    # Agy compose also appends Mode A note when validation_contract is set
    agy_out = agy.VENDOR.compose(bundle, "worker",
                                 ctx("worker", validation_contract="outer_owns_review",
                                     allow_subcluster=True))
    assert "outer_owns_review" in agy_out.settings["system_prompt"]
    assert "Do NOT spawn a code-review subagent" in agy_out.settings["system_prompt"]


def test_safe_path_is_shared_and_drops_unsafe_entries(tmp_path):
    from cluster import guards
    from cluster.vendors import agy

    assert agy.safe_path is harness.safe_path
    assert agy.tmp_roots is harness.tmp_roots
    ch = tmp_path / "ch"
    tree = ch / "clusters" / "k-0000000a" / "wt" / "t-0000000b"
    (tree / "bin").mkdir(parents=True)
    other = ch / "clusters" / "k-0000000a" / "wt" / "t-0000000c" / "bin"
    other.mkdir(parents=True)
    ww = tmp_path / "ww"
    ww.mkdir()
    ww.chmod(0o777)
    custom_tmp = tmp_path / "custom-tmp"
    (custom_tmp / "bin").mkdir(parents=True)
    user_local = "/home/u/.local/bin"
    brew = ["/opt/homebrew/bin"] if os.path.isdir("/opt/homebrew/bin") else []
    kept = ["/usr/bin", "/bin", *brew, user_local]
    dropped = [
        "", ".", "relative/bin",
        f"{tree}/bin", str(other), str(ch),
        "/tmp/x", "/private/tmp/x", "/var/tmp/x", str(custom_tmp / "bin"),
        str(ww),
    ]
    ident = {
        "CLUSTER_HOME": str(ch), "CLUSTER_SESSION": "s-00000002",
        "CLUSTER_ROLE": "worker", "CLUSTER_BRANCH": "work/k-0000000a/t-0000000b",
        "CLUSTER_USER_HOME": "/home/u", "HOME": "/home/u",
    }
    guard = guards.context(ident, str(tree))
    roots = harness.tmp_roots({"TMPDIR": str(custom_tmp)})
    raw = os.pathsep.join([kept[0], *dropped, *kept[1:]])
    assert harness.safe_path(raw, guard, ch, roots) == kept


def test_process_env_filters_unsafe_path_entries(tmp_path):
    ww = tmp_path / "ww"
    ww.mkdir()
    ww.chmod(0o777)
    out = harness.compose(harness.load_default(), "worker", ctx("worker"))
    dirty = os.pathsep.join([
        "/usr/bin",
        ".",
        "",
        "rel/bin",
        f"{CLUSTER_HOME}/clusters/k-0000000a/wt/t-0000000b/bin",
        f"{CLUSTER_HOME}/clusters/k-0000000a/wt/t-other/bin",
        "/tmp/evil",
        "/private/tmp/evil",
        str(ww),
        f"{HOME}/.local/bin",
        "/bin",
    ])
    env = out.process_env({"PATH": dirty, "HOME": HOME})
    assert env["PATH"] == os.pathsep.join(["/usr/bin", f"{HOME}/.local/bin", "/bin"])


def test_resolve_cli_preserves_binary_in_filtered_dir(tmp_path, monkeypatch):
    tmpbin = tmp_path / "tmpbin"
    tmpbin.mkdir()
    fake_cli = tmpbin / "mycli"
    fake_cli.write_text("#!/bin/sh\nexit 0\n")
    fake_cli.chmod(0o755)
    other = tmp_path / "other"
    other.mkdir()
    other_cli = other / "mycli"
    other_cli.write_text("#!/bin/sh\nexit 0\n")
    other_cli.chmod(0o755)
    # Same binary on filtered PATH: returns bare name
    assert harness.resolve_cli("mycli", f"{tmpbin}:/usr/bin", f"{tmpbin}:/usr/bin") == "mycli"
    # Dropped from filtered PATH: returns explicit path
    assert harness.resolve_cli("mycli", f"{tmpbin}:/usr/bin", "/usr/bin") == str(fake_cli)
    # Different binary on filtered PATH (shadowed): returns the original explicit path
    assert harness.resolve_cli("mycli", f"{tmpbin}:{other}", str(other)) == str(fake_cli)
    # Missing everywhere: returns bare name
    assert harness.resolve_cli("no-such-cli-xyz", "/usr/bin", "/usr/bin") == "no-such-cli-xyz"
    # raw_path=None (explicit env omitting PATH): searches os.defpath, never parent os.environ
    monkeypatch.setenv("PATH", str(tmpbin))
    assert harness.resolve_cli("mycli", None, "") == "mycli"
