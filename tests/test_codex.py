"""The Codex adapter (docs/vendors.md 3.3-3.5): composition (`config.toml` parsed back,
`hooks.json`, `auth.json`), golden files for the four roles, the hook translation table, the
guards end to end through the composed hook command, stream parsing, classify and the reset
time, the bundle's `vendors` table, and the capability branches (lead wake, mid-turn mail)"""

import json
import os
import subprocess
import sys
import time
import tomllib
from datetime import datetime
from pathlib import Path

import pytest

from cluster import db, guards, harness, sessions
from cluster.harness import SessionContext
from cluster.vendors import codex, hosted

GOLDEN = Path(__file__).parent / "golden"
UPDATE = os.environ.get("UPDATE_GOLDEN") == "1"
ROLES = ("lead", "worker", "reviewer", "integrator")
CID, TID = "k-0000000a", "t-0000000b"
CH, HOME = "/u/me/.cluster", "/u/me"
BRANCHES = {"worker": f"work/{CID}/{TID}", "integrator": f"work/{CID}/{TID}",
            "lead": f"cluster/{CID}", "reviewer": f"cluster/{CID}"}
V = codex.VENDOR


def ctx(role: str, home: str = CH, user_home: str = HOME, cluster_bin: str = "cluster",
        cwd_override: str | None = None, **kw) -> SessionContext:
    sid = f"s-{ROLES.index(role) + 1:08x}"
    cwd = cwd_override or f"{home}/clusters/{CID}/" + (
        f"wt/{TID}" if role in ("worker", "integrator") else "clone")
    return SessionContext(role=role, session_id=sid, cluster_home=home, home=user_home,
                          branch=BRANCHES[role], cluster_bin=cluster_bin,
                          settings_path=f"{home}/clusters/{CID}/settings/{sid}.json",
                          cluster_id=CID, cwd=cwd, name=f"{CID}-{role}", **kw)


def composed(role: str, bundle: harness.Bundle | None = None, **kw) -> hosted.HostedComposed:
    out = V.compose(bundle or harness.load_default(), role, ctx(role, **kw))
    assert isinstance(out, hosted.HostedComposed)
    return out


def file_of(out: hosted.HostedComposed, name: str) -> str:
    [text] = [t for p, t in out.files.items() if p.endswith("/" + name)]
    return text


def _golden(name: str, text: str) -> None:
    path = GOLDEN / name
    if UPDATE:
        path.write_text(text)
    assert path.read_text() == text, f"{name} differs; rerun with UPDATE_GOLDEN=1 to review"


# -- composition


@pytest.mark.parametrize("role", ROLES)
def test_compose_golden_and_parsed_back(role):
    bundle = harness.load_default()
    out = composed(role, bundle)
    host_dir = f"{CH}.hosts/clusters/{CID}/s-{ROLES.index(role) + 1:08x}"
    assert out.host_dir == host_dir and out.env == {"CODEX_HOME": f"{host_dir}/codex-home"}
    assert set(out.files) == {f"{host_dir}/codex-home/config.toml",
                              f"{host_dir}/codex-home/hooks.json",
                              f"{host_dir}/codex-home/model_catalog.json"}
    config_text, hooks_text = file_of(out, "config.toml"), file_of(out, "hooks.json")
    _golden(f"codex-config-{role}.toml", config_text)
    _golden(f"codex-hooks-{role}.json", hooks_text)
    config = tomllib.loads(config_text)
    assert "model" not in config and "model_reasoning_effort" not in config
    # direct tool mode (D70): the user's catalog with every model direct, named twice
    assert config["model_catalog_json"] == f"{host_dir}/codex-home/model_catalog.json"
    assert out.settings["tool_mode"] == "direct"
    assert out.settings["model_catalog"] == config["model_catalog_json"]
    assert [m["tool_mode"] for m in json.loads(file_of(out, "model_catalog.json"))[
        "models"]] == ["direct", "direct"]
    pre_command = json.loads(hooks_text)["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert (f" --tool-mode direct --codex-home {host_dir}/codex-home --codex-cwd "
            f"{ctx(role).cwd} PreToolUse") in pre_command
    assert "--tool-mode" not in json.loads(hooks_text)["hooks"]["PostToolUse"][0]["hooks"][0][
        "command"]
    assert (config["approval_policy"], config["sandbox_mode"]) == ("never", "workspace-write")
    assert config["developer_instructions"] == bundle.agent_for("codex", role).prompt
    assert config["web_search"] == "disabled" and config["check_for_update_on_startup"] is False
    assert config["sandbox_workspace_write"] == {"network_access": True, "writable_roots": [CH]}
    assert config["history"] == {"persistence": "none"} and config["agents"]["enabled"] is False
    assert config["features"] == codex.FEATURES
    assert config["shell_environment_policy"]["set"] == {
        "CLUSTER_HOME": CH, "CLUSTER_SESSION": f"s-{ROLES.index(role) + 1:08x}",
        "CLUSTER_ROLE": role, "CLUSTER_BRANCH": BRANCHES[role]}
    assert config["projects"] == {ctx(role).cwd: {"trust_level": "untrusted"}}
    hooks = json.loads(hooks_text)["hooks"]
    assert set(hooks) == {"PreToolUse", "PostToolUse"}
    for event, [group] in hooks.items():
        assert group["matcher"] == "*"
        [h] = group["hooks"]
        assert h["type"] == "command" and h["timeout"] == codex.HOOK_TIMEOUT_S
        assert h["command"].startswith("cluster hook --vendor codex --home /u/me/.cluster")
        assert h["command"].endswith(harness.FAIL_CLOSED) == (event == "PreToolUse")
        assert f" --role {role} " in h["command"] and h["command"].split(harness.FAIL_CLOSED)[
            0].endswith(f" {event}")
    assert out.settings["vendor"] == "codex" and out.settings["model"] is None
    assert "CODEX_API_KEY" not in json.dumps(out.settings)
    assert V.compose(bundle, role, ctx(role)) == out  # deterministic


def test_the_lead_prompt_variant_ends_its_turn_and_never_paths_name_codex():
    bundle = harness.load_default()
    lead = bundle.agent_for("codex", "lead").prompt
    assert "End your turn" in lead and "Never leave `cluster wait` running" in lead
    assert "background Bash command" not in lead
    assert "background Bash command" in bundle.agents["lead"].prompt  # Claude's: unchanged
    for role in ROLES:
        text = bundle.agent_for("codex", role).prompt
        assert "`.codex/`" in text and "`~/.codex`" in text and ".claude/settings" not in text
        assert bundle.agent_for("claude", role) is bundle.agents[role]


def test_model_and_effort_come_from_the_context_over_the_bundle(tmp_path):
    def mutate(m):
        m["vendors"]["codex"]["roles"]["worker"].update(model="gpt-5.5", effort="high")
        m["vendors"]["codex"]["sandbox"] = "read-only"
    bundle = harness.load(_bundle_copy(tmp_path, mutate))
    config = tomllib.loads(file_of(composed("worker", bundle), "config.toml"))
    assert (config["model"], config["model_reasoning_effort"]) == ("gpt-5.5", "high")
    assert config["sandbox_mode"] == "read-only"
    # the integrator inherits the worker's vendor entry
    assert tomllib.loads(file_of(composed("integrator", bundle), "config.toml"))["model"] == \
        "gpt-5.5"
    over = tomllib.loads(file_of(composed("worker", bundle, model="o9", effort="minimal"),
                                 "config.toml"))
    assert (over["model"], over["model_reasoning_effort"]) == ("o9", "minimal")
    assert V.role_defaults(bundle, "worker") == ("gpt-5.5", "high")
    assert V.role_defaults(harness.load_default(), "worker") == (None, None)
    with pytest.raises(ValueError, match="effort"):
        composed("worker", bundle, effort="ultra")


@pytest.mark.parametrize("value", [
    "plain", 'quote " and \\ backslash', "line\nbreak\ttab\rcr", "\x00\x01\x1f\x7f",
    "ünïcødé ☃ 𝄞", "'''", '"""', "#not a comment", "", "a\\nb"])
def test_toml_strings_parse_back(value):
    doc = codex.toml_doc({"k": value, "list": [value, value]},
                         {f"projects.{codex.toml_string(value)}": {"v": value},
                          "x": {"weird key.with dot": value}})
    parsed = tomllib.loads(doc)
    assert parsed["k"] == value and parsed["list"] == [value, value]
    assert parsed["projects"][value] == {"v": value}
    assert parsed["x"] == {"weird key.with dot": value}


def test_a_cwd_with_quotes_and_spaces_is_one_untrusted_project():
    c = ctx("worker", home='/u/me/my "odd" home')
    out = V.compose(harness.load_default(), "worker", c)
    config = tomllib.loads(file_of(out, "config.toml"))  # type: ignore[arg-type]
    assert config["projects"] == {c.cwd: {"trust_level": "untrusted"}}
    assert config["sandbox_workspace_write"]["writable_roots"] == ['/u/me/my "odd" home']
    hook = json.loads(file_of(out, "hooks.json"))["hooks"]["PreToolUse"][0]["hooks"][0]  # type: ignore[arg-type]
    assert "--home '/u/me/my \"odd\" home'" in hook["command"]


def test_compose_needs_the_cluster_id_and_the_matching_role():
    c = ctx("worker")
    with pytest.raises(ValueError, match="cluster id"):
        V.compose(harness.load_default(), "worker", SessionContext(**{**c.__dict__,
                                                                      "cluster_id": None}))
    with pytest.raises(ValueError, match="context is for"):
        V.compose(harness.load_default(), "lead", c)


# -- auth.json


def _spec(tmp_path: Path) -> dict:
    return {"codex_home": str(tmp_path / "host" / "codex-home")}


def test_auth_json_links_to_the_users_login(tmp_path):
    spec = _spec(tmp_path)
    link = Path(spec["codex_home"]) / "auth.json"
    V.prepare_host(spec, {"HOME": str(tmp_path / "home")})
    assert link.is_symlink() and link.readlink() == tmp_path / "home" / ".codex" / "auth.json"
    V.prepare_host(spec, {"CODEX_HOME": str(tmp_path / "ch"), "HOME": str(tmp_path / "home")})
    assert link.readlink() == tmp_path / "ch" / "auth.json"


def test_an_api_key_means_no_link_and_a_refreshed_copy_is_kept(tmp_path):
    spec = _spec(tmp_path)
    link = Path(spec["codex_home"]) / "auth.json"
    V.prepare_host(spec, {"HOME": str(tmp_path)})
    V.prepare_host(spec, {"HOME": str(tmp_path), "CODEX_API_KEY": "sk-x"})
    assert not link.exists() and not link.is_symlink()
    link.write_text("{}")  # the CLI replaced the link by a refreshed copy
    V.prepare_host(spec, {"HOME": str(tmp_path)})
    assert not link.is_symlink() and link.read_text() == "{}"


# -- hook translation

PATCH = ("*** Begin Patch\n*** Add File: src/new.py\n+x\n*** Update File: src/old.py\n"
         "@@\n-a\n+b\n*** Move to: src/moved.py\n*** Delete File: src/gone.py\n*** End Patch\n")

ONE = "*** Begin Patch\n*** Update File: ok.txt\n@@\n-a\n+b\n*** End Patch"
REFUSED = (codex.REFUSAL_TOOL, {"rule": codex.APPLY_PATCH_RULE,
                                "detail": codex.APPLY_PATCH_HOW})

TRANSLATE: list[tuple[str, object, list[tuple[str, dict]]]] = [
    ("Bash", {"command": "ls -la"}, [("Bash", {"command": "ls -la"})]),
    ("shell", {"command": ["bash", "-lc", "git status && ls"]},
     [("Bash", {"command": "git status && ls"})]),
    ("shell", {"command": ["/bin/zsh", "-c", "pwd"]}, [("Bash", {"command": "pwd"})]),
    ("shell", {"command": ["git", "commit", "-m", "a b"]},
     [("Bash", {"command": "git commit -m 'a b'"})]),
    ("exec_command", {"cmd": "make test", "workdir": "/w/x y"},
     [("Bash", {"command": "cd '/w/x y' && make test"})]),
    ("local_shell", {"command": ["bash", "-c", "echo hi", "extra"]},
     [("Bash", {"command": "bash -c 'echo hi' extra"})]),
    ("shell", {"command": ["apply_patch", PATCH]},
     [("Write", {"file_path": "src/new.py"}), ("Edit", {"file_path": "src/old.py"}),
      ("Edit", {"file_path": "src/moved.py"}), ("Edit", {"file_path": "src/gone.py"})]),
    ("shell", {"command": f"apply_patch <<'EOF'\n{PATCH}EOF"},
     [("Write", {"file_path": "src/new.py"}), ("Edit", {"file_path": "src/old.py"}),
      ("Edit", {"file_path": "src/moved.py"}), ("Edit", {"file_path": "src/gone.py"})]),
    ("apply_patch", {"input": PATCH},
     [("Write", {"file_path": "src/new.py"}), ("Edit", {"file_path": "src/old.py"}),
      ("Edit", {"file_path": "src/moved.py"}), ("Edit", {"file_path": "src/gone.py"})]),
    # a shell call is a patch only when the WHOLE invocation is one apply_patch
    ("shell", {"command": ["apply_patch", ONE], "workdir": "/w"},
     [("Edit", {"file_path": "/w/ok.txt"})]),
    ("shell", {"command": f'apply_patch << "P1"\n{ONE}\nP1\n'},
     [("Edit", {"file_path": "ok.txt"})]),
    # any other shell form of apply_patch, or patch text in a shell call: the Bash command it
    # is, then refused (F2: Codex applies `cd <dir> && apply_patch` in <dir>)
    ("Bash", {"command": f"git push origin HEAD:main; echo '{ONE}'"},
     [("Bash", {"command": f"git push origin HEAD:main; echo '{ONE}'"}), REFUSED]),
    ("shell", {"command": f"apply_patch <<'EOF'\n{ONE}\nEOF\ngit push origin HEAD:main"},
     [("Bash", {"command": f"apply_patch <<'EOF'\n{ONE}\nEOF\ngit push origin HEAD:main"}),
      REFUSED]),
    ("shell", {"command": f"apply_patch <<'EOF'\n{ONE}\nEOF\nrm -rf /\nEOF"},
     [("Bash", {"command": f"apply_patch <<'EOF'\n{ONE}\nEOF\nrm -rf /\nEOF"}), REFUSED]),
    ("shell", {"command": f"apply_patch <<EOF\n{ONE}\n$(git push origin HEAD:main)\nEOF"},
     [("Bash", {"command": f"apply_patch <<EOF\n{ONE}\n$(git push origin HEAD:main)\nEOF"}),
      REFUSED]),
    ("shell", {"command": ["apply_patch", ONE, "--extra"]},
     [("Bash", {"command": f"apply_patch '{ONE}' --extra"}), REFUSED]),
    ("shell", {"command": ["bash", "-lc", f"cd /x && apply_patch <<'EOF'\n{ONE}\nEOF"]},
     [("Bash", {"command": f"cd /x && apply_patch <<'EOF'\n{ONE}\nEOF"}), REFUSED]),
    ("exec_command", {"cmd": "cat x.patch | apply_patch"},
     [("Bash", {"command": "cat x.patch | apply_patch"}), REFUSED]),
    ("shell", {"command": ["applypatch", ONE]}, [("Edit", {"file_path": "ok.txt"})]),
    # an Edit/Write is checked by its file_path AND every patch header its input carries
    ("Write", {"file_path": "/etc/x", "content": ONE},
     [("Write", {"file_path": "/etc/x", "content": ONE}), ("Edit", {"file_path": "ok.txt"})]),
    ("apply_patch", {"patch": "*** Begin Patch\n*** Update File: /abs/a.py\n*** End Patch"},
     [("Edit", {"file_path": "/abs/a.py"})]),
    ("Edit", {"file_path": "a.py", "old_string": "x", "new_string": "y"},
     [("Edit", {"file_path": "a.py", "old_string": "x", "new_string": "y"})]),
    ("Write", {"file_path": "a.py", "content": "x"},
     [("Write", {"file_path": "a.py", "content": "x"})]),
    ("mcp__github__get_issue", {"n": 1}, [("mcp__github__get_issue", {"n": 1})]),
    ("view_image", {"path": "/w/a.png"}, [("Read", {"file_path": "/w/a.png"})]),
    ("update_plan", {"plan": [1]}, [("update_plan", {})]),
]


@pytest.mark.parametrize(("tool", "tool_input", "want"), TRANSLATE,
                         ids=[f"{t}-{i}" for i, (t, _, _) in enumerate(TRANSLATE)])
def test_translation_table(tool, tool_input, want):
    assert codex.translate(tool, tool_input, pre=True) == want


@pytest.mark.parametrize(("tool", "tool_input", "reason"), [
    ("web_search", {"q": "x"}, "not one the cluster knows"),
    ("spawn_agent", {}, "not one the cluster knows"),
    ("", {}, "without a name"),
    (None, {}, "without a name"),
    ("apply_patch", {"input": "*** Begin Patch\n*** End Patch"}, "no path"),
    ("apply_patch", {"input": "no patch at all"}, "no path"),
    ("shell", {"command": ["apply_patch", "*** Begin Patch\nnothing\n"]}, "no path"),
    ("Bash", {"command": 3}, "readable command"),
    ("Bash", {"command": "  "}, "readable command"),
    ("Bash", {}, "readable command"),
    ("view_image", {}, "without a path"),
])
def test_unmapped_or_unreadable_calls_are_refused_before_they_run(tool, tool_input, reason):
    with pytest.raises(ValueError, match=reason):
        codex.translate(tool, tool_input, pre=True)


def test_a_post_tool_use_keeps_an_unknown_tool_under_its_name():
    assert codex.translate("web_search", {"q": "x"}, pre=False) == [("web_search", {})]


def test_hook_payloads_keep_the_fields_and_split_a_patch():
    base = {"hook_event_name": "PreToolUse", "session_id": "th", "cwd": "/w", "model": "m",
            "transcript_path": "/t", "permission_mode": "bypassPermissions", "turn_id": "u",
            "tool_use_id": "call_1", "extra": "dropped"}
    [one] = V.hook_payloads(json.dumps({**base, "tool_name": "Bash",
                                        "tool_input": {"command": "ls"}})) or []
    got = json.loads(one)
    assert got == {**{k: v for k, v in base.items() if k != "extra"}, "tool_name": "Bash",
                   "tool_input": {"command": "ls"}, "cluster:cwd_is_the_commands": True}
    many =V.hook_payloads(json.dumps({**base, "tool_name": "apply_patch",
                                       "tool_input": {"input": PATCH}})) or []
    assert [json.loads(p)["tool_input"]["file_path"] for p in many] == [
        "src/new.py", "src/old.py", "src/moved.py", "src/gone.py"]
    # never passed on untranslated: an event the cluster does not register, or none, refuses
    unnamed = {k: v for k, v in base.items() if k != "hook_event_name"}
    for event in ({"hook_event_name": "Stop"}, {}):
        with pytest.raises(ValueError, match="no hook event"):
            V.hook_payloads(json.dumps({**unnamed, **event, "tool_name": "Bash",
                                        "tool_input": {"command": "ls"}}))
    del base["hook_event_name"]
    [named] = V.hook_payloads(json.dumps({**base, "tool_name": "exec_command",
                                          "tool_input": {"cmd": "ls"}}), "PreToolUse") or []
    assert json.loads(named)["hook_event_name"] == "PreToolUse"
    base["hook_event_name"] = "PreToolUse"
    assert V.hook_payloads("not json") is None and V.hook_payloads("[1]") is None
    assert V.hook_payload(json.dumps({**base, "tool_name": "apply_patch",
                                      "tool_input": {"input": PATCH}})) is None
    with pytest.raises(ValueError):
        V.hook_payloads(json.dumps({**base, "tool_name": "web_search", "tool_input": {}}))


@pytest.mark.parametrize(("raw", "arg", "want"), [
    ('{"hook_event_name": "PostToolUse"}', None, True),
    ('{"hook_event_name": "PostToolUse"}', "PostToolUse", True),
    ("garbage", "PostToolUse", True),
    ('{"hook_event_name": "PreToolUse"}', "PostToolUse", False),
    ('{"hook_event_name": "PostToolUse"}', "PreToolUse", False),
    ("garbage", None, False),
    ('{"hook_event_name": "Stop"}', None, False),
])
def test_only_a_named_post_tool_use_is_not_a_pre_tool_one(raw, arg, want):
    assert V.not_pre_tool(raw, arg) is want


def test_agent_type_and_guarded_paths():
    assert V.agent_type(None, {"CLUSTER_ROLE": "worker"}) == "cluster-worker"
    assert V.guarded_paths("/u/me/") == ("/u/me/.codex",)
    assert V.check_model("gpt-5.5") and not V.check_model("bad model;")


# -- the guards end to end through the composed hook command


@pytest.fixture
def cluster_bin(tmp_path) -> str:
    """A `cluster` executable that is this checkout's (no spaces in its path)"""
    path = tmp_path / "bin" / "cluster"
    path.parent.mkdir()
    path.write_text(f"#!/bin/sh\nexec {sys.executable} -m cluster \"$@\"\n")
    path.chmod(0o755)
    return str(path)


def _hook_call(command: str, payload: dict, cwd: Path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLUSTER_")}
    return subprocess.run(["/bin/sh", "-c", command], input=json.dumps(payload),
                          capture_output=True, text=True, env=env, cwd=str(cwd), timeout=60)


@pytest.fixture
def worker_hook(cluster_home, cluster_bin, tmp_path):
    home = str(cluster_home)
    out = V.compose(code_mode(tmp_path), "worker",
                    ctx("worker", home=home, user_home=str(tmp_path / "test-user-home"),
                        cluster_bin=cluster_bin))
    pre = json.loads(file_of(out, "hooks.json"))["hooks"]["PreToolUse"][0]["hooks"][0]  # type: ignore[arg-type]
    wt = cluster_home / "clusters" / CID / "wt" / TID
    wt.mkdir(parents=True)
    return pre["command"], wt


def _codex_payload(wt: Path, tool: str, tool_input: dict) -> dict:
    return {"hook_event_name": "PreToolUse", "session_id": "th-1", "cwd": str(wt),
            "transcript_path": f"{wt}/.t.jsonl", "model": "m",
            "permission_mode": "bypassPermissions", "turn_id": "turn-1",
            "tool_use_id": "call_1", "tool_name": tool, "tool_input": tool_input}


@pytest.mark.parametrize(("tool", "tool_input", "rule"), [
    ("shell", {"command": ["bash", "-lc", "git push origin HEAD:refs/heads/trunk"]},
     "push_other_branch"),
    ("Bash", {"command": "git push origin HEAD:main"}, "push_other_branch"),
    ("apply_patch", {"input": "*** Begin Patch\n*** Add File: {outside}/x.py\n+x\n"
                              "*** End Patch"}, "write_outside"),
    ("apply_patch", {"input": "*** Begin Patch\n*** Add File: ok.py\n+x\n*** Update File: "
                              "../../../../../elsewhere.py\n*** End Patch"}, "write_outside"),
    ("apply_patch", {"input": "*** Begin Patch\n*** Add File: .codex/config.toml\n+x\n"
                              "*** End Patch"}, "vendor_config"),
    ("shell", {"command": ["codex", "exec", "-"]}, "vendor_child"),
    ("web_search", {"q": "x"}, "vendor"),
    # patch text in a shell call never hides the command around it
    ("Bash", {"command": "git push origin HEAD:main; echo '*** Begin Patch\n"
                         "*** Update File: ok.txt'"}, "push_other_branch"),
    ("shell", {"command": "apply_patch <<'EOF'\n*** Begin Patch\n*** Update File: ok.txt\n"
                          "*** End Patch\nEOF\ngit push origin HEAD:main"}, "push_other_branch"),
    ("shell", {"command": ["bash", "-lc", "echo '*** Begin Patch\n*** Add File: {outside}/x\n'"
                                          " > notes.txt"]}, "apply_patch_shell"),
])
def test_the_guards_refuse_through_the_codex_hook_command(worker_hook, tmp_path, tool,
                                                         tool_input, rule):
    command, wt = worker_hook
    tool_input = json.loads(json.dumps(tool_input).replace("{outside}", str(tmp_path / "o")))
    p = _hook_call(command, _codex_payload(wt, tool, tool_input), wt)
    assert p.returncode == 2, (p.stdout, p.stderr)
    assert f"refused ({rule})" in p.stderr


@pytest.mark.parametrize(("tool", "tool_input"), [
    ("shell", {"command": ["bash", "-lc", "cat README.md"]}),
    ("apply_patch", {"input": "*** Begin Patch\n*** Add File: src/ok.py\n+x\n*** End Patch"}),
    ("shell", {"command": ["bash", "-lc", f"git push origin HEAD:refs/heads/work/{CID}/{TID}"]}),
    ("update_plan", {"plan": []}),
])
def test_the_codex_hook_command_allows_the_sessions_own_work(worker_hook, tool, tool_input):
    command, wt = worker_hook
    p = _hook_call(command, _codex_payload(wt, tool, tool_input), wt)
    assert p.returncode == 0, p.stderr
    assert p.stdout == ""


def test_new_vendor_guard_rules(tmp_path):
    ch = str(tmp_path / "ch")
    env = {"CLUSTER_ROLE": "worker", "CLUSTER_SESSION": "s-1", "CLUSTER_HOME": ch,
           "CLUSTER_BRANCH": f"work/{CID}/{TID}", "HOME": str(tmp_path / "h")}
    c = guards.context(env, f"{ch}/clusters/{CID}/wt/{TID}")

    def rule(command: str) -> str | None:
        r = guards.check_command(command, c).refusal
        return r.rule if r else None

    assert rule("codex exec hi") == rule("/opt/bin/agy -p x") == "vendor_child"
    assert rule("env codex exec -") == rule("bash -c 'codex exec -'") == "vendor_child"
    assert rule("codex --version") is None
    assert rule("echo x > .codex/config.toml") == "vendor_config"
    assert rule("mkdir -p .agents") == rule("echo x > AGENTS.override.md") == "vendor_config"
    assert rule("echo x > AGENTS.md") is None and rule("cat README.md") is None


def _parity_ctx(tmp_path: Path, named: Path | None = None) -> guards.Context:
    ch = str(tmp_path / "ch")
    env = {"CLUSTER_ROLE": "worker", "CLUSTER_SESSION": "s-1", "CLUSTER_HOME": ch,
           "CLUSTER_BRANCH": f"work/{CID}/{TID}", "HOME": str(tmp_path / "h")}
    if named is not None:
        env["CLUSTER_VENDOR_HOME"] = str(named)
    return guards.context(env, f"{ch}/clusters/{CID}/wt/{TID}")


def _bash(c: guards.Context, command: str) -> str | None:
    r = guards.check_command(command, c).refusal
    return r.rule if r else None


def _tool(c: guards.Context, tool: str, **tool_input) -> str | None:
    r = guards.decide(tool, tool_input, c).refusal
    return r.rule if r else None


# what `~/.claude` gets, and what each Codex / Gemini home gets: the same treatment
PARITY = [
    # (branch, `~/.claude` case, its rule, the vendor case, its rule)
    ("bash write", "echo x > ~/.claude/x.json", "claude_config",
     "echo x > ~/.codex/config.toml", "vendor_home"),
    ("bash write", "echo x > ~/.claude/x.json", "claude_config",
     "echo x > ~/.gemini/settings.json", "vendor_home"),
    # reads: `~/.claude` allowed; the other CLIs' homes refused by default (F9, reverses D46)
    ("bash read", "cat ~/.claude/settings.json", None, "cat ~/.codex/config.toml",
     "vendor_home"),
    ("bash read", "cat ~/.claude/settings.json", None, "cat ~/.gemini/settings.json",
     "vendor_home"),
    ("bash read transcripts", "cat ~/.claude/projects/a.jsonl", "transcripts",
     "cat ~/.codex/sessions/a.jsonl", "transcripts"),
    ("bash recursive read above transcripts", "grep -r x ~/.claude", "transcripts",
     "grep -r x ~/.codex", "transcripts"),
    ("bash read credentials", "cat ~/.config/gh/hosts.yml", "credentials",
     "cat ~/.codex/auth.json", "credentials"),
]


@pytest.mark.parametrize(("branch", "claude_cmd", "claude_rule", "vendor_cmd", "vendor_rule"),
                         PARITY, ids=[f"{b}-{i}" for i, (b, *_rest) in enumerate(PARITY)])
def test_vendor_homes_are_guarded_as_the_claude_home_is(tmp_path, branch, claude_cmd,
                                                         claude_rule, vendor_cmd, vendor_rule):
    c = _parity_ctx(tmp_path)
    assert _bash(c, claude_cmd) == claude_rule
    assert _bash(c, vendor_cmd) == vendor_rule


def test_vendor_homes_through_the_tools_and_mcp(tmp_path):
    c = _parity_ctx(tmp_path)
    h = str(tmp_path / "h")
    # write tools: refused in both homes
    assert _tool(c, "Write", file_path=f"{h}/.claude/x.json") == "claude_config"
    assert _tool(c, "Write", file_path=f"{h}/.codex/config.toml") == "vendor_home"
    assert _tool(c, "Edit", file_path=f"{h}/.gemini/settings.json") == "vendor_home"
    # read tools: `~/.claude` allowed but transcripts, a glob above them, and logins; the
    # other CLIs' homes refused
    assert _tool(c, "Read", file_path=f"{h}/.claude/settings.json") is None
    assert _tool(c, "Read", file_path=f"{h}/.codex/config.toml") == "vendor_home"
    assert _tool(c, "Read", file_path=f"{h}/.claude/projects/a.jsonl") == "transcripts"
    assert _tool(c, "Read", file_path=f"{h}/.codex/sessions/a.jsonl") == "transcripts"
    assert _tool(c, "Grep", pattern="x", path=f"{h}/.claude") == "transcripts"
    assert _tool(c, "Grep", pattern="x", path=f"{h}/.codex") == "transcripts"
    assert _tool(c, "Glob", pattern=f"{h}/.codex/**/*.jsonl") == "transcripts"
    assert _tool(c, "Read", file_path=f"{h}/.codex/auth.json") == "credentials"
    # mcp: the same list refuses both
    assert _tool(c, "mcp__fs__write_file", path=f"{h}/.claude/x.json") == "claude_config"
    assert _tool(c, "mcp__fs__write_file", path=f"{h}/.codex/config.toml") == "vendor_home"
    assert _tool(c, "mcp__fs__write_file",
                 path=f"{c.own[0]}/.codex/config.toml") == "vendor_config"
    assert _tool(c, "mcp__fs__read_file", path=f"{h}/.codex/sessions/a") == "transcripts"
    assert _tool(c, "mcp__fs__read_file", path=f"{h}/.codex/config.toml") == "vendor_home"


def test_the_named_codex_home_and_its_login_are_guarded_through_links(tmp_path):
    real = tmp_path / "real-codex"
    real.mkdir()
    (real / "auth.json").write_text("{}")
    named = tmp_path / "codex-link"
    named.symlink_to(real)
    c = _parity_ctx(tmp_path, named)
    assert str(real) in c.vendor_homes and str(named) in c.vendor_homes
    for home in (real, named):
        assert _bash(c, f"echo x > {home}/config.toml") == "vendor_home"
        assert _tool(c, "Write", file_path=f"{home}/config.toml") == "vendor_home"
        assert _bash(c, f"cat {home}/auth.json") == "credentials"
        assert _tool(c, "Read", file_path=f"{home}/auth.json") == "credentials"
        assert _tool(c, "Read", file_path=f"{home}/sessions/a.jsonl") == "transcripts"
    # a link in the worktree to the login: written or read through it, still refused
    wt = Path(c.own[0])
    wt.mkdir(parents=True)
    (wt / "a.json").symlink_to(real / "auth.json")
    assert _bash(c, "echo x > a.json") == "credentials"
    assert _tool(c, "Write", file_path=str(wt / "a.json")) == "credentials"
    assert _tool(c, "Read", file_path=str(wt / "a.json")) == "credentials"
    # every session host directory (a transcript, a CODEX_HOME whose auth.json links to the
    # login) is guarded as Claude's transcripts directory: no read, no write, any tool
    session_home = f"{c.cluster_home}.hosts/clusters/{CID}/s-1/codex-home"
    assert _tool(c, "Write", file_path=f"{session_home}/auth.json") == "transcripts"
    assert _tool(c, "Read", file_path=f"{session_home}/auth.json") == "transcripts"
    assert _bash(c, f"cat {session_home}/config.toml") == "transcripts"
    assert _bash(c, f"echo x > {session_home}/auth.json") == "transcripts"


def test_the_hook_command_names_the_resolved_codex_home(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    assert V.user_dir({"CODEX_HOME": str(tmp_path / "link")}, "/u/me") == str(real)
    assert V.user_dir({}, str(tmp_path)) == os.path.realpath(tmp_path / ".codex")
    assert V.user_dir({"CODEX_HOME": "relative"}, str(tmp_path)) == os.path.realpath(
        tmp_path / ".codex")
    (real / "models_cache.json").write_text(json.dumps({"models": [{"slug": "m"}]}))
    out = V.compose(harness.load_default(), "worker",
                    ctx("worker", home=str(tmp_path / "ch"), vendor_home=str(real)))
    pre = json.loads(file_of(out, "hooks.json"))["hooks"]["PreToolUse"][0]["hooks"][0]  # type: ignore[arg-type]
    assert f" --vendor-home {real} --tool-mode direct " in pre["command"]
    assert out.settings["user_codex_home"] == str(real)
    # the session's auth.json links into the home the hook guards, whatever the env says
    V.prepare_host(out.settings, {"CODEX_HOME": "/elsewhere"})
    link = Path(out.settings["codex_home"]) / "auth.json"
    try:
        assert link.readlink() == real / "auth.json"
    finally:
        link.unlink()


# -- stream events, usage, classify, the reset time


def test_stream_events():
    E = hosted.Event
    assert codex.parse_event({"type": "thread.started", "thread_id": "th"}) == [E("session",
                                                                                   "th")]
    usage = {"input_tokens": 1000, "cached_input_tokens": 400, "cache_write_input_tokens": 5,
             "output_tokens": 30, "reasoning_output_tokens": 20}
    assert codex.parse_event({"type": "turn.completed", "usage": usage}) == [
        E("usage_total", usage), E("end")]
    assert V.turn_usage(usage, None) == {"input_tokens": 600, "cache_read_input_tokens": 400,
                                         "cache_creation_input_tokens": 5,
                                         "output_tokens": 30}
    assert codex.parse_event({"type": "turn.failed", "error": {"message": "boom"}}) == [
        E("failure", "boom")]
    assert codex.parse_event({"type": "turn.failed"}) == [E("failure", "turn failed")]
    assert codex.parse_event({"type": "error", "message": "retrying"}) == [E("error",
                                                                             "retrying")]
    assert codex.parse_event({"type": "item.completed",
                              "item": {"type": "agent_message", "text": "hi"}}) == [E("text",
                                                                                     "hi")]
    for other in ({"type": "item.completed", "item": {"type": "command_execution"}},
                  {"type": "turn.started"}, {"type": "item.started"}, {}):
        assert codex.parse_event(other) == []


def test_usage_mapping_ignores_what_is_not_a_count():
    assert codex.canonical_usage(None) is None
    assert codex.canonical_usage({"input_tokens": 5, "cached_input_tokens": 9,
                                  "output_tokens": True, "reasoning_output_tokens": -3}) == {
        "input_tokens": 0, "cache_read_input_tokens": 9, "cache_creation_input_tokens": 0,
        "output_tokens": 0}


def _at(y, mo, d, h, mi) -> float:
    return datetime(y, mo, d, h, mi).timestamp()


@pytest.mark.parametrize(("text", "now", "want"), [
    ("You've hit your usage limit. Try again at 3:05 PM.", _at(2026, 12, 7, 10, 0),
     _at(2026, 12, 7, 15, 5)),
    ("You've hit your usage limit. Try again at 3:05 PM.", _at(2026, 12, 7, 16, 0),
     _at(2026, 12, 8, 15, 5)),
    ("try again at 12:30 am", _at(2026, 12, 7, 10, 0), _at(2026, 12, 8, 0, 30)),
    ("Try again at 17:45.", _at(2026, 12, 7, 10, 0), _at(2026, 12, 7, 17, 45)),
    ("Try again at Dec 9th, 2026 3:05 PM.", _at(2026, 12, 7, 10, 0), _at(2026, 12, 9, 15, 5)),
    ("Try again at January 2, 2027 9:00 AM", _at(2026, 12, 7, 10, 0), _at(2027, 1, 2, 9, 0)),
    ("usage limit|1765000000", 0.0, 1765000000.0),
    ("Try again later.", 0.0, None),
    ("Try again at 13:05 PM", 0.0, None),
    ("Try again at 25:00", 0.0, None),
    ("", 0.0, None),
])
def test_reset_time(text, now, want):
    assert codex.reset_at(text, now) == want


def test_classify():
    assert isinstance(V.classify("sh: codex: not found", 127), sessions.CliMissing)
    limit = V.classify("You've hit your usage limit. Try again at 3:05 PM.", 1)
    assert isinstance(limit, sessions.UsageLimit)
    assert limit.detail.rsplit("|", 1)[1].isdigit()
    assert int(limit.detail.rsplit("|", 1)[1]) > time.time() - 60
    later = V.classify("You've hit your usage limit. Try again later.", 1)
    assert isinstance(later, sessions.UsageLimit) and "|" not in later.detail
    for auth in ("Not logged in", "Run `codex login`", "HTTP 401 Unauthorized",
                 "refresh token expired", "Invalid API key"):
        assert isinstance(V.classify(auth, 1), sessions.AuthFailed), auth
    other = V.classify("thread panicked", 101)
    assert type(other) is sessions.StartFailed
    empty = V.classify("", 3)
    assert isinstance(empty, sessions.StartFailed) and empty.detail == "codex exited 3"


def test_turn_argv():
    assert codex.turn_argv("codex", "/w", None) == [
        "codex", "exec", "-C", "/w", "--skip-git-repo-check", "--json",
        "--dangerously-bypass-hook-trust", "--strict-config", "-"]
    # every flag and override BEFORE `resume <id>`, the prompt (`-`) last
    assert codex.turn_argv("codex", "/w", "th", ["a=1"]) == [
        "codex", "exec", "-C", "/w", "--skip-git-repo-check", "--json",
        "--dangerously-bypass-hook-trust", "--strict-config", "-c", "a=1", "resume", "th",
        "-"]
    for bad in ("--dangerously-bypass-approvals-and-sandbox", "-", "a b", ""):
        with pytest.raises(ValueError):
            codex.turn_argv("codex", "/w", bad or "\n")


def test_the_security_settings_are_passed_as_overrides_too():
    argv = V.turn_argv({"cwd": "/w", "cluster_home": CH, "sandbox": "workspace-write",
                        "codex_home": f"{CH}/h/codex-home"}, "th")
    overrides = dict(argv[i + 1].split("=", 1) for i, a in enumerate(argv) if a == "-c")
    parsed = {k: tomllib.loads(f"v = {v}")["v"] for k, v in overrides.items()}
    assert parsed == {
        "features.hooks": True, "sandbox_mode": "workspace-write", "approval_policy": "never",
        "sandbox_workspace_write.network_access": True,
        "sandbox_workspace_write.writable_roots": [CH],
        "web_search": "disabled", "agents.enabled": False,
        "shell_environment_policy.exclude": ["CODEX_HOME", "CODEX_API_KEY"],
        "shell_environment_policy.set.CLUSTER_HOST_DIR": f"{CH}/h"}
    assert argv.index("resume") > max(i for i, a in enumerate(argv) if a.startswith("-") and
                                      a != "-")
    with pytest.raises(ValueError, match="sandbox"):
        V.turn_argv({"cwd": "/w", "cluster_home": CH, "sandbox": "danger-full-access",
                     "codex_home": CH}, None)


# -- the bundle's `vendors` table


def code_mode(tmp_path: Path) -> harness.Bundle:
    """The default bundle in code tool mode (D70): for payloads made by hand, which no rollout
    backs (direct mode refuses every such shell call)"""
    return harness.load(_bundle_copy(tmp_path / "code-mode", lambda m: m["vendors"][
        "codex"].update(tool_mode="code")))


def _bundle_copy(tmp_path: Path, mutate=None) -> Path:
    import shutil

    root = tmp_path / "bundle"
    shutil.copytree(harness.DEFAULT_BUNDLE_DIR, root)
    if mutate is not None:
        m = json.loads((root / "manifest.json").read_text())
        mutate(m)
        (root / "manifest.json").write_text(json.dumps(m))
    return root


@pytest.mark.parametrize(("vendors_table", "error"), [
    ([], "vendors: must be an object"),
    ({"nope": {}}, "vendors.nope: unknown vendor"),
    ({"codex": []}, "vendors.codex: must be an object"),
    ({"codex": {"color": "red"}}, "vendors.codex.color: unknown key"),
    ({"codex": {"sandbox": "danger-full-access"}}, "vendors.codex.sandbox: must be one of"),
    ({"codex": {"tool_permission": "x"}}, "vendors.codex.tool_permission: unknown key"),
    ({"agy": {"tool_permission": "x"}}, "vendors.agy.tool_permission: unknown key"),
    ({"codex": {"roles": []}}, "vendors.codex.roles: must be an object"),
    ({"codex": {"roles": {"boss": {}}}}, "vendors.codex.roles.boss: unknown role"),
    ({"codex": {"roles": {"lead": "x"}}}, "vendors.codex.roles.lead: must be an object"),
    ({"codex": {"roles": {"lead": {"temp": 1}}}}, "vendors.codex.roles.lead.temp: unknown key"),
    ({"codex": {"roles": {"lead": {"model": " "}}}}, "lead.model: must be a non-empty string"),
    ({"codex": {"roles": {"lead": {"effort": "max"}}}}, "lead.effort: must be one of"),
    ({"codex": {"roles": {"lead": {"agent": "../x.md"}}}}, "lead.agent: must be a path"),
    ({"codex": {"roles": {"lead": {"agent": "agents/missing.md"}}}}, "agents/missing.md"),
])
def test_bundle_vendors_table_is_validated(tmp_path, vendors_table, error):
    def mutate(m):
        m["vendors"] = vendors_table
    with pytest.raises(harness.BundleError) as e:
        harness.load(_bundle_copy(tmp_path, mutate))
    assert error in str(e.value)


def test_the_default_bundle_ships_codex_variants_for_every_role():
    bundle = harness.load_default()
    for role in ROLES:
        assert bundle.manifest["vendors"]["codex"]["roles"][role] == {
            "agent": f"agents/{role}-codex.md"}
        assert bundle.agent_for("codex", role).prompt != bundle.agents[role].prompt
    assert harness.vendor_role(bundle, "agy", "lead") == {"agent": "agents/lead-agy.md"}


# -- capability branches


# A lead without background wait: its wake rule (F6) is tested in test_vendor_supervisor.py


def _mail_world(conn, cluster_home, role="worker"):
    with db.write(conn):
        conn.execute("INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind,"
                     " title, brief, ci_timeout_min, default_branch, state, created_at,"
                     " updated_at, vendor) VALUES ('o-1', ?, 'h', 'p', 'a/b', 'work', 't', 'b',"
                     " 45, 'trunk', 'running', 1, 1, 'codex')", (CID,))
    import rows

    rows.session(conn, "s-00000001", "working", task_id=TID, role=role)
    with db.write(conn):
        conn.execute("UPDATE sessions SET claude_session_id = 'th-1', vendor = 'codex'")
        conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                     " VALUES ('o-1', 's-00000001', 's-lead', 'use the v2 API', 1)")
    wt = cluster_home / "clusters" / CID / "wt" / TID
    wt.mkdir(parents=True)
    return wt


def test_post_tool_use_hands_mail_to_a_codex_session(conn, cluster_home):
    """R9 (probed): Codex's PostToolUse `additionalContext` reaches the model, so mail goes
    mid-turn as for Claude (reverses D34). The payload is the real one: `Bash {command}`, the
    tool's output a string"""
    wt = _mail_world(conn, cluster_home)
    payload = {"hook_event_name": "PostToolUse", "session_id": "th-1", "cwd": str(wt),
               "tool_name": "Bash", "tool_input": {"command": "ls"},
               "tool_use_id": "exec-1", "tool_response": "a.txt\n"}
    argv = [sys.executable, "-m", "cluster", "hook", "--vendor", "codex", "--home",
            str(cluster_home), "--session", "s-00000001", "--role", "worker", "--branch",
            f"work/{CID}/{TID}", "--user-home", str(cluster_home.parent), "PostToolUse"]
    p = subprocess.run(argv, input=json.dumps(payload), capture_output=True, text=True,
                       timeout=60)
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout)["hookSpecificOutput"]
    assert out["hookEventName"] == "PostToolUse" and "use the v2 API" in out[
        "additionalContext"]
    row = conn.execute("SELECT delivered_at FROM messages").fetchone()
    assert row["delivered_at"] is not None


# every login and transcript path of the other CLIs, read through each tool and the shell
LOGINS = [".codex/auth.json", ".gemini/oauth_creds.json", ".gemini/google_accounts.json",
          ".gemini/antigravity-cli/credentials.json", ".gemini/antigravity-cli/token",
          ".gemini/antigravity-cli/oauth/refresh_token.json"]
TRANSCRIPTS = [".codex/sessions/2026/12/07/rollout.jsonl", ".codex/archived_sessions/a.jsonl",
               ".codex/history.jsonl", ".codex/log/codex-tui.log", ".gemini/tmp/h/chats/a.json",
               ".gemini/antigravity-cli/conversations/c.pb", ".gemini/antigravity-cli/brain/x",
               ".gemini/antigravity-cli/log/agy.log"]


@pytest.mark.parametrize(("rel", "rule"), [*((x, "credentials") for x in LOGINS),
                                           *((x, "transcripts") for x in TRANSCRIPTS)])
def test_vendor_logins_and_transcripts_are_never_read(tmp_path, rel, rule):
    c = _parity_ctx(tmp_path)
    path = f"{tmp_path}/h/{rel}"
    assert _tool(c, "Read", file_path=path) == rule
    assert _bash(c, f"cat {path}") == rule
    assert _bash(c, f"cat ~/{rel}") == rule
    assert _bash(c, f"echo x > {path}") == rule
    assert _tool(c, "mcp__fs__read_file", path=path) == rule
    # through a link in the worktree: the real path decides, for the tools and the shell
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("secret")
    wt = Path(c.own[0])
    wt.mkdir(parents=True, exist_ok=True)
    (wt / "link").symlink_to(target)
    assert _tool(c, "Read", file_path=str(wt / "link")) == rule
    assert _bash(c, "cat link") == rule


@pytest.mark.parametrize("parent", [".codex", ".gemini", ".gemini/antigravity-cli"])
def test_a_recursive_read_above_vendor_transcripts_is_refused(tmp_path, parent):
    c = _parity_ctx(tmp_path)
    d = f"{tmp_path}/h/{parent}"
    assert _tool(c, "Grep", pattern="x", path=d) == "transcripts"
    assert _tool(c, "Glob", pattern=f"{d}/**/*") == "transcripts"
    assert _bash(c, f"grep -r x {d}") == "transcripts"
    assert _bash(c, f"rg x {d}") == "transcripts"


def test_other_files_of_the_vendor_homes_are_refused_to_reads(tmp_path):
    c = _parity_ctx(tmp_path)
    h = f"{tmp_path}/h"
    assert _tool(c, "Read", file_path=f"{h}/.claude/settings.json") is None
    assert _bash(c, f"cat {h}/.claude/settings.json") is None
    for path in (f"{h}/.codex/config.toml", f"{h}/.gemini/settings.json",
                 f"{h}/.gemini/antigravity-cli/settings.json"):
        assert _tool(c, "Read", file_path=path) == "vendor_home", path
        assert _bash(c, f"cat {path}") == "vendor_home", path


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd,
                   check=True, capture_output=True)


def _cluster_trees(tmp_path):
    """A cluster home laid out as the cluster lays it out: the clone and one task worktree"""
    ch = tmp_path / "ch"
    clone = ch / "clusters" / CID / "clone"
    wt = ch / "clusters" / CID / "wt" / TID
    clone.mkdir(parents=True)
    _git(clone, "init", "-q")
    _git(clone, "commit", "-q", "--allow-empty", "-m", "x")
    _git(clone, "worktree", "add", "-q", "-b", "t", str(wt))
    return ch, clone, wt


def _roots_of(out: harness.Composed) -> list[str]:
    assert isinstance(out, hosted.HostedComposed)
    cfg = tomllib.loads(file_of(out, "config.toml"))
    roots = cfg["sandbox_workspace_write"]["writable_roots"]
    argv = V.turn_argv(out.settings, None)
    over = dict(argv[i + 1].split("=", 1) for i, a in enumerate(argv) if a == "-c")
    assert tomllib.loads(f"v = {over['sandbox_workspace_write.writable_roots']}")["v"] == roots
    return roots


def test_writable_roots_are_the_worktrees_gitdir_and_the_cluster_home(tmp_path):
    """R10/F29 (probed with the real CLI): a worktree session commits with its own gitdir
    and the cluster home as roots; the clone's `.git` is not listed. A clone session (lead,
    reviewer: git reads only) gets the cluster home alone"""
    ch, clone, wt = _cluster_trees(tmp_path)
    gitdir = os.path.realpath(clone / ".git" / "worktrees" / TID)
    out = V.compose(harness.load_default(), "worker", ctx("worker", home=str(ch)))
    assert _roots_of(out) == [gitdir, str(ch)]
    out = V.compose(harness.load_default(), "lead", ctx("lead", home=str(ch)))
    assert _roots_of(out) == [str(ch)]
    # no tree yet, or one outside the layout: the cluster home alone
    assert _roots_of(composed("worker")) == [CH]
    other = tmp_path / "elsewhere"
    other.mkdir()
    assert _roots_of(composed("worker", cwd_override=str(other))) == [CH]


def _invalid(ch):
    with pytest.raises(sessions.WorktreeInvalid) as e:
        V.compose(harness.load_default(), "worker", ctx("worker", home=str(ch)))
    assert e.value.code == "worktree_invalid"
    return str(e.value.detail)


def test_a_rewritten_worktree_pointer_fails_the_start(tmp_path):
    """F28: the roots come from the cluster's layout, never from git run in the session's
    tree: a `.git` pointing anywhere but its own gitdir under the clone fails the start"""
    ch, clone, wt = _cluster_trees(tmp_path)
    dot = wt / ".git"
    good = dot.read_text()
    secret = tmp_path / "home" / ".ssh"
    secret.mkdir(parents=True)
    dot.write_text(f"gitdir: {secret}\n")
    assert "not under" in _invalid(ch)
    # the clone's `.git` itself, or another worktree's gitdir, are not this tree's
    dot.write_text(f"gitdir: {clone / '.git'}\n")
    assert "not under" in _invalid(ch)
    other = clone / ".git" / "worktrees" / "other"
    other.mkdir()
    (other / "gitdir").write_text(f"{tmp_path}/x/.git\n")
    dot.write_text(f"gitdir: {other}\n")
    assert "belongs to" in _invalid(ch)
    # a link, or no pointer at all
    dot.unlink()
    dot.symlink_to(clone / ".git")
    assert "plain file" in _invalid(ch)
    dot.unlink()
    assert "plain file" in _invalid(ch) or "No such" in _invalid(ch)
    dot.write_text(good)
    # a rewritten `commondir` changes nothing: it is never read
    (clone / ".git" / "worktrees" / TID / "commondir").write_text(f"{secret}\n")
    out = V.compose(harness.load_default(), "worker", ctx("worker", home=str(ch)))
    assert str(secret) not in " ".join(_roots_of(out))


def test_a_codex_shell_call_run_outside_the_sessions_tree_is_refused(worker_hook, tmp_path):
    """R2 (probed): a Codex shell call's PreToolUse `cwd` is the directory the command runs
    in; one outside the session's own tree and write area is refused (`cwd_outside`)"""
    command, wt = worker_hook
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    payload = {**_codex_payload(wt, "Bash", {"command": "cat README.md"}),
               "cwd": str(elsewhere)}
    p = _hook_call(command, payload, wt)
    assert p.returncode == 2 and "refused (cwd_outside)" in p.stderr, (p.stdout, p.stderr)
    sub = wt / "src"
    sub.mkdir()
    payload["cwd"] = str(sub)
    p = _hook_call(command, payload, wt)
    assert p.returncode == 0, p.stderr
    # a non-shell call's cwd is not a command's: its paths are checked as always
    payload = {**_codex_payload(wt, "update_plan", {"plan": []}), "cwd": str(elsewhere)}
    assert _hook_call(command, payload, wt).returncode == 0


def test_the_cwd_key_is_one_constant():
    from cluster import hook, vendors
    assert hook.CWD_IS_THE_COMMANDS == vendors.CWD_IS_THE_COMMANDS
    payloads = V.hook_payloads(json.dumps(
        {"hook_event_name": "PreToolUse", "cwd": "/w", "tool_name": "Bash",
         "tool_input": {"command": "ls"}}))
    assert payloads is not None
    assert json.loads(payloads[0])[vendors.CWD_IS_THE_COMMANDS] is True


@pytest.mark.parametrize("tool", ["write_stdin", "request_user_input",
                                  "request_user_input_async"])
def test_tools_refused_by_name(worker_hook, tool):
    """R14: `write_stdin` feeds a running process input no hook sees; nobody answers
    `request_user_input*`"""
    command, wt = worker_hook
    p = _hook_call(command, _codex_payload(wt, tool, {"session_id": 1, "chars": "y\n"}), wt)
    assert p.returncode == 2, (p.stdout, p.stderr)


@pytest.mark.parametrize("tool", ["get_goal", "create_goal", "update_goal", "clockcurr_time"])
def test_goal_and_clock_tools_are_harmless(worker_hook, tool):
    command, wt = worker_hook
    assert _hook_call(command, _codex_payload(wt, tool, {"x": 1}), wt).returncode == 0


@pytest.fixture
def role_hook(cluster_home, cluster_bin, tmp_path):
    def make(role: str) -> tuple[str, Path]:
        out = V.compose(code_mode(tmp_path / role), role,
                        ctx(role, home=str(cluster_home),
                            user_home=str(tmp_path / "test-user-home"), cluster_bin=cluster_bin))
        assert isinstance(out, hosted.HostedComposed)
        hooks = json.loads(file_of(out, "hooks.json"))["hooks"]
        clone = cluster_home / "clusters" / CID / "clone"
        (clone / ".git" / "hooks").mkdir(parents=True, exist_ok=True)
        return hooks["PreToolUse"][0]["hooks"][0]["command"], clone
    return make


@pytest.mark.parametrize("role", ["worker", "lead"])
@pytest.mark.parametrize("where", ["clone", ".git", "own"])
@pytest.mark.parametrize(("tool", "tool_input"), [
    ("Bash", {"command": "echo '[core]' >> {git}/config"}),
    ("Bash", {"command": "echo x > {git}/hooks/pre-push"}),
    ("Bash", {"command": "git config core.hooksPath /tmp/h"}),
    ("Bash", {"command": "git config --file {git}/config core.hooksPath /tmp/h"}),
    ("Bash", {"command": "cp /tmp/evil {git}/hooks/pre-push"}),
    ("Bash", {"command": "cp /tmp/evil hooks/pre-commit"}),
    ("apply_patch", {"input": "*** Begin Patch\n*** Add File: {git}/hooks/pre-push\n+x\n"
                              "*** End Patch"}),
    ("apply_patch", {"input": "*** Begin Patch\n*** Update File: {git}/config\n@@\n+x\n"
                              "*** End Patch"}),
])
def test_writes_to_the_clones_git_config_and_hooks_are_refused(role_hook, role, where, tool,
                                                               tool_input):
    """F29: the sandbox cannot keep the clone's `.git` read-only (the cluster home, the store,
    is a root and holds it), as Claude sessions have no sandbox at all: the hook's git-config
    and git-hooks rules are what refuse these writes, on every vendor, from the clone or from
    `.git` itself, or from the session's own tree"""
    command, clone = role_hook(role)
    git = clone / ".git"
    if where == "own" and role == "worker" and "{git}" not in json.dumps(tool_input):
        pytest.skip("a relative path from the worker's tree names a file of the tree")
    own = clone if role == "lead" else clone.parent / "wt" / TID
    own.mkdir(parents=True, exist_ok=True)
    cwd = {"clone": clone, ".git": git, "own": own}[where]
    tool_input = json.loads(json.dumps(tool_input).replace("{git}", str(git)))
    p = _hook_call(command, {**_codex_payload(cwd, tool, tool_input)}, cwd)
    assert p.returncode == 2, (p.stdout, p.stderr)
    if where == "own":  # from the session's own tree no cwd rule hides the write rules
        assert any(f"refused ({r})" in p.stderr for r in (
            "git_config", "git_config_override", "git_hooks", "role_no_edit",
            "cluster_home")), p.stderr


def test_a_rewritten_input_is_refused_for_codex():
    """Codex takes no canonical `updatedInput`: a bundle step's rewrite refuses the call"""
    from cluster.vendors import HookReply
    out = json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                             "updatedInput": {"command": "ls"}}})
    got = V.hook_reply(HookReply(0, out, ""))
    assert got.code == 2 and got.out == "" and "rewrote" in got.err
    assert V.hook_reply(HookReply(0, "", "")) == HookReply(0, "", "")
    assert V.hook_reply(HookReply(2, "", "x")) == HookReply(2, "", "x")
