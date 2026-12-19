"""A graceful stop, and a killed child that is never a verdict.

A `systemctl stop` under the default `KillMode=control-group` sent SIGTERM to every `git` and
`gh` child of the supervisor at once: each stop left `queue_error` events behind, and once the
push guard's `git config --local` died (exit -15), was read as `guard_unsafe`, and held an
order at `ready_for_main` until a client `resume`. Here: the units signal the main process
only; a stop finishes the step in flight and starts nothing new; a git killed by a signal is
"unknown, retry", never `guard_unsafe` and never a hold; a real finding still holds; and a
`resume` re-runs the guard and records a final PR merged while the order was held."""

import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from supfix import ORDER, REPO, make

from cluster import CONTRACT, gitcmd, interrupt, layout, prepush, procs, units
from cluster import commands_apply as ca
from cluster import queuestate as qs
from cluster import supervisor as sv
from cluster.cli import main


@pytest.fixture(autouse=True)
def no_stop_left_behind():
    interrupt.reset()
    yield
    interrupt.reset()


@pytest.fixture
def w(conn, cli, fake_claude, fake_gh, tmp_path):
    return make(conn, cli, fake_claude, fake_gh, tmp_path)


@pytest.fixture
def killer(tmp_path, monkeypatch):
    """A `git` on PATH that kills itself with SIGTERM, once per `arm(text)`, when its
    arguments contain `text`; every other call runs the real git"""
    real = shutil.which("git")
    assert real
    bin_dir = tmp_path / "killer-bin"
    bin_dir.mkdir()
    marker = tmp_path / "kill-next"
    script = bin_dir / "git"
    script.write_text(f"""#!/bin/sh
if [ -f '{marker}' ]; then
  want=$(cat '{marker}')
  case " $* " in
    *"$want"*) rm -f '{marker}'; kill -TERM $$; sleep 5; exit 99 ;;
  esac
fi
exec '{real}' "$@"
""")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    def arm(text: str) -> None:
        marker.write_text(text)

    arm.armed = lambda: marker.exists()  # type: ignore[attr-defined]
    return arm


def _running(w):
    w.push(ORDER)
    w.tick()
    assert w.order()["state"] == "running"
    return w.lead()["session_id"]


def _to_ready_for_main(w):
    lead = _running(w)
    code, t = w.as_(lead, "task", "new", "--title", "First", "--brief", "Write a.txt")
    assert code == 0, t
    w.end_turn(lead)
    w.tick()
    tid = t["task_id"]
    w.work(tid, {"a.txt": "a\n"})
    w.until(lambda: w.review_pending() != [] or w.task(tid)["state"] == "integrated")
    w.until(lambda: w.task(tid)["state"] == "integrated")
    code, out = w.as_(lead, "complete", "--summary", "done")
    assert code == 0, out
    w.end_turn(lead)
    w.until(lambda: w.order()["state"] == "ready_for_main")


def _clone(w) -> Path:
    return layout.clone_dir(w.order()["cluster_id"])


# -- exit codes that are not answers


@pytest.mark.parametrize(("code", "signalled", "unknown"), [
    (0, False, False), (1, False, False), (128, False, False), (129, False, False),
    (141, False, False), (-15, True, True), (-9, True, True), (143, True, True),
    (137, True, True), (130, True, True), (124, False, True)])
def test_which_exit_codes_say_nothing(code, signalled, unknown):
    assert interrupt.signalled(code) is signalled
    assert interrupt.unknown(code) is unknown


def test_a_git_killed_by_a_signal_raises_even_unchecked(killer, tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path / "r")], check=True)
    killer("config --local")
    with pytest.raises(gitcmd.GitError) as e:
        gitcmd.run("config", "--local", "--get", "x.y", cwd=tmp_path / "r", check=False)
    assert e.value.code == -15 and e.value.interrupted
    # an ordinary non-zero exit is still the caller's to read
    p = gitcmd.run("config", "--local", "--get", "x.y", cwd=tmp_path / "r", check=False)
    assert p.returncode == 1
    killer("rev-parse")
    with pytest.raises(gitcmd.GitError) as e:
        qs.git("rev-parse", "HEAD", cwd=tmp_path / "r", check=False)
    assert e.value.interrupted


# -- the guard


def test_a_killed_git_in_the_guard_is_unknown_not_unsafe(w, killer):
    _running(w)
    killer("config --local --get-regexp")
    with pytest.raises(prepush.GuardUnknown) as e:
        prepush.ensure_guard(_clone(w))
    assert not isinstance(e.value, prepush.GuardError)
    assert e.value.interrupted
    assert prepush.ensure_guard(_clone(w)) == prepush.Guard([])  # the retry passes


def test_a_killed_guard_git_holds_nothing_and_the_next_tick_passes(w, killer):
    _to_ready_for_main(w)
    killer("config --local --get-regexp")
    r = w.tick()
    assert not killer.armed()  # the guard's git was killed in that tick
    assert r.stages["guards"][ORDER]["guard"] == "unknown"
    o = w.order()
    assert o["state"] == "ready_for_main" and ca.hold(w.conn, ORDER) is None
    assert not [e for e in w.events("cluster_state") if e.get("reason") == "guard_unsafe"]
    r = w.tick()
    assert ORDER not in (r.stages["guards"] or {})  # passed: nothing to say
    assert ca.hold(w.conn, ORDER) is None and w.order()["state"] == "ready_for_main"


def test_a_real_unsafe_config_still_holds_the_order(w):
    _to_ready_for_main(w)
    gitcmd.run("config", "--local", "include.path", "/elsewhere", cwd=_clone(w))
    r = w.tick()
    assert r.stages["guards"][ORDER]["paused"] == "guard_unsafe"
    assert (ca.hold(w.conn, ORDER) or {}).get("reason") == "guard_unsafe"
    assert w.order()["state"] == "ready_for_main"


def test_resume_reruns_the_guard_and_records_a_merge_made_while_held(w, monkeypatch):
    """Item 3: held by `guard_unsafe` at `ready_for_main`, the user merges the final PR; a
    `resume` re-runs the guard (the guards stage, then the queue's own) and the merge is
    recorded in that same tick, with no `feedback merged` from the client"""
    _to_ready_for_main(w)
    clone = _clone(w)
    gitcmd.run("config", "--local", "include.path", "/elsewhere", cwd=clone)
    w.tick()
    assert (ca.hold(w.conn, ORDER) or {}).get("reason") == "guard_unsafe"
    main_pr = w.order()["main_pr"]
    p = subprocess.run(["gh", "pr", "merge", str(main_pr), "--repo", REPO, "--merge"],
                       capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    for _ in range(3):  # held: the queue waits, the merge is not seen
        w.tick()
    assert w.order()["state"] == "ready_for_main"
    # resumed while the config is still unsafe: the guard runs again and holds it again
    w.client("resume", ORDER)
    w.tick()
    assert (ca.hold(w.conn, ORDER) or {}).get("reason") == "guard_unsafe"
    assert w.order()["state"] == "ready_for_main"
    # fixed, then resumed: the guard runs, passes, and the merge lands in the same tick
    gitcmd.run("config", "--local", "--unset", "include.path", cwd=clone)
    seen = []
    real = prepush.ensure_guard
    monkeypatch.setattr(prepush, "ensure_guard",
                        lambda c, h=None: (seen.append(c), real(c, h))[1])
    w.client("resume", ORDER)
    w.tick()
    assert len(seen) >= 1
    assert ca.hold(w.conn, ORDER) is None
    assert w.order()["state"] == "merged" and w.order()["reason"] == "user_merged"
    assert [e["pr"] for e in w.events("merged")] == [main_pr]


# -- a stop in the middle of a tick


def test_a_stop_mid_tick_finishes_the_step_and_starts_nothing_new(w, monkeypatch):
    _running(w)
    real = sv._checkpoint

    def stop_at(name):
        if name == "reconcile":
            interrupt.request_stop()
        real(name)

    monkeypatch.setattr(sv, "_checkpoint", stop_at)
    r = w.tick()
    assert "reconcile" in r.stages  # the stage in flight finished
    after = list(sv.STAGES[sv.STAGES.index("reconcile") + 1:])
    assert r.skipped == after and not set(after) & set(r.stages)
    assert r.as_dict()["skipped"] == after
    interrupt.reset()
    monkeypatch.setattr(sv, "_checkpoint", real)
    r = w.tick()
    assert not r.skipped and "skipped" not in r.as_dict()


def test_a_git_killed_while_stopping_is_no_queue_error_and_the_restart_is_clean(
        w, killer, monkeypatch):
    """The queue's fetch dies by SIGTERM while the supervisor stops (the old KillMode): no
    `queue_error`, no message to the lead; after the restart the order carries on"""
    _running(w)
    real_fetch = qs.fetch

    def fetch(ctx):
        interrupt.request_stop()
        killer("fetch -q --prune origin")
        real_fetch(ctx)

    monkeypatch.setattr(qs, "fetch", fetch)
    r = w.tick()
    assert not killer.armed()
    assert r.stages["queue"][ORDER]["state"] == "running"
    assert "cleanup" in r.skipped
    assert w.events("queue_error") == []
    assert not w.conn.execute("SELECT 1 FROM messages WHERE body LIKE 'merge queue%'"
                              ).fetchone()
    monkeypatch.setattr(qs, "fetch", real_fetch)
    interrupt.reset()
    for _ in range(3):
        w.tick()
    assert w.events("queue_error") == []
    o = w.order()
    assert o["state"] == "running" and ca.hold(w.conn, ORDER) is None
    assert w.lead()["session_id"]


def test_the_same_killed_git_without_a_stop_is_an_ordinary_retried_error(
        w, killer, monkeypatch):
    _running(w)
    killer("fetch -q --prune origin")
    w.tick()
    assert not killer.armed()
    errors = w.events("queue_error")
    assert len(errors) == 1 and errors[0]["stage"] == "git"
    w.tick()
    assert len(w.events("queue_error")) == 1 and w.order()["state"] == "running"


def test_the_loop_records_itself_and_stops_after_the_stage_in_flight(conn, monkeypatch,
                                                                     fake_claude):
    seen: list[list[dict]] = []
    monkeypatch.setattr(procs, "alive", lambda pid, _started=None: True)
    loop = sv.Loop(sv.Config(threaded_queue=False, interval=0.01))
    real = sv._checkpoint

    def stop_at(name):
        if name == "guards":
            seen.append(procs.listed())
            loop.request_stop()
        real(name)

    monkeypatch.setattr(sv, "_checkpoint", stop_at)
    last = loop.run(max_ticks=50)
    assert loop.ticks == 1 and last is not None and "fuse" in last.stages
    assert last.skipped[0] == sv.STAGES[sv.STAGES.index("guards") + 1]
    [[rec]] = seen
    assert rec["kind"] == "supervisor"
    assert procs.listed(live_only=False) == []  # removed on exit


# -- the units


@pytest.mark.parametrize(("name", "command", "timeout"), [
    (units.SUPERVISOR, "supervisor run", 180), (units.CLIENT, "client run", 90),
    (units.UI, "ui", 15)])
def test_each_unit_signals_the_main_process_only(cluster_home, name, command, timeout):
    text = units.unit_text(name, exe="/opt/x/bin/cluster", path="/opt/x/bin:/usr/bin", env={})
    lines = text.splitlines()
    assert "KillMode=mixed" in lines and "KillSignal=SIGTERM" in lines
    assert f"TimeoutStopSec={timeout}" in lines and "Restart=on-failure" in lines
    assert f"ExecStart=/opt/x/bin/cluster {command}" in lines
    assert [line for line in lines if line.startswith("Environment=")] == [
        f'Environment="CLUSTER_HOME={cluster_home}"', 'Environment="PATH=/opt/x/bin:/usr/bin"']
    assert "WantedBy=default.target" in lines


def test_unit_text_unchanged_without_identity_env_and_empty_values_ignored(cluster_home):
    expected = (
        f"[Unit]\nDescription=cluster supervisor ({cluster_home})\n"
        "After=network-online.target\n\n"
        "[Service]\nType=simple\n"
        f'Environment="CLUSTER_HOME={cluster_home}"\n'
        'Environment="PATH=/opt/x/bin:/usr/bin"\n'
        "ExecStart=/opt/x/bin/cluster supervisor run\n"
        "Restart=on-failure\nRestartSec=5\nKillMode=mixed\nKillSignal=SIGTERM\n"
        "TimeoutStopSec=180\n\n[Install]\nWantedBy=default.target\n"
    )
    assert units.unit_text(units.SUPERVISOR, exe="/opt/x/bin/cluster",
                           path="/opt/x/bin:/usr/bin", env={}) == expected
    assert units.unit_text(
        units.SUPERVISOR, exe="/opt/x/bin/cluster", path="/opt/x/bin:/usr/bin",
        env={"GH_CONFIG_DIR": "", "CLAUDE_CONFIG_DIR": "", "GH_HOST": ""},
    ) == expected


@pytest.mark.parametrize(("var", "value"), [
    ("GH_CONFIG_DIR", "/home/u/.config/gh-work"),
    ("CLAUDE_CONFIG_DIR", "/home/u/.claude-work"),
    ("GH_HOST", "github.corp.example"),
])
def test_unit_text_carries_each_allowlisted_identity_var(cluster_home, var, value):
    text = units.unit_text(units.SUPERVISOR, exe="/opt/x/bin/cluster",
                           path="/opt/x/bin:/usr/bin", env={var: value})
    env_lines = [line for line in text.splitlines() if line.startswith("Environment=")]
    assert env_lines == [
        f'Environment="CLUSTER_HOME={cluster_home}"',
        'Environment="PATH=/opt/x/bin:/usr/bin"',
        f'Environment="{var}={value}"',
    ]


def test_unit_text_carries_all_identity_vars_and_never_writes_secrets(cluster_home, monkeypatch):
    env = {
        "PATH": "/opt/x/bin:/usr/bin",
        "GH_CONFIG_DIR": "/home/u/.config/gh-work",
        "CLAUDE_CONFIG_DIR": "/home/u/.claude-work",
        "GH_HOST": "github.corp.example",
        "GH_TOKEN": "ghp_super_secret_token",
        "GITHUB_TOKEN": "github_pat_super_secret",
        "ANTHROPIC_API_KEY": "sk-ant-super-secret",
        "UNLISTED_VAR": "should_not_appear",
    }
    for name in (units.SUPERVISOR, units.CLIENT, units.UI):
        text = units.unit_text(name, exe="/opt/x/bin/cluster", env=env)
        env_lines = [line for line in text.splitlines() if line.startswith("Environment=")]
        assert env_lines == [
            f'Environment="CLUSTER_HOME={cluster_home}"',
            'Environment="PATH=/opt/x/bin:/usr/bin"',
            'Environment="GH_CONFIG_DIR=/home/u/.config/gh-work"',
            'Environment="CLAUDE_CONFIG_DIR=/home/u/.claude-work"',
            'Environment="GH_HOST=github.corp.example"',
        ]
        for secret in ("GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY", "UNLISTED_VAR",
                       "ghp_super_secret_token", "github_pat_super_secret",
                       "sk-ant-super-secret", "should_not_appear"):
            assert secret not in text

    # default reads os.environ when env is omitted
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    default_text = units.unit_text(units.SUPERVISOR, exe="/opt/x/bin/cluster")
    assert 'Environment="GH_CONFIG_DIR=/home/u/.config/gh-work"' in default_text
    assert 'Environment="CLAUDE_CONFIG_DIR=/home/u/.claude-work"' in default_text
    assert 'Environment="GH_HOST=github.corp.example"' in default_text
    assert "GH_TOKEN" not in default_text
    assert "GITHUB_TOKEN" not in default_text
    assert "ANTHROPIC_API_KEY" not in default_text

    # launchd plists carry the same identity allowlist and never write secrets
    for name in (units.SUPERVISOR, units.CLIENT, units.UI):
        raw_plist = units.launchd_plist(name, exe="/opt/x/bin/cluster", env=env)
        plist_env = plistlib.loads(raw_plist.encode("utf-8"))["EnvironmentVariables"]
        assert plist_env == {
            "CLUSTER_HOME": str(cluster_home),
            "PATH": "/opt/x/bin:/usr/bin",
            "GH_CONFIG_DIR": "/home/u/.config/gh-work",
            "CLAUDE_CONFIG_DIR": "/home/u/.claude-work",
            "GH_HOST": "github.corp.example",
        }
        for secret in ("GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY", "UNLISTED_VAR",
                       "ghp_super_secret_token", "github_pat_super_secret",
                       "sk-ant-super-secret", "should_not_appear"):
            assert secret not in raw_plist
    default_plist = plistlib.loads(
        sv.unit_text(exe="/opt/x/bin/cluster", launchd=True).encode("utf-8"))
    assert default_plist["EnvironmentVariables"] == {
        "CLUSTER_HOME": str(cluster_home),
        "PATH": "/opt/x/bin:/usr/bin",
        "GH_CONFIG_DIR": "/home/u/.config/gh-work",
        "CLAUDE_CONFIG_DIR": "/home/u/.claude-work",
        "GH_HOST": "github.corp.example",
    }


def test_the_verbs_print_the_units(capsys, cluster_home, monkeypatch):
    # Linux default: systemd user units
    monkeypatch.setattr(sys, "platform", "linux")
    for argv, command in ((["supervisor", "unit"], "supervisor run"),
                          (["client", "unit"], "client run"), (["ui", "unit"], " ui")):
        assert main(argv) == 0
        text = capsys.readouterr().out
        assert "KillMode=mixed" in text and f'CLUSTER_HOME={cluster_home}"' in text
        exec_line = next(x for x in text.splitlines() if x.startswith("ExecStart="))
        assert exec_line.endswith(command) and exec_line.split("=", 1)[1].startswith("/")
    assert main(["client", "unit", "--json"]) == 0
    assert "client run" in capsys.readouterr().out

    # macOS default: LaunchAgent plists
    monkeypatch.setattr(sys, "platform", "darwin")
    for argv, tail in ((["supervisor", "unit"], ["supervisor", "run"]),
                       (["client", "unit"], ["client", "run"]),
                       (["ui", "unit"], ["ui"])):
        assert main(argv) == 0
        plist = plistlib.loads(capsys.readouterr().out.encode("utf-8"))
        assert plist["ProgramArguments"][0].startswith("/")
        assert plist["ProgramArguments"][1:] == tail
        assert plist["EnvironmentVariables"]["CLUSTER_HOME"] == str(layout.home_dir(cluster_home))
        assert plist["ProcessType"] == "Interactive"
        assert plist["AbandonProcessGroup"] is True


def test_the_client_unit_starts_after_the_supervisor(cluster_home):
    text = units.unit_text(units.CLIENT, exe="/x/cluster", path="/x")
    assert f"After={units.SUPERVISOR}.service" in text.splitlines()


def test_ui_unit_port_flag_systemd_and_launchd(capsys, cluster_home):
    # Without --port: unchanged systemd output, no --port flag emitted
    default_systemd = units.unit_text(units.UI, exe="/opt/x/bin/cluster", path="/opt/x/bin")
    assert "ExecStart=/opt/x/bin/cluster ui" in default_systemd.splitlines()
    assert "--port" not in default_systemd

    # With --port N (including 0): ExecStart and ProgramArguments carry --port N
    for port in (0, 8791):
        systemd = units.unit_text(units.UI, exe="/opt/x/bin/cluster", path="/opt/x/bin", port=port)
        assert f"ExecStart=/opt/x/bin/cluster ui --port {port}" in systemd.splitlines()
        plist = plistlib.loads(
            units.launchd_plist(units.UI, exe="/opt/x/bin/cluster", path="/opt/x/bin",
                                port=port).encode("utf-8"))
        assert plist["ProgramArguments"] == ["/opt/x/bin/cluster", "ui", "--port", str(port)]

    # CLI invalid --port returns exit code 2 with bad_args JSON
    for bad in ("70000", "-1", "notanint"):
        assert main(["ui", "unit", "--port", bad]) == 2
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is False and out["error"] == "bad_args" and out["contract"] == CONTRACT


@pytest.mark.parametrize(("name", "short", "cmd_args", "keep_alive"), [
    (units.SUPERVISOR, "supervisor", ["supervisor", "run"], True),
    (units.CLIENT, "client", ["client", "run"], True),
    (units.UI, "ui", ["ui"], {"SuccessfulExit": False}),
])
def test_launchd_plist_rendering(cluster_home, name, short, cmd_args, keep_alive):
    raw = units.launchd_plist(name, exe="/opt/x/bin/cluster", path="/opt/x/bin:/usr/bin", env={})
    assert raw.endswith("\n") and not raw.endswith("\n\n")
    plist = plistlib.loads(raw.encode("utf-8"))
    resolved = layout.home_dir(cluster_home)
    expected_hash = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:8]
    assert plist["Label"] == f"com.cluster.{expected_hash}.{short}"
    assert plist["ProgramArguments"] == ["/opt/x/bin/cluster", *cmd_args]
    assert plist["EnvironmentVariables"] == {
        "CLUSTER_HOME": str(resolved),
        "PATH": "/opt/x/bin:/usr/bin",
    }
    assert plist["ProcessType"] == "Interactive"
    assert plist["AbandonProcessGroup"] is True
    assert plist["RunAtLoad"] is True
    assert plist["KeepAlive"] == keep_alive and type(plist["KeepAlive"]) is type(keep_alive)
    assert plist["ThrottleInterval"] == 5
    assert plist["ExitTimeOut"] == units.TIMEOUT_STOP_S[name]
    assert plist["StandardOutPath"] == str(resolved / "logs" / f"{short}.out.log")
    assert plist["StandardErrorPath"] == str(resolved / "logs" / f"{short}.err.log")


def test_launchd_labels_are_deterministic_and_distinct_per_home(tmp_path):
    home_a = tmp_path / "home-a"
    home_b = tmp_path / "home-b"
    for name in (units.SUPERVISOR, units.CLIENT, units.UI):
        a1 = plistlib.loads(units.launchd_plist(name, home=home_a, exe="/x/c", path="/x").encode())
        a2 = plistlib.loads(units.launchd_plist(name, home=home_a, exe="/x/c", path="/x").encode())
        b1 = plistlib.loads(units.launchd_plist(name, home=home_b, exe="/x/c", path="/x").encode())
        assert a1["Label"] == a2["Label"]
        assert a1["Label"] != b1["Label"]


@pytest.mark.parametrize("name", [units.SUPERVISOR, units.CLIENT])
def test_non_ui_units_reject_port(cluster_home, name):
    for port in (0, 8791):
        with pytest.raises(ValueError):
            units.unit_text(name, exe="/x/c", path="/x", port=port)
        with pytest.raises(ValueError):
            units.launchd_plist(name, exe="/x/c", path="/x", port=port)


def test_unit_cli_verbs_launchd_port_and_json(capsys, cluster_home, monkeypatch):
    def check(argv: list[str], is_launchd: bool, tail: list[str]) -> None:
        assert main(argv) == 0
        raw = capsys.readouterr().out
        assert raw.endswith("\n") and not raw.endswith("\n\n")
        if is_launchd:
            plist = plistlib.loads(raw.encode("utf-8"))
            assert plist["ProgramArguments"][0].startswith("/")
            assert plist["ProgramArguments"][1:] == tail
            env_home = plist["EnvironmentVariables"]["CLUSTER_HOME"]
            assert env_home == str(layout.home_dir(cluster_home))
            assert plist["ProcessType"] == "Interactive"
            assert plist["AbandonProcessGroup"] is True
        else:
            exec_line = next(x for x in raw.splitlines() if x.startswith("ExecStart="))
            assert exec_line.endswith(" " + " ".join(tail))

        assert main([*argv, "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload == {"ok": True, "contract": CONTRACT, "unit": raw}

    # Linux platform defaults to systemd; --format and --launchd override cleanly
    monkeypatch.setattr(sys, "platform", "linux")
    assert units.default_unit_format() == "systemd"
    for argv, is_launchd, tail in [
        (["supervisor", "unit"], False, ["supervisor", "run"]),
        (["supervisor", "unit", "--format", "systemd"], False, ["supervisor", "run"]),
        (["supervisor", "unit", "--format", "launchd"], True, ["supervisor", "run"]),
        (["supervisor", "unit", "--launchd"], True, ["supervisor", "run"]),
        (["supervisor", "unit", "--launchd", "--format", "launchd"], True, ["supervisor", "run"]),
        (["client", "unit"], False, ["client", "run"]),
        (["client", "unit", "--format", "systemd"], False, ["client", "run"]),
        (["client", "unit", "--format", "launchd"], True, ["client", "run"]),
        (["client", "unit", "--launchd"], True, ["client", "run"]),
        (["ui", "unit"], False, ["ui"]),
        (["ui", "unit", "--port", "8791"], False, ["ui", "--port", "8791"]),
        (["ui", "unit", "--format", "systemd", "--port", "8791"], False, ["ui", "--port", "8791"]),
        (["ui", "unit", "--format", "launchd"], True, ["ui"]),
        (["ui", "unit", "--launchd"], True, ["ui"]),
        (["ui", "unit", "--launchd", "--port", "8791"], True, ["ui", "--port", "8791"]),
        (["ui", "unit", "--format", "launchd", "--port", "8791"], True, ["ui", "--port", "8791"]),
    ]:
        check(argv, is_launchd, tail)

    # macOS platform defaults to launchd; --format systemd overrides cleanly
    monkeypatch.setattr(sys, "platform", "darwin")
    assert units.default_unit_format() == "launchd"
    for argv, is_launchd, tail in [
        (["supervisor", "unit"], True, ["supervisor", "run"]),
        (["supervisor", "unit", "--format", "systemd"], False, ["supervisor", "run"]),
        (["supervisor", "unit", "--format", "launchd"], True, ["supervisor", "run"]),
        (["supervisor", "unit", "--launchd"], True, ["supervisor", "run"]),
        (["client", "unit"], True, ["client", "run"]),
        (["client", "unit", "--format", "systemd"], False, ["client", "run"]),
        (["ui", "unit"], True, ["ui"]),
        (["ui", "unit", "--port", "8791"], True, ["ui", "--port", "8791"]),
        (["ui", "unit", "--format", "systemd", "--port", "8791"], False, ["ui", "--port", "8791"]),
    ]:
        check(argv, is_launchd, tail)

    # Conflicting --launchd --format systemd and unknown --format return bad_args (exit 2)
    for verb in ("supervisor", "client", "ui"):
        for extra in (
            ["--launchd", "--format", "systemd"],
            ["--launchd", "--format", "systemd", "--json"],
            ["--format", "invalid"],
            ["--format", "invalid", "--json"],
        ):
            assert main([verb, "unit", *extra]) == 2
            out = json.loads(capsys.readouterr().out)
            assert out["ok"] is False and out["error"] == "bad_args"
            assert out["contract"] == CONTRACT

    # supervisor.unit_text remains backwards-compatible regardless of platform
    compat = sv.unit_text(cluster_home, "/opt/x/cluster", "/opt/x")
    assert "ExecStart=/opt/x/cluster supervisor run" in compat.splitlines()
    compat_plist = plistlib.loads(
        sv.unit_text(cluster_home, "/opt/x/cluster", "/opt/x", launchd=True).encode("utf-8"))
    assert compat_plist["ProgramArguments"] == ["/opt/x/cluster", "supervisor", "run"]
    assert compat_plist["ProcessType"] == "Interactive"
    assert compat_plist["AbandonProcessGroup"] is True


def test_launchd_rendering_creates_no_dirs_and_never_calls_launchctl(tmp_path, monkeypatch):
    home = tmp_path / "fresh-home"
    home.mkdir()
    assert not (home / "logs").exists()

    def forbid(*_args, **_kwargs):
        raise AssertionError("unit rendering must not spawn subprocesses")

    monkeypatch.setattr(subprocess, "run", forbid)
    monkeypatch.setattr(subprocess, "Popen", forbid)
    monkeypatch.setattr(subprocess, "check_output", forbid)
    monkeypatch.setattr(subprocess, "check_call", forbid)

    for name in (units.SUPERVISOR, units.CLIENT, units.UI):
        raw = units.launchd_plist(name, home=home, exe="/opt/x/cluster", path="/opt/x",
                                  port=8791 if name == units.UI else None)
        assert plistlib.loads(raw.encode("utf-8"))["RunAtLoad"] is True

    assert not (home / "logs").exists()
    assert list(home.iterdir()) == []


# -- a tick begun after the stop request


def test_a_tick_begun_while_stopping_runs_nothing(w):
    _running(w)
    interrupt.request_stop()
    r = w.tick()
    # nothing was started, nothing errored
    assert r.skipped == list(sv.STAGES) and r.stages == {} and not r.errors
    interrupt.reset()
    w.tick()
    assert w.order()["state"] == "running" and w.events("queue_error") == []


# -- a guard that keeps not looking is reported, still never a verdict


def test_a_guard_that_cannot_look_n_ticks_in_a_row_is_reported_once(conn, cli, fake_claude,
                                                                    fake_gh, tmp_path,
                                                                    monkeypatch):
    from cluster import doctor

    w = make(conn, cli, fake_claude, fake_gh, tmp_path, guard_unknown_after=3)
    _to_ready_for_main(w)
    real = prepush.ensure_guard

    def unknown(*_a, **_k):
        raise prepush.GuardUnknown(["config", "--local", "--get-regexp"], -15, "killed")

    monkeypatch.setattr(prepush, "ensure_guard", unknown)
    for n in range(1, 6):
        r = w.tick(errors_ok=True)
        assert r.stages["guards"][ORDER] == {"guard": "unknown", "count": n,
                                             "detail": r.stages["guards"][ORDER]["detail"]}
        assert ca.hold(w.conn, ORDER) is None and w.order()["state"] == "ready_for_main"
        assert len(w.events("guard_unknown")) == (1 if n >= 3 else 0)
    ev = w.events("guard_unknown")[0]
    assert ev["count"] == 3
    found = doctor.doctor()
    assert [g["order_id"] for g in found["guard_unknown"]] == [ORDER]
    assert any(ORDER in p and "push guard" in p for p in found["problems"])
    monkeypatch.setattr(prepush, "ensure_guard", real)
    w.tick()  # it looks again: the streak is over
    assert qs.get(w.conn, f"supervisor/{ORDER}/guard_unknown") is None
    assert doctor.doctor()["guard_unknown"] == []
    assert not [e for e in w.events("cluster_state") if e.get("reason") == "guard_unsafe"]
