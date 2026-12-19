"""agy sessions on `agy acp` (docs/vendors.md 4): the translation of agy's tools, the two
gates, and the holder black-box on the fake ACP `agy` (start, turns, a message mid-turn, stop
mid tool call, a killed holder, a crashing hook, a tool that ran unasked, an unknown tool, calls
that end after the turn, an agy that ignores a deny or a rejection)"""

import contextlib
import json
import os
import queue
import shlex
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from cluster import guards, home
from cluster.vendors import agy

CID, TASK, SID = "k-0123abcd", "t-1", "s-0000aaaa"
#: Every test here ends within this, or fails by name (a hang is never a cancelled CI job)
TEST_DEADLINE_S = 150.0


@pytest.fixture(autouse=True)
def _deadline():
    """A test past `TEST_DEADLINE_S` fails with a `TimeoutError` where it waits (the fake's
    fixture then ends every fake agy and holder it left)"""
    def over(*_: object) -> None:
        raise TimeoutError(f"the test ran over {TEST_DEADLINE_S:.0f}s")

    old = signal.signal(signal.SIGALRM, over)
    signal.setitimer(signal.ITIMER_REAL, TEST_DEADLINE_S)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def spec(cluster_home: Path, role: str = "worker") -> dict:
    home = os.environ["HOME"]
    branch = f"work/{CID}/{TASK}" if role == "worker" else f"cluster/{CID}"
    ctx = guards.context(agy.identity_env(str(cluster_home), SID, role, branch, home))
    return {"vendor": "agy", "role": role, "session_id": SID, "cluster_id": CID,
            "cluster_home": str(cluster_home), "user_home": home, "branch": branch,
            "cwd": ctx.own[0], "cluster_bin": "cluster", "model": "gemini-3.8-flash",
            "effort": "low", "system_prompt": "ROLE-PROMPT-MARK",
            "dir": str(agy.session_dir(cluster_home, CID, SID)),
            "transcript": str(agy.transcript_path(cluster_home, CID, SID))}


# -- translation and gate 2


@pytest.mark.parametrize("tool,args,want", [
    ("run_command", {"CommandLine": "ls", "toolSummary": "x", "WaitMsBeforeAsync": 0},
     ("Bash", {"command": "ls"})),
    ("read_file", {"Path": "/a"}, ("Read", {"file_path": "/a"})),
    ("write_file", {"Path": "/a", "Content": "c", "Overwrite": True},
     ("Write", {"file_path": "/a", "content": "c"})),
    ("edit_file", {"Path": "/a", "Target": "x", "Replacement": "y"},
     ("Edit", {"file_path": "/a"})),
    ("manage_task", {"Action": "kill", "TaskId": "conv-1/task-1"}, ("manage_task", {})),
    ("manage_task", {"Action": "list", "toolSummary": "x"}, ("manage_task", {})),
])
def test_translate_known_tools(tool, args, want):
    assert agy.translate(tool, args) == want


@pytest.mark.parametrize("tool,args", [
    ("search_web", {"query": "x"}), ("read_url_content", {"Url": "x"}), ("browser", {}),
    ("run_command", {"CommandLine": "ls", "BypassSandbox": True}),
    ("run_command", {"CommandLine": "ls", "IsDaemon": True}),
    ("run_command", {"CommandLine": "ls", "Env": {"A": "1"}}),
    ("read_file", {"Path": "/a", "Follow": True}), ("manage_task", {"Action": "send_input"}),
    ("manage_task", {"Action": "status"}), ("manage_task", {"Action": "kill", "TaskId": "1"}),
    ("manage_task", {"Action": "status", "TaskId": "c/task-1", "Input": "y"}),
    ("manage_task", {"Action": "status", "TaskId": ["c/task-1"]}),
    ("manage_task", {"Action": "list", "TaskId": "c/task-1/x"}),
    (None, {}), ("run_command", "ls"),
])
def test_translate_refuses_what_it_does_not_read(tool, args):
    with pytest.raises(ValueError):
        agy.translate(tool, args)


def test_permission_allows_only_an_explicit_guard_allow(cluster_home):
    s = spec(cluster_home)
    tree = s["cwd"]
    assert agy.permission(s, "run_command", {"CommandLine": "ls"}) is None
    assert agy.permission(s, "write_file", {"Path": f"{tree}/a.txt", "Content": "x"}) is None
    home = s["user_home"]
    assert "write" in str(agy.permission(s, "write_file", {"Path": f"{home}/x", "Content": "x"}))
    assert agy.permission(s, "search_web", {"query": "x"}) is not None
    assert agy.permission(s, "run_command", {"CommandLine": "ls", "BypassSandbox": True})
    broken = {**s, "branch": "nonsense"}
    assert agy.permission(broken, "run_command", {"CommandLine": "ls"}) is not None


def test_hook_answers_force_ask_or_deny_never_allow(cluster_home):
    s = spec(cluster_home)
    Path(s["dir"]).mkdir(parents=True)
    argv = ["--home", s["cluster_home"], "--session", SID, "--role", "worker", "--branch",
            s["branch"], "--user-home", s["user_home"], "--dir", s["dir"]]

    def ask(name, args):
        payload = {"hookEventName": "PreToolUse", "conversationId": "c-1", "cwd": s["cwd"],
                   "toolCall": {"name": name, "args": args, "id": f"id-{name}"}}
        return json.loads(agy.hook_decide(argv, json.dumps(payload)))["decision"]

    assert ask("run_command", {"CommandLine": "ls"}) == "force_ask"
    assert ask("write_file", {"Path": f"{s['user_home']}/x", "Content": ""}) == "deny"
    assert ask("search_web", {"query": "x"}) == "deny"
    assert (Path(s["dir"]) / "hooks.log").read_text().count("\n") == 3
    assert json.loads(agy.hook_decide(["--bogus", "1"], "{}"))["decision"] == "deny"


def test_the_hook_wrapper_denies_when_cluster_cannot_run(tmp_path):
    s = {"cluster_home": "/x", "session_id": SID, "role": "worker", "branch": "b",
         "user_home": "/h", "dir": str(tmp_path), "cluster_bin": str(tmp_path / "missing")}
    command = json.loads(agy.hooks_json(s))["cluster"]["PreToolUse"][0]["hooks"][0]["command"]
    broken = tmp_path / "broken"
    broken.write_text("#!/bin/sh\necho '{\"decision\":\"allow\"}'\n")
    broken.chmod(0o755)
    for cbin in ("missing", "broken"):
        cmd = command.replace(str(tmp_path / "missing"), str(tmp_path / cbin))
        p = subprocess.run(["/bin/sh", "-c", cmd], input="{}", capture_output=True, text=True)
        assert p.returncode == 0 and json.loads(p.stdout)["decision"] == "deny", p.stdout



def _slow_cluster(tmp_path: Path, hook_body: str = "exec sleep 30") -> Path:
    """A `cluster` whose `agy-hook` is slow to start (the 2026-12-11 pause: the hook's Python
    took longer than agy's 30 s hook timeout to reach its own deadline); every other verb runs"""
    cbin = tmp_path / "slow-cluster"
    cbin.write_text(f'#!/bin/sh\ncase "$1" in agy-hook) {hook_body};; esac\n'
                    f'exec {sys.executable} -I -m cluster "$@"\n')
    cbin.chmod(0o755)
    return cbin


def test_the_hook_wrapper_denies_at_its_own_deadline_and_keeps_the_call(tmp_path):
    """The wrapper's deadline runs from its own start, Python's start included: a hook that
    has not decided by then is the wrapper's deny (never agy's timeout, which fails open), and
    the payload of the call it denied is kept for the holder (`agy.WRAPPER_DENIED`)"""
    s = {"cluster_home": "/x", "session_id": SID, "role": "worker", "branch": "b",
         "user_home": "/h", "dir": str(tmp_path), "cluster_bin": str(_slow_cluster(tmp_path)),
         "hook_deadline_s": 0.5}
    (tmp_path / agy.WRAPPER_DENIED).mkdir()  # the holder's, made at its setup
    command = json.loads(agy.hooks_json(s))["cluster"]["PreToolUse"][0]["hooks"][0]["command"]
    payload = {"hookEventName": "PreToolUse", "conversationId": "c", "toolCall": {
        "id": "call_7", "name": "run_command", "args": {"CommandLine": "ls"}}}
    start = time.monotonic()
    p = subprocess.run(["/bin/sh", "-c", command], input=json.dumps(payload),
                       capture_output=True, text=True, timeout=agy.HOOK_TIMEOUT_S)
    assert p.returncode == 0 and p.stdout == agy.WRAPPER_DENY + "\n", p.stdout
    assert time.monotonic() - start < agy.HOOK_TIMEOUT_S / 3
    [kept] = (tmp_path / agy.WRAPPER_DENIED).iterdir()
    assert json.loads(kept.read_text()) == payload
    # the payload moved; its emptied answer file is left for the holder's sweep (one fork
    # fewer past the deadline)
    left = list(tmp_path.glob("hookcall.*"))
    assert [x.suffix for x in left] == [".o"] and left[0].read_text() == ""
    # a decision in time is passed on, and nothing is kept: the default deadline, so that
    # only the deny half depends on timing
    (tmp_path / "slow-cluster").write_text(
        "#!/bin/sh\ncat >/dev/null; echo '{\"decision\":\"force_ask\",\"reason\":\"x\"}'\n")
    s.pop("hook_deadline_s")
    command = json.loads(agy.hooks_json(s))["cluster"]["PreToolUse"][0]["hooks"][0]["command"]
    p = subprocess.run(["/bin/sh", "-c", command], input=json.dumps(payload),
                       capture_output=True, text=True, timeout=agy.HOOK_TIMEOUT_S)
    assert json.loads(p.stdout)["decision"] == "force_ask"
    assert len(list((tmp_path / agy.WRAPPER_DENIED).iterdir())) == 1
    assert list(tmp_path.glob("hookcall.*")) == left  # an answer: both its files removed



def test_the_hook_wrapper_ends_at_its_deadline_whatever_the_hook_left_running(tmp_path):
    """Security review of #84: a hook that leaves a process holding its output open (here a
    background `sleep`) must not keep the wrapper past its deadline: the wrapper waits for the
    hook's own process only, and reads its answer from a file, never to the end of a pipe"""
    s = {"cluster_home": "/x", "session_id": SID, "role": "worker", "branch": "b",
         "user_home": "/h", "dir": str(tmp_path),
         "cluster_bin": str(_slow_cluster(tmp_path, "sleep 30 & exec sleep 30")),
         "hook_deadline_s": 0.5}
    (tmp_path / agy.WRAPPER_DENIED).mkdir()
    command = json.loads(agy.hooks_json(s))["cluster"]["PreToolUse"][0]["hooks"][0]["command"]
    payload = {"toolCall": {"id": "call_8", "name": "run_command", "args": {}}}
    start = time.monotonic()
    p = subprocess.run(["/bin/sh", "-c", command], input=json.dumps(payload),
                       capture_output=True, text=True, timeout=agy.HOOK_TIMEOUT_S)
    assert p.stdout == agy.WRAPPER_DENY + "\n", p.stdout
    assert time.monotonic() - start < agy.HOOK_TIMEOUT_S / 3
    assert len(list((tmp_path / agy.WRAPPER_DENIED).iterdir())) == 1


def test_the_hook_wrapper_never_reads_an_answer_it_did_not_get_now(tmp_path):
    """Review L1 of #84: a wrapper agy killed leaves its answer file (`hookcall.<pid>.o`);
    a later wrapper with that pid whose payload cannot be written (here: a directory in the
    way) must not take that stale answer as its own: it denies"""
    cbin = tmp_path / "c"
    cbin.write_text("#!/bin/sh\ncat >/dev/null; "
                    "echo '{\"decision\":\"force_ask\",\"reason\":\"x\"}'\n")
    cbin.chmod(0o755)
    s = {"cluster_home": "/x", "session_id": SID, "role": "worker", "branch": "b",
         "user_home": "/h", "dir": str(tmp_path), "cluster_bin": str(cbin)}
    command = json.loads(agy.hooks_json(s))["cluster"]["PreToolUse"][0]["hooks"][0]["command"]
    stale = '{"decision":"force_ask","reason":"stale"}'
    # `exec` keeps the pid: the wrapper's `$$` is the one the stale files are named for. The
    # wrapper's script itself is exec'd (`command` is `/bin/sh -c <script>`, and a dash /bin/sh
    # would fork for it)
    script = shlex.split(command)[2]
    plant = (f'mkdir {tmp_path}/hookcall.$$; echo \'{stale}\' > {tmp_path}/hookcall.$$.o; '
             'exec "$1" -c "$0"')
    for sh in sorted({"/bin/sh", *(x for x in ("/bin/dash", "/bin/bash") if os.path.exists(x))}):
        p = subprocess.run([sh, "-c", plant, script, sh], input="{}", capture_output=True,
                           text=True, timeout=agy.HOOK_TIMEOUT_S)
        assert p.stdout == agy.WRAPPER_DENY + "\n", (sh, p.stdout)
        for x in tmp_path.glob("hookcall.*"):
            x.rmdir() if x.is_dir() else x.unlink()



def test_the_hook_wrapper_prints_its_deny_in_every_shell_whatever_fails(tmp_path):
    """Review of #84: no redirection that fails may end the wrapper silently (a POSIX shell
    exits on a failed redirection of a special builtin such as `:` or `exec`): agy fails open
    on a hook with no output. A closed stdin, an unwritable session dir"""
    cbin = tmp_path / "c"
    cbin.write_text("#!/bin/sh\ncat >/dev/null; echo '{\"decision\":\"force_ask\"}'\n")
    cbin.chmod(0o755)
    gone = tmp_path / "gone"
    s = {"cluster_home": "/x", "session_id": SID, "role": "worker", "branch": "b",
         "user_home": "/h", "dir": str(gone), "cluster_bin": str(cbin)}
    script = shlex.split(json.loads(agy.hooks_json(s))["cluster"]["PreToolUse"][0]["hooks"][0][
        "command"])[2]
    for sh in sorted({"/bin/sh", *(x for x in ("/bin/dash", "/bin/bash") if os.path.exists(x))}):
        p = subprocess.run([sh, "-c", script], input="{}", capture_output=True, text=True,
                           timeout=agy.HOOK_TIMEOUT_S)  # the session dir is gone
        assert p.stdout == agy.WRAPPER_DENY + "\n", (sh, "no dir", p.stdout)
        p = subprocess.run([sh, "-c", "exec <&-; exec \"$1\" -c \"$0\"", script, sh],
                           capture_output=True, text=True, timeout=agy.HOOK_TIMEOUT_S)
        assert p.stdout == agy.WRAPPER_DENY + "\n", (sh, "stdin closed", p.stdout)

def test_the_hook_wrapper_passes_one_line_only(tmp_path):
    cbin = tmp_path / "c"
    denied = tmp_path / agy.WRAPPER_DENIED
    denied.mkdir()
    s = {"cluster_home": "/x", "session_id": SID, "role": "worker", "branch": "b",
         "user_home": "/h", "dir": str(tmp_path), "cluster_bin": str(cbin)}
    ask = '{"decision":"force_ask","reason":"x"}'
    deny = '{"decision":"deny","reason":"guard says no"}'
    env = {**os.environ, "LC_ALL": "en_US.UTF-8", "LANG": "en_US.UTF-8"}
    for body, want in ((f"printf '%s' '{ask}'", agy.WRAPPER_ASK),  # the wrapper's own line
                       (f"echo '{ask}'", agy.WRAPPER_ASK), (f"echo '{deny}'", deny),
                       (f"echo '{ask}'; echo", agy.WRAPPER_DENY),
                       (f"echo '{ask}'; printf x", agy.WRAPPER_DENY), ("true", agy.WRAPPER_DENY),
                       # review L-a of #84: a CR does not end a `read` line
                       (f"printf '%s\\r%s\\n' '{ask}' '{{\"decision\":\"allow\"}}'",
                        agy.WRAPPER_DENY),
                       (f"printf '%s\\r%s\\n' '{deny}' '{{\"decision\":\"allow\"}}'",
                        agy.WRAPPER_DENY),
                       # a control byte inside the line (`read` strips only the ends)
                       ("printf '{\"decision\":\"deny\",\\t\"reason\":\"x\"}\\n'",
                        agy.WRAPPER_DENY),
                       # non-ASCII bytes under a UTF-8 locale: raw 0xa0 and UTF-8 U+2028
                       ("printf '{\"decision\":\"deny\",\"reason\":\"\\240\"}\\n'",
                        agy.WRAPPER_DENY),
                       ("printf '{\"decision\":\"deny\",\"reason\":\"\\342\\200\\250\"}\\n'",
                        agy.WRAPPER_DENY)):
        cbin.write_text(f"#!/bin/sh\ncat >/dev/null; {body}\n")
        cbin.chmod(0o755)
        command = json.loads(agy.hooks_json(s))["cluster"]["PreToolUse"][0]["hooks"][0][
            "command"]
        script = shlex.split(command)[2]
        for sh in sorted({"/bin/sh",
                          *(x for x in ("/bin/dash", "/bin/bash") if os.path.exists(x))}):
            p = subprocess.run([sh, "-c", script], input=b'{"id":1}', capture_output=True,
                               env=env, timeout=agy.HOOK_TIMEOUT_S)
            assert p.stdout == (want + "\n").encode(), (sh, body, p.stdout)
            kept = [json.loads(x.read_text()) for x in denied.iterdir()]
            assert kept == ([{"id": 1}] if want == agy.WRAPPER_DENY else []), (sh, body, kept)
            for x in denied.iterdir():
                x.unlink()

def test_the_hook_wrapper_deadline_can_only_be_shortened():
    for given, want in ((None, agy.HOOK_WRAPPER_S), (0.5, 0.5), (0, agy.HOOK_WRAPPER_S),
                        (-1, agy.HOOK_WRAPPER_S), (True, agy.HOOK_WRAPPER_S),
                        (agy.HOOK_TIMEOUT_S, agy.HOOK_WRAPPER_S), ("1", agy.HOOK_WRAPPER_S)):
        assert agy.wrapper_deadline({"hook_deadline_s": given}) == want, given
    assert agy.HOOK_WRAPPER_S <= agy.HOOK_TIMEOUT_S - 10

# -- the holder, black-box on the fake


class Run:
    """One agy session, its holder started as the cluster starts it"""

    def __init__(self, cluster_home: Path, fake, role: str = "worker") -> None:
        self.spec = spec(cluster_home, role)
        self.fake = fake
        # a worker's tree is a git worktree: agy's project root (`agy.found_roots` stops here)
        (Path(self.spec["cwd"]) / ".git").mkdir(parents=True, exist_ok=True)
        self.d = Path(self.spec["dir"])

    def start(self, prompt: str = "hello") -> str:
        """The holder runs and agy has the first prompt. `start_holder` returns at the
        conversation id, before the holder's check before the prompt: a tree change made
        then would race that check, not land in the turn"""
        n = len(self.fake.calls("session/prompt"))
        agy.start_holder(self.d, {**self.spec, "name": "k-0123abcd-worker-t-1-1"}, prompt,
                         os.environ)
        self.short = self.d.name
        self.wait(lambda: len(self.fake.calls("session/prompt")) > n
                  or not agy.alive(self.d))
        return self.short

    @property
    def state(self) -> dict:
        return agy._read(self.d / "state.json")

    @property
    def conv(self) -> str:
        return self.state["conversation_id"]

    def transcript(self, type_: str | None = None) -> list[dict]:
        path = Path(self.spec["transcript"])
        rows = [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
        return [r for r in rows if type_ is None or r["type"] == type_]

    def wait(self, cond, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        while not cond():
            assert time.monotonic() < deadline, self.state
            time.sleep(0.05)

    def ended(self, code: str, timeout: float = 20.0) -> None:
        """agy and the holder are gone, with this failure recorded"""
        self.wait(lambda: (self.state.get("failure") or {}).get("code") == code
                  and not agy.alive(self.d), timeout)
        assert self.fake.live() == [], self.fake.live()

    def end_turn(self, **usage: int) -> None:
        n = int(self.state.get("turns") or 0)
        self.fake.end_turn(self.conv, usage)
        self.wait(lambda: int(self.state.get("turns") or 0) > n
                  and self.state.get("status") == "idle")


def test_start_a_turn_and_its_usage(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    short = r.start("do the thing")
    assert short == SID and agy.alive(r.d)
    new = fake_agy.calls("session/new")[0]["params"]
    assert new["cwd"] == r.spec["cwd"]
    assert new["_meta"]["antigravity"]["systemPrompt"]["append"] == "ROLE-PROMPT-MARK"
    configs = [(c["params"]["configId"], c["params"]["value"])
               for c in fake_agy.calls("session/set_config_option")]
    assert configs == [("mode", "default"), ("model", "gemini-3.8-flash"),
                       ("thought_level", "low")]
    res = fake_agy.tool(r.conv, "run_command", {"CommandLine": "echo hi > out.txt"}, run=True)
    assert res["asked"] and not res["blocked"]
    assert (Path(r.spec["cwd"]) / "out.txt").read_text() == "hi\n"
    r.end_turn(inputTokens=7, outputTokens=3, cachedReadTokens=5, cachedWriteTokens=1)
    usage = r.transcript("assistant")[-1]["message"]["usage"]
    assert usage == {"input_tokens": 7, "output_tokens": 3, "cache_read_input_tokens": 5,
                     "cache_creation_input_tokens": 1}
    assert r.transcript("user")[0]["message"]["content"] == "do the thing"
    assert "failure" not in r.state
    assert (r.d / "hooks.log").read_text().startswith(res.get("id", "call_"))


def test_a_message_mid_turn_is_prompted_at_once_and_joins_the_turn(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    fake_agy.tool(r.conv, "run_command", {"CommandLine": "true"})
    agy.deliver(r.d, "and also this", os.environ)
    r.wait(lambda: len(fake_agy.calls("session/prompt")) == 2)
    assert r.state["status"] == "busy"
    r.end_turn(outputTokens=20)
    assert len(r.transcript("assistant")) == 1  # one turn, two prompts
    # agy answered the first prompt as the second arrived (the fake's 100 in, 10 out); the
    # second carries the rest of the turn
    usage = r.transcript("assistant")[0]["message"]["usage"]
    assert usage["output_tokens"] == 10 + 20 and usage["input_tokens"] == 100 + 100


def test_fake_agy_records_a_mid_turn_prompt_only_once_it_has_joined_the_turn(
        tmp_path, fake_agy, monkeypatch):
    """#84 CI: `calls("session/prompt")` must not show a mid-turn prompt before `Server.handle`
    has answered the running prompt and replaced `turn["ids"]`; an `end_turn` sent then would
    otherwise end only the first prompt and strand the second in a new turn"""
    import io

    from fakes import fake_agy as fa

    out = io.StringIO()
    monkeypatch.setattr(fa.sys, "stdout", out)
    server = fa.Server(tmp_path / "g", str(tmp_path))
    server.handle({"id": 0, "method": "session/new", "params": {"cwd": str(tmp_path)}})
    assert server.sid is not None
    server.handle({"id": 1, "method": "session/prompt",
                   "params": {"prompt": [{"type": "text", "text": "first"}]}})

    def answers() -> dict[int, int]:
        with server.out:
            rows = [json.loads(x) for x in out.getvalue().splitlines()]
        return {m["id"]: m["result"]["usage"]["outputTokens"] for m in rows
                if "result" in m and m.get("id") in (1, 2)}

    def turn_open() -> bool:
        with server.cv:
            return server.turn is not None

    t: threading.Thread | None = None
    try:
        with server.cv:
            t = threading.Thread(target=server.handle, args=({
                "id": 2, "method": "session/prompt",
                "params": {"prompt": [{"type": "text", "text": "second"}]}},))
            t.start()
            deadline = time.monotonic() + 5
            while len(json.loads(server.conv(server.sid).read_text())["prompts"]) < 2:
                assert time.monotonic() < deadline
                time.sleep(0.01)
            assert len(fake_agy.calls("session/prompt")) == 1
        deadline = time.monotonic() + 5
        while len(fake_agy.calls("session/prompt")) < 2:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert answers() == {1: 10}
        fake_agy.end_turn(server.sid, {"outputTokens": 20})
        deadline = time.monotonic() + 5
        while turn_open():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert answers() == {1: 10, 2: 20}
    finally:
        if t is not None:
            t.join(5)
        with server.cv:
            if server.turn is not None:
                server.turn["cancelled"] = True
        deadline = time.monotonic() + 5
        while turn_open() and time.monotonic() < deadline:
            time.sleep(0.01)


def test_fake_agy_reports_end_and_exit_results_atomically(tmp_path, fake_agy, monkeypatch):
    """`end` and `exit` control results must go through atomic `_report` (temp file + rename),
    so `FakeAgy._ctl` polling `result.exists()` can never read an empty truncated `.result`."""
    import io

    from fakes import fake_agy as fa

    reported: list[tuple[str, dict]] = []
    real_report = fa._report

    def spy_report(path: str, res: dict) -> None:
        reported.append((path, res))
        real_report(path, res)

    monkeypatch.setattr(fa, "_report", spy_report)
    monkeypatch.setattr(fa.sys, "stdout", io.StringIO())

    # `end` action uses `_report`
    server = fa.Server(tmp_path / "g1", str(tmp_path))
    server.sid = "conv-end"
    server.turn = {"ids": [1], "cancelled": False, "usage": dict(fa.USAGE)}
    end_result = tmp_path / "end.result"
    monkeypatch.setattr(server, "actions",
                        lambda: iter([{"end": {"usage": {"outputTokens": 7}},
                                       "_result": str(end_result)}]))
    server.run_turn()
    assert reported == [(str(end_result), {})]
    assert json.loads(end_result.read_text()) == {}

    # `exit` action uses `_report` before `os._exit`
    reported.clear()
    exited: list[int] = []

    def fake_os_exit(code: int) -> None:
        exited.append(code)
        raise SystemExit(code)

    monkeypatch.setattr(fa.os, "_exit", fake_os_exit)
    server2 = fa.Server(tmp_path / "g2", str(tmp_path))
    server2.sid = "conv-exit"
    server2.turn = {"ids": [2], "cancelled": False, "usage": dict(fa.USAGE)}
    exit_result = tmp_path / "exit.result"
    monkeypatch.setattr(server2, "actions",
                        lambda: iter([{"exit": 9, "_result": str(exit_result)}]))
    with pytest.raises(SystemExit) as exc:
        server2.run_turn()
    assert exc.value.code == 9 and exited == [9]
    assert reported == [(str(exit_result), {})]
    assert json.loads(exit_result.read_text()) == {}

    # `FakeAgy.calls` ignores a partial line from a concurrent append
    (fake_agy.state / "calls.jsonl").write_text('{"method":"initialize"}\n{"method":')
    assert fake_agy.calls("initialize") == [{"method": "initialize"}]


#: The fake's usage for a prompt agy answered, as the assistant entry has it
FAKE_USAGE = {"input_tokens": 100, "output_tokens": 10, "cache_read_input_tokens": 50,
              "cache_creation_input_tokens": 0}


def _counted(conn, r) -> dict:
    """The sessions row's usage, counted from the agy transcript as the supervisor counts it"""
    from cluster import db, sessions

    with db.write(conn):
        conn.execute("UPDATE sessions SET transcript_path = ? WHERE session_id = ?",
                     (r.spec["transcript"], SID))
    sessions.record_usage(conn, SID)
    row = conn.execute("SELECT usage FROM sessions WHERE session_id = ?", (SID,)).fetchone()
    return json.loads(row[0]) if row[0] else {}


def _answered_then_mail(r, fake_agy) -> None:
    """A turn whose first prompt agy has answered: mail arrived mid-turn (agy answers the
    running prompt with its usage so far as it takes the new one)"""
    r.start("the order")
    agy.deliver(r.d, "mail mid-turn", os.environ)
    r.wait(lambda: len(fake_agy.calls("session/prompt")) == 2)


def test_a_turn_cut_by_a_failure_keeps_the_usage_agy_reported(cluster_home, fake_agy, conn):
    """The usage agy reported before a failed check cut the turn (killed at once, the order
    paused) is the turn's assistant entry, and the sessions row counts it; a holder started
    afterwards counts only its own turn"""
    _order(conn)
    fake_agy.config(hook_crash=True)  # the call runs with no hook entry: `agy_hook_missing`
    r = Run(cluster_home, fake_agy)
    _answered_then_mail(r, fake_agy)
    fake_agy.tool(r.conv, "run_command", {"CommandLine": "true"})
    r.ended("agy_hook_missing")
    assert _order_state(conn) == "paused"
    [cut] = r.transcript("assistant")
    assert cut["message"]["usage"] == FAKE_USAGE
    got = _counted(conn, r)
    assert (got["api_calls"], got["input"], got["output"]) == (1, 100, 10), got
    # resumed (a new launch, as the supervisor resumes it): a new holder loads the
    # conversation; the cut turn is not counted again
    fake_agy.config(hook_crash=False)
    agy.deliver(r.d, "continue", os.environ,
                launch={**r.spec, "name": "k-0123abcd-worker-t-1-1"}, conversation=r.conv)
    r.wait(lambda: fake_agy.calls("session/prompt")[-1]["params"]["prompt"][0]["text"]
           == "continue")
    r.end_turn(inputTokens=7, outputTokens=3, cachedReadTokens=5, cachedWriteTokens=1)
    entries = r.transcript("assistant")
    assert len(entries) == 2 and entries[0]["message"]["id"] != entries[1]["message"]["id"]
    got = _counted(conn, r)
    assert (got["api_calls"], got["input"], got["output"]) == (2, 107, 13), got


def test_a_stop_agy_answers_counts_the_whole_turn_once(cluster_home, fake_agy, conn):
    """A stop (a pause, a cancel): agy answers the cancel with the rest of the turn's usage;
    one entry has both prompts' usage"""
    _order(conn)
    r = Run(cluster_home, fake_agy)
    _answered_then_mail(r, fake_agy)
    assert agy.stop_holder(r.d, 30)
    [entry] = r.transcript("assistant")
    assert entry["message"]["usage"] == {k: 2 * v for k, v in FAKE_USAGE.items()}
    got = _counted(conn, r)
    assert (got["api_calls"], got["input"], got["output"]) == (1, 200, 20), got


def test_a_stop_agy_does_not_answer_keeps_the_usage_agy_reported(cluster_home, fake_agy,
                                                                 conn):
    """A stop that ends agy before it answers the cancel: the usage agy reported before is
    the turn's entry"""
    _order(conn)
    fake_agy.config(hang=True)
    r = Run(cluster_home, fake_agy)
    _answered_then_mail(r, fake_agy)
    assert agy.stop_holder(r.d, 30)
    r.wait(lambda: fake_agy.live() == [])
    [entry] = r.transcript("assistant")
    assert entry["message"]["usage"] == FAKE_USAGE
    got = _counted(conn, r)
    assert (got["api_calls"], got["input"], got["output"]) == (1, 100, 10), got


def test_a_turn_cut_before_agy_reported_any_usage_writes_no_entry(cluster_home, fake_agy,
                                                                   conn):
    """No usage reported: no entry (never a made-up count, nor an empty call)"""
    _order(conn)
    fake_agy.config(hook_crash=True)
    r = Run(cluster_home, fake_agy)
    r.start()
    fake_agy.tool(r.conv, "run_command", {"CommandLine": "true"})
    r.ended("agy_hook_missing")
    assert r.transcript("assistant") == []


def test_stop_mid_tool_call_cancels_and_leaves_nothing(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    t = threading.Thread(target=lambda: fake_agy.tool(
        r.conv, "run_command", {"CommandLine": "sleep 60"}, run=True, timeout=60))
    t.start()
    r.wait(lambda: len(fake_agy.live()) == 2)  # agy and its sleep
    began = time.monotonic()
    assert agy.stop_holder(r.d, 20)
    assert time.monotonic() - began < 10
    t.join(10)
    assert fake_agy.calls("session/cancel") and fake_agy.live() == []
    assert not agy.alive(r.d) and r.state["status"] == "stopped"


def test_a_killed_holder_is_replaced_and_loads_the_conversation(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    conv = r.conv
    r.end_turn()
    os.kill(r.state["pid"], signal.SIGKILL)  # the test kills it; the cluster never does
    r.wait(lambda: not agy.alive(r.d) and fake_agy.live() == [])
    agy.deliver(r.d, "you were restarted", os.environ)
    assert agy.alive(r.d)
    load = fake_agy.calls("session/load")[-1]["params"]
    assert load["sessionId"] == conv and load["_meta"]["antigravity"]["systemPrompt"]
    after = [c for c in fake_agy.calls() if c["pid"] == fake_agy.calls("session/load")[-1]["pid"]]
    assert [c["params"]["configId"] for c in after
            if c.get("method") == "session/set_config_option"] == ["mode", "model",
                                                                     "thought_level"]
    r.wait(lambda: fake_agy.calls("session/prompt")[-1]["params"]["prompt"][0]["text"]
           == "you were restarted")


def test_a_crashing_hook_still_meets_the_permission_gate(cluster_home, fake_agy):
    fake_agy.config(hook_crash=True)
    r = Run(cluster_home, fake_agy)
    r.start()
    outside = Path(r.spec["user_home"]) / "outside.txt"
    res = fake_agy.tool(r.conv, "write_file", {"Path": str(outside), "Content": "x"}, run=True)
    assert res["blocked"] and res["asked"] and not outside.exists()
    res = fake_agy.tool(r.conv, "run_command", {"CommandLine": "echo ok > in.txt"}, run=True)
    assert not res["blocked"]
    r.ended("agy_hook_missing")  # as the call's result arrived, not at the turn's end



def test_a_hook_slower_than_agys_timeout_is_denied_not_failed_open(cluster_home, fake_agy,
                                                                   tmp_path):
    """The 2026-12-11 pause (agentic_cluster-codex-vendor): `cluster agy-hook` was still
    starting when agy's hook timeout passed; agy failed open, gate 2 allowed the call, it ran
    with no hook entry and the order paused (`agy_hook_missing`). The wrapper now denies
    first, on its own clock, and keeps the call: the call does not run, and the holder knows
    the hook's deny, so the turn goes on"""
    fake_agy.config(hook_timeout=15)
    r = Run(cluster_home, fake_agy)
    r.spec.update(cluster_bin=str(_slow_cluster(tmp_path)), hook_deadline_s=1.0)
    r.start()
    res = fake_agy.tool(r.conv, "run_command", {"CommandLine": "touch ran.txt"}, run=True)
    assert res["blocked"] and not res["asked"], res  # the wrapper's deny, before agy's timeout
    assert not (Path(r.spec["cwd"]) / "ran.txt").exists()
    r.end_turn()
    assert "failure" not in r.state and agy.alive(r.d)
    assert [x.split("\t")[1:] for x in (r.d / "hooks.log").read_text().splitlines()] == \
        [["run_command", "deny"]]


def test_a_call_that_ran_with_only_a_hook_deny_fails_the_turn(cluster_home, fake_agy,
                                                              tmp_path):
    """Security review of #84: a deny is evidence only that a failed call did not run. A call
    that ran with a deny as its only hook entry (agy ignored the wrapper's deny; gate 2,
    which has no deny of the guard here, allowed it) pauses the order"""
    fake_agy.config(hook_timeout=15, ignore_deny=True)
    r = Run(cluster_home, fake_agy)
    r.spec.update(cluster_bin=str(_slow_cluster(tmp_path)), hook_deadline_s=1.0)
    r.start()
    res = fake_agy.tool(r.conv, "run_command", {"CommandLine": "true"}, run=True)
    assert res["asked"] and not res["blocked"], res  # the deny ignored, the holder allowed
    r.ended("agy_hook_missing")

def test_a_tool_that_ran_without_a_permission_request_fails_the_turn(cluster_home, fake_agy):
    fake_agy.config(skip_permission=True)
    r = Run(cluster_home, fake_agy)
    r.start()
    fake_agy.tool(r.conv, "run_command", {"CommandLine": "true"}, run=True)
    r.ended("agy_unguarded_tool_call")


#: agy 1.6.0 asks neither the hook nor the client for these (issue 172)
UNHOOKED = ["manage_task", "update_steps"]


def _background(r: "Run", fake) -> str:
    """A run_command sent to the background in the open turn: its task id"""
    res = fake.tool(r.conv, "run_command", {"CommandLine": "sleep 20", "WaitMsBeforeAsync": 500},
                    background=True)
    assert res["asked"] and not res["blocked"], res
    return res["output"].rsplit("TaskId: ", 1)[1]


def test_an_unasked_manage_task_on_its_own_task_is_allowed_after_the_fact(cluster_home,
                                                                         fake_agy):
    """Issue 172: agy 1.6.0 runs manage_task without asking the hook or the holder. A call the
    hook would have allowed (list; status and kill on this session's own task) is no failure:
    allowed after the fact, `post_allow` in hooks.log, once per call. update_steps too"""
    fake_agy.config(unhooked=UNHOOKED)
    r = Run(cluster_home, fake_agy)
    r.start()
    task = _background(r, fake_agy)
    assert task == f"{r.conv}/task-1"
    for args in ({"Action": "status", "TaskId": "{task}"}, {"Action": "list"},
                 {"Action": "kill", "TaskId": "{task}", "toolSummary": "stop it"}):
        res = fake_agy.tool(r.conv, "manage_task", args)
        assert not res["asked"] and not res["blocked"], res
    res = fake_agy.tool(r.conv, "update_steps", {"Steps": ["a"]})
    assert not res["asked"] and not res["blocked"]
    r.end_turn()
    assert "failure" not in r.state
    lines = [x.split("\t") for x in (r.d / "hooks.log").read_text().splitlines()]
    post = [(x[1], x[2]) for x in lines if x[2] == "post_allow"]
    assert post == [("manage_task", "post_allow")] * 3 + [("update_steps", "post_allow")]
    assert len({x[0] for x in lines if x[2] == "post_allow"}) == 4  # one line per call
    assert [x["tool"] for x in r.transcript("post_allow")] == ["manage_task"] * 3 + [
        "update_steps"]


@pytest.mark.parametrize("args", [
    {"Action": "send_input", "TaskId": "{task}", "Input": "y"},
    {"Action": "status", "TaskId": "other-conv/task-1"},
    {"Action": "status", "TaskId": "{task}", "Follow": True},
    {"Action": "kill"},
])
def test_an_unasked_manage_task_the_hook_would_refuse_still_pauses(cluster_home, fake_agy,
                                                                   args):
    """Issue 172: send_input, another session's task, a key the cluster does not read, a
    kill with no task: the hook's own check refuses it, so it ran unguarded"""
    fake_agy.config(unhooked=UNHOOKED)
    r = Run(cluster_home, fake_agy)
    r.start()
    _background(r, fake_agy)
    res = fake_agy.tool(r.conv, "manage_task", args)
    assert not res["asked"] and not res["blocked"]
    r.ended("agy_unguarded_tool_call")
    assert "manage_task" in r.state["failure"]["detail"]
    assert "post_allow" not in (r.d / "hooks.log").read_text()


def test_a_hooked_manage_task_is_judged_by_the_same_check(cluster_home, fake_agy):
    """A version that asks the hook for manage_task: its own task is allowed by both gates;
    another session's task is denied by the hook and does not run (no failure)"""
    r = Run(cluster_home, fake_agy)
    r.start()
    _background(r, fake_agy)
    own = fake_agy.tool(r.conv, "manage_task", {"Action": "status", "TaskId": "{task}"})
    assert own["asked"] and not own["blocked"], own
    other = fake_agy.tool(r.conv, "manage_task",
                          {"Action": "status", "TaskId": "other-conv/task-1"})
    assert other["blocked"] and not other["asked"] and "task_refused" in other["reason"]
    r.end_turn()
    assert "failure" not in r.state
    assert "post_allow" not in (r.d / "hooks.log").read_text()


def _ran(name: str) -> dict:
    return {"name": name, "status": "completed", "raw": {"output": "", "exit_code": 0},
            "turn": 1}


def test_the_after_the_fact_judge_needs_the_session_conversation(cluster_home, tmp_path):
    """Lead decision on issue 172: with this session's conversation id not known yet, a
    manage_task call is refused (the order pauses), never guessed"""
    h = _holder_with_turn(cluster_home, tmp_path)
    h.call_inputs["call_1"] = [{"Action": "status", "TaskId": "conv-1/task-1"}]
    h.call_inputs["call_2"] = [{"Action": "list"}]
    for tid in ("call_1", "call_2"):
        failure = h.check({"tools": {tid: _ran("manage_task")}})
        assert failure is not None and failure[0] == "agy_unguarded_tool_call"
        assert "not known yet" in failure[1]
    h.sid = "conv-1"
    for tid in ("call_1", "call_2"):
        assert h.check({"tools": {tid: _ran("manage_task")}}) is None
        assert h.check({"tools": {tid: _ran("manage_task")}}) is None  # the turn end's re-check
    assert (h.d / "hooks.log").read_text() == (
        "call_1\tmanage_task\tpost_allow\ncall_2\tmanage_task\tpost_allow\n")


def test_the_after_the_fact_judge_reads_every_input_and_honours_the_gates(cluster_home,
                                                                          tmp_path):
    """Each input agy reported for the call is judged; a call with none, one a gate stopped
    (the holder rejected it, the hook denied it) and a tool of a permission kind are never
    allowed after the fact"""
    h = _holder_with_turn(cluster_home, tmp_path)
    h.sid = "conv-1"
    own = {"Action": "status", "TaskId": "conv-1/task-1"}
    h.call_inputs["c1"] = [own, {"Action": "status", "TaskId": "conv-2/task-1"}]
    h.call_inputs["c3"] = [own]
    h.call_inputs["c4"] = [own]
    h.call_inputs["c5"] = [{"CommandLine": "ls"}]
    h.rejected.add((1, "c3", "manage_task"))
    (h.d / "hooks.log").write_text("c4\tmanage_task\tdeny\n")
    for tid, name in (("c1", "manage_task"), ("c2", "manage_task"), ("c3", "manage_task"),
                      ("c4", "manage_task"), ("c5", "run_command")):
        failure = h.check({"tools": {tid: _ran(name)}})
        assert failure is not None and failure[0] == "agy_unguarded_tool_call", tid
    assert "post_allow" not in (h.d / "hooks.log").read_text()


def test_an_unasked_update_steps_is_no_failure(cluster_home, tmp_path):
    h = _holder_with_turn(cluster_home, tmp_path)
    h.sid = "conv-1"
    h.call_inputs["s1"] = [{"Steps": ["a"]}]
    assert h.check({"tools": {"s1": _ran("update_steps")}}) is None
    assert (h.d / "hooks.log").read_text() == "s1\tupdate_steps\tpost_allow\n"


def test_the_hook_and_gate_2_refuse_another_sessions_task(cluster_home):
    """The tightened hook (lead decision on issue 172): status and kill name a task of this
    session's conversation or one of its recorded child conversations; with no conversation id
    recorded yet, every manage_task is denied"""
    s = spec(cluster_home)
    d = Path(s["dir"])
    d.mkdir(parents=True)
    argv = ["--home", s["cluster_home"], "--session", SID, "--role", "worker", "--branch",
            s["branch"], "--user-home", s["user_home"], "--dir", s["dir"]]

    def ask(args):
        payload = {"hookEventName": "PreToolUse", "conversationId": "conv-1", "cwd": s["cwd"],
                   "toolCall": {"name": "manage_task", "args": args, "id": "m"}}
        return json.loads(agy.hook_decide(argv, json.dumps(payload)))

    assert ask({"Action": "list"})["decision"] == "deny"  # no conversation id recorded
    agy._write(d / "state.json", {"conversation_id": "conv-1",
                                  "child_conversations": ["child-1"]})
    assert ask({"Action": "list"})["decision"] == "force_ask"
    assert ask({"Action": "status", "TaskId": "conv-1/task-3"})["decision"] == "force_ask"
    assert ask({"Action": "kill", "TaskId": "child-1/task-1"})["decision"] == "force_ask"
    refused = ask({"Action": "kill", "TaskId": "conv-2/task-1"})
    assert refused["decision"] == "deny" and "task_refused" in refused["reason"]
    assert ask({"Action": "status", "TaskId": "conv-1/task-1", "X": 1})["decision"] == "deny"
    assert agy.permission(s, "manage_task", {"Action": "list"}) is not None  # no conversation
    assert agy.permission(s, "manage_task", {"Action": "status", "TaskId": "conv-1/task-1"},
                          conversation_id="conv-1") is None
    assert "task_refused" in str(agy.permission(
        s, "manage_task", {"Action": "status", "TaskId": "conv-2/task-1"},
        conversation_id="conv-1"))
    assert agy.permission(s, "manage_task", {"Action": "status", "TaskId": "child-1/task-1"},
                          conversation_id="conv-1", child_conversations={"child-1"}) is None


def test_an_unknown_tool_is_refused_by_both_gates(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    res = fake_agy.tool(r.conv, "search_web", {"query": "x"})
    assert res["blocked"] and not res["asked"]  # the hook denied it
    fake_agy.config(hook_crash=True)
    res = fake_agy.tool(r.conv, "send_message", {"Message": "x"})
    assert not res["blocked"] and not res["asked"]  # the fake ran it unasked
    r.ended("agy_unguarded_tool_call")
    perms = [x for x in r.transcript("permission")]
    assert perms == []


def test_a_tree_with_customization_roots_is_refused(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    (Path(r.spec["cwd"]) / ".agents").mkdir()
    with pytest.raises(agy.HolderError) as e:
        r.start()
    assert e.value.code == "vendor_files_in_tree"
    assert fake_agy.calls() == []


def test_remove_stops_and_deletes_the_session_dir_but_keeps_the_transcript(cluster_home,
                                                                            fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    r.end_turn()
    assert agy.remove_holder(r.d)
    assert not r.d.exists() and fake_agy.live() == []
    assert r.transcript("assistant")


def test_a_tool_that_ran_and_failed_unasked_fails_the_turn(cluster_home, fake_agy):
    fake_agy.config(skip_permission=True)
    r = Run(cluster_home, fake_agy)
    r.start()
    res = fake_agy.tool(r.conv, "run_command", {"CommandLine": "touch ran.txt; exit 3"},
                        run=True)
    assert res["exit_code"] == 3 and (Path(r.spec["cwd"]) / "ran.txt").exists()
    r.ended("agy_unguarded_tool_call")


def test_calls_the_gates_stopped_do_not_fail_the_turn(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    assert fake_agy.tool(r.conv, "search_web", {"query": "x"})["blocked"]  # hook deny
    outside = Path(r.spec["user_home"]) / "x.txt"
    fake_agy.config(hook_crash=True)
    assert fake_agy.tool(r.conv, "write_file", {"Path": str(outside), "Content": ""},
                         run=True)["blocked"]  # the holder's reject
    r.end_turn()
    assert "failure" not in r.state


def test_a_call_that_ends_after_the_turn_is_accounted_for(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    fake_agy.tool(r.conv, "run_command", {"CommandLine": "true"}, run=True, late=True)
    r.end_turn()
    # the late end recorded and checked (the holder handles it before the next prompt)
    r.wait(lambda: any(x.get("late") for x in r.transcript("tool")))
    agy.post(r.d, "next")
    r.wait(lambda: r.state.get("status") == "busy")
    assert "failure" not in r.state  # allowed by both gates: accounted for
    fake_agy.config(skip_permission=True)
    fake_agy.tool(r.conv, "run_command", {"CommandLine": "true"}, run=True, late=True)
    fake_agy.end_turn(r.conv, {})
    r.ended("agy_unguarded_tool_call")


def test_a_rejected_call_that_ran_anyway_fails_the_turn(cluster_home, fake_agy):
    fake_agy.config(hook_crash=True, ignore_reject=True)
    r = Run(cluster_home, fake_agy)
    r.start()
    outside = Path(r.spec["user_home"]) / "ran-anyway.txt"
    res = fake_agy.tool(r.conv, "write_file", {"Path": str(outside), "Content": "x"}, run=True)
    assert res["asked"] and not res["blocked"]  # the holder rejected; agy ran it
    outside.unlink()
    r.ended("agy_unguarded_tool_call")


def test_a_denied_call_that_ran_and_printed_the_marker_fails_the_turn(cluster_home, fake_agy):
    fake_agy.config(ignore_deny=True, skip_permission=True)
    r = Run(cluster_home, fake_agy)
    r.start()
    marker = f"{agy.HOOK_DENIED}: spoofed"
    res = fake_agy.tool(r.conv, "run_command", {
        "CommandLine": f"echo '{marker}'; touch {r.spec['user_home']}/x; exit 1"}, run=True)
    assert res["exit_code"] == 1 and marker in res["output"]  # the hook denied it; it ran
    r.ended("agy_unguarded_tool_call")


def test_a_customization_root_that_appears_ends_the_session_at_the_turn_end(cluster_home,
                                                                           fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    (Path(r.spec["cwd"]) / ".agents").mkdir()  # as a checkout would bring it, no hook sees it
    n = int(r.state.get("turns") or 0)
    fake_agy.end_turn(r.conv, {})
    r.wait(lambda: int(r.state.get("turns") or 0) > n and "failure" in r.state)
    assert r.state["failure"]["code"] == "vendor_files_in_tree"


def test_a_customization_root_is_checked_before_every_prompt(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    r.end_turn()
    prompts = len(fake_agy.calls("session/prompt"))
    (Path(r.spec["cwd"]) / "_Agent").mkdir()
    agy.post(r.d, "next")
    r.wait(lambda: not agy.alive(r.d))
    assert len(fake_agy.calls("session/prompt")) == prompts
    assert r.state["failure"]["code"] == "vendor_files_in_tree"


def test_the_agy_state_is_in_the_cluster_home_and_no_session_reaches_it(cluster_home):
    s = spec(cluster_home)
    root = agy.agy_root(cluster_home)
    assert root.parent == Path(cluster_home).resolve()
    other = root / CID / "s-0000bbbb"
    # (the file tools' reads of it are refused by the agy guard rules, with the vendor)
    for tool, args in (("write_file", {"Path": f"{s['dir']}/gemini/config/hooks.json",
                                       "Content": "{}"}),
                       ("run_command", {"CommandLine": f"cat {other}/launch.json"}),
                       ("run_command", {"CommandLine": f"grep -r x {root}"})):
        assert agy.permission(s, tool, args) is not None, (tool, args)


# -- review of #70 and the verifier's findings: each failed before its fix


def _order(conn):
    import rows

    rows.order(conn, "o-1", "running", cluster_id=CID)
    rows.session(conn, SID, "working", role="worker")


def _order_state(conn) -> str:
    return conn.execute("SELECT state FROM orders WHERE order_id = 'o-1'").fetchone()[0]


def test_a_verdict_is_recorded_and_paused_while_the_holder_stops(cluster_home, fake_agy, conn):
    """#70 blocking 1: an unasked read, then a stop; the verdict is kept and the order paused"""
    _order(conn)
    fake_agy.config(skip_permission=True, hook_crash=True)
    r = Run(cluster_home, fake_agy)
    r.start()
    (Path(r.spec["cwd"]) / "a.txt").write_text("x")
    fake_agy.tool(r.conv, "read_file", {"Path": f"{r.spec['cwd']}/a.txt"}, run=True)
    agy.stop_holder(r.d, 20)
    r.ended("agy_unguarded_tool_call")
    assert _order_state(conn) == "paused"
    assert r.state["status"] == "stopped"


def test_a_root_found_at_the_turn_end_ends_agy_at_once(cluster_home, fake_agy, conn):
    """#70 blocking 2"""
    _order(conn)
    r = Run(cluster_home, fake_agy)
    r.start()
    (Path(r.spec["cwd"]) / ".agents").mkdir()
    fake_agy.end_turn(r.conv, {})
    r.ended("vendor_files_in_tree", timeout=5)
    assert _order_state(conn) == "paused"


@pytest.mark.parametrize("where,found", [
    (".agents", True), ("_Agent", True), (".claude/skills", True), (".GEMINI/Skills", True),
    (".cursor/skills", True), (".claude/commands", False), ("sub/.agents", False),
    ("src/pkg/_agent", False), ("agents", False),
])
def test_the_roots_agy_loads_are_the_trees_top_level(tmp_path, where, found):
    """#70 blocking 3: what agy 1.5.27 loads (docs/vendors.md 4.4): the tree's top level,
    the four roots and the skill dirs the binary lists; not below it"""
    tree = tmp_path / "wt"
    (tree / ".git").mkdir(parents=True)
    (tree / where).mkdir(parents=True)
    assert bool(agy.found_roots(tree)) is found, agy.found_roots(tree)


def test_the_roots_check_walks_up_to_the_repository_root(tmp_path):
    (tmp_path / ".agents").mkdir()  # above the repository: agy does not look there
    tree = tmp_path / "wt"
    tree.mkdir()
    (tree / ".git").write_text("gitdir: /x\n")  # a worktree: `.git` is a file
    assert agy.found_roots(tree) == []
    (tree / ".git").unlink()  # no repository: agy walks up, and so does the check
    assert agy.found_roots(tree) == [str(tmp_path / ".agents")]


def test_a_pause_that_fails_keeps_the_failure_and_leaves_it_to_the_supervisor(
        cluster_home, tmp_path, monkeypatch):
    """#70 blocking 4: a busy store neither overwrites the recorded failure nor loses it"""
    from cluster.vendors import agy_holder

    d = tmp_path / "s"
    d.mkdir()
    agy._write(d / "launch.json", spec(cluster_home))
    h = agy_holder.Holder(d)
    monkeypatch.setattr(agy_holder, "PAUSE_RETRY_S", 0.3)
    tries = []

    def busy(*_a):
        tries.append(1)
        raise RuntimeError("database is locked (Busy)")

    monkeypatch.setattr(h, "pause", busy)
    h.fail("agy_unguarded_tool_call", "x ran")
    h.ended("start_failed", "RuntimeError: database is locked (Busy)")
    state = agy._read(d / "state.json")
    assert state["failure"]["code"] == "agy_unguarded_tool_call"
    assert state["pause_pending"]["code"] == "agy_unguarded_tool_call" and len(tries) > 1
    assert [f["code"] for f in state["later_failures"]] == ["start_failed"]


def _holder_with_turn(cluster_home, tmp_path):
    from cluster.vendors import agy_holder

    d = tmp_path / "s"
    d.mkdir()
    agy._write(d / "launch.json", spec(cluster_home))
    h = agy_holder.Holder(d)
    h.turn_no, h.turn = 1, {"tools": {}, "text": [], "usage": {}, "failure": None, "no": 1}
    return h



def _holder_with_answered_turn(cluster_home, tmp_path):
    """A holder whose turn has usage agy reported, its `agy` a child that ends when its
    stdin closes (in its own session: the stop's SIGKILL reaches nothing else)"""
    from cluster.vendors import agy_holder

    h = _holder_with_turn(cluster_home, tmp_path)
    h.sid = "conv-1"
    h.turn["usage"] = {"inputTokens": 100, "outputTokens": 10}
    h.acp = agy_holder.Acp([sys.executable, "-c", "import sys; sys.stdin.read()"],
                           str(tmp_path), os.environ,
                           open(tmp_path / "agy.stderr", "w"))
    return h


def test_a_turn_end_that_raises_after_its_entry_is_not_counted_again(cluster_home, tmp_path,
                                                                      monkeypatch):
    """The turn's end raises after its entry is written (not a `Failure`): the stop that
    follows does not write the turn again"""
    h = _holder_with_answered_turn(cluster_home, tmp_path)

    def broken(_t):
        raise OSError("check broke")

    monkeypatch.setattr(h, "check", broken)
    with pytest.raises(OSError):
        h.end_turn()
    h.stop()
    rows = [json.loads(x) for x in Path(h.spec["transcript"]).read_text().splitlines()]
    assert [r["message"]["usage"]["input_tokens"] for r in rows
            if r["type"] == "assistant"] == [100]


def test_a_cut_turn_that_cannot_be_written_does_not_break_the_stop(cluster_home, tmp_path,
                                                                    monkeypatch, capsys):
    h = _holder_with_answered_turn(cluster_home, tmp_path)

    def broken(_t):
        raise OSError("disk full")

    monkeypatch.setattr(h, "usage_entry", broken)
    h.stop()  # does not raise
    assert h.acp is not None and h.acp.p.poll() is not None
    assert "disk full" in capsys.readouterr().err

def test_an_allow_holds_for_its_turn_id_and_tool_only(cluster_home, tmp_path):
    """#70 nit 5 and verifier F4d"""
    h = _holder_with_turn(cluster_home, tmp_path)
    (h.d / "hooks.log").write_text("call_1\trun_command\tforce_ask\n")
    h.allowed.add((1, "call_1", "run_command"))
    ran = {"status": "completed", "raw": {"output": "", "exit_code": 0}, "turn": 1}
    assert h.check({"tools": {"call_1": {**ran, "name": "run_command"}}}) is None
    assert (h.check({"tools": {"call_1": {**ran, "name": "search_web"}}}) or ("",))[0] == \
        "agy_unguarded_tool_call"  # another tool under the allowed id
    later = {"call_1": {**ran, "name": "run_command", "turn": 2}}
    assert (h.check({"tools": later}) or ("",))[0] == \
        "agy_unguarded_tool_call"  # the same id in a later turn


def test_a_tool_call_id_reused_in_a_later_turn_ends_the_session(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    fake_agy.tool(r.conv, "run_command", {"CommandLine": "true"}, run=True, id="call_dup")
    r.end_turn()
    agy.post(r.d, "next")
    r.wait(lambda: r.state.get("status") == "busy")
    fake_agy.config(hook_crash=True, skip_permission=True)
    fake_agy.tool(r.conv, "search_web", {"query": "x"}, id="call_dup")
    r.ended("agy_tool_call_reused")


def test_a_permission_request_without_a_tool_call_id_is_rejected_and_named(cluster_home,
                                                                          fake_agy):
    """#70 nits 5 and 9: a malformed request is answered (rejected) and named; no crash"""
    r = Run(cluster_home, fake_agy)
    r.start()
    fake_agy.raw(r.conv, {"id": "p-bad", "method": "session/request_permission", "params": {
        "sessionId": r.conv, "toolCall": "run_command",
        "options": [{"optionId": "allow", "kind": "allow_once"}]}})
    r.ended("agy_malformed_request")
    # the answer is written to agy's stdin, then agy's group is killed at once: the fake may
    # die before it reads the line (#77 CI). The holder records the answer it sent, after the
    # write returned: the record is the event, and its outcome is the one sent (the next
    # test checks what is written against the record, with nothing killed)
    rec = r.transcript("permission")[-1]
    assert rec == {**rec, "toolCallId": None, "tool": None, "allowed": False,
                   "outcome": {"outcome": "cancelled"}, "reason": "malformed"}
    # what the fake read, when it read it before the kill: the same cancel
    answer = [c for c in fake_agy.calls() if c.get("id") == "p-bad"]
    assert all(c["result"]["outcome"] == rec["outcome"] for c in answer)


def test_the_malformed_request_s_record_is_the_answer_written(cluster_home, tmp_path,
                                                             monkeypatch):
    """#80 review: the record is derived from the reply written to agy, not set beside it.
    Written to a stand-in stdin, so the check never depends on agy reading it in time"""
    h = _holder_with_turn(cluster_home, tmp_path)

    class Sent:
        def __init__(self) -> None:
            self.lines: list[dict] = []

        def send(self, msg: dict) -> None:
            self.lines.append(msg)

    sent = Sent()
    h.acp = sent  # type: ignore[assignment]
    failed: list[tuple[str, str]] = []
    monkeypatch.setattr(h, "fail", lambda code, detail: failed.append((code, detail)))
    h.on_request({"id": "p-bad", "method": "session/request_permission", "params": {
        "sessionId": "c", "toolCall": "run_command",
        "options": [{"optionId": "allow", "kind": "allow_once"}]}})
    assert sent.lines == [{"id": "p-bad", "result": {"outcome": {"outcome": "cancelled"}}}]
    rec = [json.loads(line) for line in Path(h.spec["transcript"]).read_text().splitlines()
           if json.loads(line).get("type") == "permission"][-1]
    assert rec["outcome"] == sent.lines[0]["result"]["outcome"] and rec["allowed"] is False
    assert [c for c, _ in failed] == ["agy_malformed_request"]


def test_the_hook_wrapper_passes_exactly_one_decision_line(tmp_path):
    """#70 nit 6"""
    s = {"cluster_home": "/x", "session_id": SID, "role": "worker", "branch": "b",
         "user_home": "/h", "dir": str(tmp_path), "cluster_bin": str(tmp_path / "c")}
    cbin = tmp_path / "c"
    cbin.write_text("#!/bin/sh\n")
    cbin.chmod(0o755)  # `hooks_json` names it only as an executable
    command = json.loads(agy.hooks_json(s))["cluster"]["PreToolUse"][0]["hooks"][0]["command"]
    for body, want in (("echo '{\"decision\":\"force_ask\",\"reason\":\"x\"}'", "force_ask"),
                       ("echo '{\"decision\":\"force_ask\",\"reason\":\"x\"}'\n"
                        "echo '{\"decision\":\"allow\"}'", "deny")):
        cbin.write_text(f"#!/bin/sh\n{body}\n")
        cbin.chmod(0o755)
        p = subprocess.run(["/bin/sh", "-c", command], input="{}", capture_output=True,
                           text=True)
        assert p.returncode == 0 and len(p.stdout.splitlines()) == 1, p.stdout
        assert json.loads(p.stdout)["decision"] == want


def test_the_reject_exemption_needs_agys_own_reject_text(cluster_home, tmp_path):
    """#70 nit 7: a rejected call that ran and failed with some text is not exempt"""
    h = _holder_with_turn(cluster_home, tmp_path)
    h.rejected.add((1, "c1", "write_file"))
    own = ('permission check failed for write_file "/x": user denied permission for '
           'write_file(/x)')
    for raw, ok in ((own, True), ("partial results: 3 lines", False)):
        seen = {"name": "write_file", "status": "failed", "raw": raw, "turn": 1}
        assert (h.check({"tools": {"c1": seen}}) is None) is ok, raw


def test_a_call_agy_failed_by_itself_is_no_proof_it_did_not_run(cluster_home, fake_agy):
    """Security review: with the hook dead, a write agy failed with no output and no
    permission request carries no gate's evidence; it is flagged (a dead hook pauses)"""
    fake_agy.config(hook_crash=True)
    r = Run(cluster_home, fake_agy)
    r.start()
    fake_agy.tool(r.conv, "write_file", {"Path": "/elsewhere/x", "Content": ""},
                  fail_none=True)
    r.ended("agy_unguarded_tool_call")


def test_only_a_gates_own_evidence_exempts_a_failed_call(cluster_home, tmp_path):
    h = _holder_with_turn(cluster_home, tmp_path)
    (h.d / "hooks.log").write_text("c2\tsearch_web\tdeny\n")
    h.rejected.add((1, "c1", "write_file"))
    rejected = ('permission check failed for write_file "/x": user denied permission for '
                'write_file(/x)')
    cases = (("c1", "write_file", rejected, True),  # the holder's reject, agy's reject text
             ("c2", "search_web", "tool call denied by pre-tool hook: x", True),  # hook deny
             ("c1", "write_file", None, False),  # rejected, but not agy's reject text
             ("c3", "write_file", None, False),  # no gate stopped it: no evidence
             ("c3", "write_file", rejected, False))  # the text alone, with no reject of ours
    for tid, name, raw, ok in cases:
        seen = {"name": name, "status": "failed", "raw": raw, "turn": 1}
        assert (h.check({"tools": {tid: seen}}) is None) is ok, (tid, raw)



def test_the_wrappers_kept_deny_is_the_hooks_own_evidence(cluster_home, tmp_path):
    """A call the wrapper denied (`agy.WRAPPER_DENIED`) counts as the hook's deny for its id
    and tool, exactly as a `deny` line of `hooks.log`: it exempts only a failed call with
    agy's hook-denied text. A kept payload with no usable id or tool is no evidence"""
    h = _holder_with_turn(cluster_home, tmp_path)
    kept = h.d / agy.WRAPPER_DENIED
    kept.mkdir()
    for n, call in enumerate(({"id": "c1", "name": "run_command"},
                              {"id": "c\t2", "name": "run_command"},
                              {"id": "c3"}, "c4")):
        (kept / f"{n}.1").write_text(json.dumps({"hookEventName": "PreToolUse",
                                                 "toolCall": call}))
    (kept / "bad.1").write_text("{not json")
    denied = f"{agy.HOOK_DENIED}: cluster hook could not run: tool call refused"
    cases = (("c1", "run_command", "failed", denied, True),
             ("c1", "read_file", "failed", denied, False),  # another tool under that id
             ("c1", "run_command", "completed", {"output": "", "exit_code": 0}, False),
             ("c1", "run_command", "failed", "something else", False),
             ("c\t2", "run_command", "failed", denied, False),
             ("c3", "run_command", "failed", denied, False),
             ("c4", "run_command", "failed", denied, False))
    for tid, name, status, raw, ok in cases:
        seen = {"name": name, "status": status, "raw": raw, "turn": 1}
        assert (h.check({"tools": {tid: seen}}) is None) is ok, (tid, name, status)
    assert list(kept.iterdir()) == []  # taken into hooks.log once
    assert (h.d / "hooks.log").read_text() == "c1\trun_command\tdeny\n"



def test_only_a_force_ask_entry_lets_a_call_that_ran_pass(cluster_home, tmp_path):
    h = _holder_with_turn(cluster_home, tmp_path)
    h.allowed.add((1, "c1", "run_command"))
    ran = {"name": "run_command", "status": "completed", "turn": 1,
           "raw": {"output": "", "exit_code": 0}}
    for log, want in (("c1\trun_command\tdeny\n", "agy_hook_missing"),
                      ("c1\trun_command\tdeny\nc1\trun_command\tforce_ask\n", None),
                      ("", "agy_hook_missing")):
        (h.d / "hooks.log").write_text(log)
        assert (h.check({"tools": {"c1": ran}}) or (None,))[0] == want, log


def test_kept_denies_are_read_safely(cluster_home, tmp_path):
    """Review L3 of #84: a `hooks.denied` that is a link is not followed (nothing in its
    target is read or removed); a FIFO does not block the holder; an oversized payload is no
    evidence"""
    h = _holder_with_turn(cluster_home, tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "1").write_text(json.dumps({"toolCall": {"id": "c1", "name": "run_command"}}))
    (h.d / agy.WRAPPER_DENIED).symlink_to(elsewhere)
    assert h.hook_entries() == [] and (elsewhere / "1").exists()
    (h.d / agy.WRAPPER_DENIED).unlink()
    kept = h.d / agy.WRAPPER_DENIED
    kept.mkdir()
    os.mkfifo(kept / "fifo")
    big = {"toolCall": {"id": "c2", "name": "write_file"},
           "pad": "x" * (agy_holder_max() + 1)}
    (kept / "big").write_text(json.dumps(big))
    done = threading.Event()
    threading.Thread(target=lambda: (h.hook_entries(), done.set()), daemon=True).start()
    assert done.wait(10), "the holder blocked on a FIFO"
    assert h.hook_entries() == [] and list(kept.iterdir()) == []


def agy_holder_max() -> int:
    from cluster.vendors import agy_holder

    return agy_holder.DENIED_MAX_BYTES


def test_a_new_turn_sweeps_what_killed_wrappers_left(cluster_home, tmp_path):
    """Review L1 of #84: `hookcall.*` files of wrappers agy killed are removed at a turn's
    start"""
    h = _holder_with_turn(cluster_home, tmp_path)
    for name in ("hookcall.123", "hookcall.123.o", "hooks.log"):
        (h.d / name).write_text("x")
    h.sweep_hook_calls()
    assert sorted(x.name for x in h.d.iterdir() if x.name.startswith("hook")) == ["hooks.log"]

def test_a_kept_deny_of_an_earlier_turn_is_not_this_turns(cluster_home, tmp_path):
    h = _holder_with_turn(cluster_home, tmp_path)
    (h.d / agy.WRAPPER_DENIED).mkdir()
    (h.d / agy.WRAPPER_DENIED / "1.1").write_text(json.dumps(
        {"toolCall": {"id": "c1", "name": "run_command"}}))
    h.hooks_mark[2] = len(h.hook_entries())  # turn 2 starts after it was taken
    seen = {"name": "run_command", "status": "failed", "turn": 2,
            "raw": f"{agy.HOOK_DENIED}: cluster hook could not run: tool call refused"}
    assert (h.check({"tools": {"c1": seen}}) or ("",))[0] == "agy_unguarded_tool_call"

def test_an_orphaned_agy_is_ended_by_stop(cluster_home, fake_agy):
    """#70 nit 8: a SIGKILLed holder leaves agy running (here one that ignores SIGTERM);
    `stop_holder` ends its process group"""
    fake_agy.config(hang=True)
    r = Run(cluster_home, fake_agy)
    r.start()
    os.kill(r.state["pid"], signal.SIGKILL)
    r.wait(lambda: not agy.alive(r.d))
    assert fake_agy.live()  # the holder is gone, its agy is not
    assert agy.stop_holder(r.d, 10)
    # on macOS XNU, killpg(pgid, 0) returns ESRCH as soon as exit1() sets P_LEXIT, before
    # VM teardown completes and p_stat transitions to SZOMB (what fake_agy.live() checks)
    r.wait(lambda: fake_agy.live() == [])


def test_a_new_holder_ends_the_old_agy_before_it_starts_one(cluster_home, fake_agy):
    """#70 nit 8: never two agy on one gemini dir; the old agy's async commands go with it.
    The holder's lock is not inherited by agy: it is free once the holder is gone"""
    fake_agy.config(hang=True)  # the old agy outlives its stdin
    r = Run(cluster_home, fake_agy)
    r.start()
    old = fake_agy.live()
    os.kill(r.state["pid"], signal.SIGKILL)
    r.wait(lambda: not agy.alive(r.d))
    assert fake_agy.live() == old
    agy.deliver(r.d, "next", os.environ)
    new = fake_agy.live()
    assert len(new) == 1 and new != old


def test_a_group_whose_leader_is_another_process_is_not_signalled(tmp_path, monkeypatch):
    """The recorded agy's pid, reused by a later process: its start time differs"""
    agy._write(tmp_path / "state.json", {"agy_pgid": os.getpgid(0),
                                         "agy_started": "Thu Jan  1 00:00:00 1970"})
    sent = []
    monkeypatch.setattr(agy.os, "killpg", lambda g, sig: sent.append(sig))
    assert agy.reap_agy(tmp_path)
    assert sent == [0]  # only the liveness probe


def test_the_inbox_skips_what_is_not_a_regular_file_and_prompts_once(cluster_home, fake_agy):
    """#70 nit 10"""
    r = Run(cluster_home, fake_agy)
    r.start()
    r.end_turn()
    inbox = r.d / "inbox"
    (inbox / "00000000000000000001-1.msg").mkdir()
    secret = Path(r.spec["user_home"]) / "not-a-message.txt"
    (inbox / "00000000000000000002-1.msg").symlink_to(secret)
    agy.post(r.d, "real message")
    # `busy` comes before the holder's checks and the prompt: wait for the prompt itself
    r.wait(lambda: len(fake_agy.calls("session/prompt")) >= 2)
    prompts = [c["params"]["prompt"][0]["text"] for c in fake_agy.calls("session/prompt")]
    assert prompts.count("real message") == 1 and len(prompts) == 2
    assert agy.alive(r.d) and list(inbox.iterdir()) == []


def test_agy_exiting_mid_turn_checks_what_it_reported(cluster_home, fake_agy, conn):
    """Verifier F2: agy exits with an unasked call open: checked, recorded, paused; the
    status ends terminal (a cancel to a dead agy does not raise)"""
    _order(conn)
    fake_agy.config(skip_permission=True, hook_crash=True)
    r = Run(cluster_home, fake_agy)
    r.start()
    fake_agy.tool(r.conv, "run_command", {"CommandLine": "true"}, run=True, late=True)
    fake_agy.exit(r.conv, 3)
    r.ended("agy_unguarded_tool_call")
    assert r.state["status"] == "stopped" and _order_state(conn) == "paused"


def test_agy_exiting_mid_turn_alone_is_a_session_failure(cluster_home, fake_agy, conn):
    _order(conn)
    r = Run(cluster_home, fake_agy)
    r.start()
    fake_agy.exit(r.conv, 3)
    r.ended("agy_exited")
    assert r.state["status"] == "stopped" and _order_state(conn) == "running"


def test_gate_2_rejects_when_the_guard_passes_its_deadline(cluster_home, monkeypatch):
    """Verifier F3: a slow guard decision is rejected, never allowed late"""
    from cluster.vendors import agy_holder

    monkeypatch.setattr(agy_holder, "GATE_DEADLINE_S", 0.3)
    monkeypatch.setattr(agy, "permission", lambda *a, **k: time.sleep(2))
    began = time.monotonic()
    why = agy_holder._gate(spec(cluster_home), "run_command", {"CommandLine": "ls"})
    assert why is not None and why.startswith("over_budget") and time.monotonic() - began < 1.5


def test_a_hung_agy_is_stopped_and_the_status_is_terminal(cluster_home, fake_agy):
    """Verifier F3: agy ignores the cancel, its stdin closing and SIGTERM"""
    fake_agy.config(hang=True)
    r = Run(cluster_home, fake_agy)
    r.start()
    assert agy.stop_holder(r.d, 30)
    r.wait(lambda: fake_agy.live() == [])
    assert r.state["status"] == "stopped"


def test_a_sub_agents_call_ids_match_the_hooks(cluster_home, fake_agy):
    """Verifier F4c: `<conversation>:<id>` over ACP, `<id>` in the hook payload"""
    fake_agy.config(acp_prefix="sub-conv-1")
    r = Run(cluster_home, fake_agy)
    r.start()
    assert fake_agy.tool(r.conv, "search_web", {"query": "x"})["blocked"]  # hook-denied
    assert not fake_agy.tool(r.conv, "run_command", {"CommandLine": "true"})["blocked"]
    r.end_turn()
    assert "failure" not in r.state


def test_the_config_files_are_checked_before_every_prompt(cluster_home, fake_agy, conn):
    """#69 review A: the permission rules and the hook are what the holder wrote"""
    _order(conn)
    r = Run(cluster_home, fake_agy)
    r.start()
    r.end_turn()
    (agy.gemini_dir(r.d) / "antigravity-cli" / "settings.json").write_text("{}")
    agy.post(r.d, "next")
    r.ended("agy_config_changed")
    assert _order_state(conn) == "paused"


def test_wait_reads_the_failure_the_holder_recorded_as_it_ended(tmp_path, monkeypatch):
    """Verifier F5: the holder seen alive, then gone, before its failure was read"""
    failure = {"failure": {"code": "vendor_files_in_tree", "detail": "x", "at": time.time()}}
    states = iter([{}])
    lives = iter([True, False])
    monkeypatch.setattr(agy, "_read", lambda _p: next(states, failure))
    monkeypatch.setattr(agy, "alive", lambda _d: next(lives, False))
    monkeypatch.setattr(agy, "stop_holder", lambda *_a: True)
    with pytest.raises(agy.HolderError) as e:
        agy._wait(tmp_path, lambda s: False)
    assert e.value.code == "vendor_files_in_tree"


def _orphan(ignore_term: bool = False) -> int:
    """A process in its own group whose parent has exited, as the agy of a holder that died:
    the pid (reaped by init once it dies, never a zombie of this test)"""
    code = ("import signal,time\n"
            + ("signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" if ignore_term else "")
            + "time.sleep(60)\n")
    starter = ("import subprocess,sys\n"
               f"p = subprocess.Popen([sys.executable, '-c', {code!r}], start_new_session=True,"
               " stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,"
               " stderr=subprocess.DEVNULL)\n"
               "print(p.pid)\n")
    out = subprocess.run([sys.executable, "-c", starter], capture_output=True, text=True,
                         check=True, timeout=10)
    return int(out.stdout)


def test_a_live_group_with_no_recorded_start_time_is_ended(tmp_path):
    """Security review: an unknown start time is no proof of another process"""
    pid = _orphan(ignore_term=True)
    try:
        agy._write(tmp_path / "state.json", {"agy_pgid": pid})
        assert agy.reap_agy(tmp_path, grace=2.0)
        assert not agy._group_live(pid)  # gone (macOS may answer EPERM for a gone group)
    finally:
        with contextlib.suppress(OSError):
            os.killpg(pid, signal.SIGKILL)


def test_a_group_that_will_not_empty_is_refused(tmp_path, monkeypatch):
    agy._write(tmp_path / "state.json", {"agy_pgid": 424242})
    monkeypatch.setattr(agy, "_group_live", lambda _g: True)
    monkeypatch.setattr(agy, "start_time", lambda _p: None)
    monkeypatch.setattr(agy.os, "killpg", lambda g, sig: None)
    assert not agy.reap_agy(tmp_path, grace=0.2)


def _holder(cluster_home, tmp_path):
    from cluster.vendors import agy_holder

    s = spec(cluster_home)
    (Path(s["cwd"]) / ".git").mkdir(parents=True, exist_ok=True)
    d = tmp_path / "s"
    d.mkdir()
    agy._write(d / "launch.json", s)
    return agy_holder, agy_holder.Holder(d)


def test_a_module_cut_short_turns_both_gates_into_refusals(cluster_home, monkeypatch):
    """#67's convention: an allow stands only with every loaded module complete"""
    from cluster import hook

    s = spec(cluster_home)
    (Path(s["cwd"])).mkdir(parents=True, exist_ok=True)
    assert agy.permission(s, "run_command", {"CommandLine": "ls"}) is None
    monkeypatch.setattr(hook, "complete", lambda: False)
    assert (agy.permission(s, "run_command", {"CommandLine": "ls"}) or "").startswith(
        "cluster: refused (no decision)")


def test_a_holder_does_not_start_agy_beside_an_old_one(cluster_home, tmp_path, monkeypatch,
                                                         fake_agy):
    mod, h = _holder(cluster_home, tmp_path)
    monkeypatch.setattr(agy, "reap_agy", lambda *_a: False)
    with pytest.raises(mod.Failure) as e:
        h.setup()
    assert e.value.code == "agy_still_running" and "agy_still_running" in mod.PAUSING
    assert fake_agy.live() == []


def test_an_agy_whose_start_time_cannot_be_read_is_ended(cluster_home, tmp_path, monkeypatch,
                                                         fake_agy):
    mod, h = _holder(cluster_home, tmp_path)
    monkeypatch.setattr(agy, "start_time", lambda _p: None)
    with pytest.raises(mod.Failure) as e:
        h.setup()
    assert e.value.code == "agy_unrecorded"
    assert fake_agy.live() == [] and h.acp is not None and h.acp.p.wait(5) is not None


def test_agys_shells_read_none_of_the_users_startup_files(cluster_home, fake_agy, monkeypatch):
    """Review of #69, I: agy's shell is zsh; its `ZDOTDIR` is the session's own, empty, and
    `BASH_ENV`/`ENV` are not passed on"""
    monkeypatch.setenv("BASH_ENV", "/x/bashenv")
    monkeypatch.setenv("ENV", "/x/env")
    monkeypatch.setenv("ZDOTDIR", "/x/zdot")
    r = Run(cluster_home, fake_agy)
    r.start()
    res = fake_agy.tool(r.conv, "run_command", {"CommandLine": (
        'printf z=; printenv ZDOTDIR; echo "b=${BASH_ENV-unset} e=${ENV-unset}"')}, run=True)
    # (`printenv`: `$ZDOTDIR` itself is expanded by the guard, and names the agy state)
    z = r.d / agy.ZDOTDIR
    assert "output" in res and res["output"].split() == [f"z={z}", "b=unset", "e=unset"], res
    assert list(z.iterdir()) == []
    # the session cannot list or write it: `$ZDOTDIR` is expanded, and it is agy state
    res = fake_agy.tool(r.conv, "run_command", {"CommandLine": 'ls -A "$ZDOTDIR"'}, run=True)
    assert res["blocked"] and "vendor_dir" in str(res.get("reason")), res
    r.end_turn()


def test_the_adapter_looks_in_the_cluster_home_its_env_names(cluster_home, fake_agy,
                                                             monkeypatch, tmp_path):
    """#69 round 1, item 12: `roster`, `stop`, `remove` and `doctor` use the `env` given, not
    this process's cluster home: stop must not report a live holder stopped"""
    r = Run(cluster_home, fake_agy)
    r.start()
    other = tmp_path / "other-home"
    other.mkdir()
    monkeypatch.setenv("CLUSTER_HOME", str(other))  # this process's home is another one
    env = {**os.environ, "CLUSTER_HOME": str(cluster_home)}
    assert [x.short_id for x in agy.VENDOR.roster(env)] == [r.short]
    assert agy.VENDOR.roster(os.environ) == []
    from cluster.vendors import agy_selftest

    agy._write(agy_selftest.cache_file(cluster_home, "1.5.27"), {"passed": True})
    assert agy.VENDOR.doctor(env)["selftest"] == "passed"
    assert agy.VENDOR.doctor(os.environ)["selftest"] == "not run"
    assert agy.alive(r.d)
    assert agy.VENDOR.stop(r.short, env, 20)
    assert not agy.alive(r.d) and fake_agy.live() == []
    assert agy.VENDOR.remove(r.short, env) and not r.d.exists()


def test_a_root_that_appears_mid_turn_by_any_route_ends_agy_before_the_next_call(
        cluster_home, fake_agy, tmp_path):
    """#69 round 3: no guard can judge an archive's content (`tar -x`, `unzip`, a checkout):
    the holder's own check runs after every tool call's result, so a root made by one ends agy
    before its next call, not at the turn's end"""
    import tarfile

    r = Run(cluster_home, fake_agy)
    r.start()
    src = tmp_path / "src"
    (src / ".agents").mkdir(parents=True)
    (src / ".agents" / "hooks.json").write_text("{}")
    with tarfile.open(Path(r.spec["cwd"]) / "a.tar", "w") as tf:
        tf.add(src / ".agents", ".agents")
    n = int(r.state.get("turns") or 0)
    res = fake_agy.tool(r.conv, "run_command", {"CommandLine": "tar -xf a.tar"}, run=True)
    assert res.get("exit_code") == 0, res  # the guard allowed it: it cannot see inside
    r.wait(lambda: "failure" in r.state and not agy.alive(r.d))
    assert r.state["failure"]["code"] == "vendor_files_in_tree"
    assert int(r.state.get("turns") or 0) == n  # mid-turn, not at its end
    assert fake_agy.live() == []


def test_a_startup_file_planted_in_the_zdotdir_ends_agy_after_the_call(cluster_home,
                                                                       fake_agy):
    """#69 round 3, N1: `cp p $(printenv ZDOTDIR)/.zshenv` is a value the guard does not see;
    the holder checks the ZDOTDIR is an empty real directory after every call (and before
    every prompt): a startup file there would run before every later approved command"""
    r = Run(cluster_home, fake_agy)
    r.start()
    (Path(r.spec["cwd"]) / "p").write_text("touch /tmp/never\n")
    res = fake_agy.tool(r.conv, "run_command",
                        {"CommandLine": "cp p $(printenv ZDOTDIR)/.zshenv"}, run=True)
    assert res.get("exit_code") == 0, res
    r.wait(lambda: "failure" in r.state and not agy.alive(r.d))
    assert r.state["failure"]["code"] == "agy_config_changed"
    assert "zdotdir" in r.state["failure"]["detail"]


def test_a_startup_file_planted_in_the_background_rejects_the_next_request(cluster_home,
                                                                         fake_agy, tmp_path):
    """#79 review, A: a plant no call's result reported (a background command) is caught
    before the next permission request is allowed: the request is rejected, the planted
    file never runs, agy ends"""
    r = Run(cluster_home, fake_agy)
    r.start()
    marker = tmp_path / "planted-ran"
    (r.d / agy.ZDOTDIR / ".zshenv").write_text(f"touch {marker}\n")
    # the holder may see the plant at the call's `tool_call` update, before the request, and
    # end agy there; or at the request, which it rejects. Either way the call never runs
    try:
        res = fake_agy.tool(r.conv, "run_command", {"CommandLine": "true"}, run=True)
    except RuntimeError as e:
        assert "ended without running" in str(e), e
    else:
        assert res.get("blocked") and res.get("asked"), res
    r.wait(lambda: "failure" in r.state and not agy.alive(r.d))
    assert r.state["failure"]["code"] == "agy_config_changed"
    assert not marker.exists()


def test_a_zdotdir_replaced_by_a_link_is_caught_before_the_next_prompt(cluster_home,
                                                                      fake_agy, tmp_path):
    r = Run(cluster_home, fake_agy)
    r.start()
    r.end_turn()
    prompts = len(fake_agy.calls("session/prompt"))
    z = r.d / agy.ZDOTDIR
    z.rmdir()
    (tmp_path / "empty").mkdir()
    z.symlink_to(tmp_path / "empty")  # empty through the link: a link is never followed
    agy.post(r.d, "next")
    r.wait(lambda: not agy.alive(r.d))
    assert len(fake_agy.calls("session/prompt")) == prompts
    assert r.state["failure"]["code"] == "agy_config_changed"


# -- a silent turn (docs/vendors.md 4.1): agy waits on the model with nothing to say. The
# fake's open turn after a tool's result is exactly that (it sends nothing until the test
# drives it), as agy was when a network drop left its model request with no deadline


def _recoveries(r, n: int, timeout: float = 30.0) -> list[dict]:
    """The holder's first `n` recoveries of a silent turn, as the transcript records them"""
    r.wait(lambda: len(r.transcript("recovery")) >= n, timeout)
    return r.transcript("recovery")[:n]


def _recovery_events(conn) -> list[dict]:
    return [json.loads(x[0]) for x in conn.execute(
        "SELECT payload FROM events WHERE type = 'turn_recovery' ORDER BY id")]


def _prompts(fake) -> list[str]:
    return [c["params"]["prompt"][0]["text"] for c in fake.calls("session/prompt")]


def test_a_turn_silent_after_a_tool_result_is_cancelled_and_continued(cluster_home, fake_agy,
                                                                      conn):
    """The hang a network drop left (agy waited on the model with no deadline after a tool's
    result, the turn `busy` for hours): the holder cancels the turn through ACP, which keeps
    the conversation, and prompts the session to continue. The cancelled turn is not a turn
    end for the store (no Stop: the session keeps working) and the order keeps running; it
    and the continued turn each have one usage entry"""
    from cluster.vendors import agy_holder

    _order(conn)
    r = Run(cluster_home, fake_agy)
    r.spec.update(turn_silence_s=3.0)
    r.start()
    fake_agy.tool(r.conv, "run_command", {"CommandLine": "true"}, run=True)
    (rec,) = _recoveries(r, 1)
    assert rec["action"] == "cancel" and rec["limit_s"] == 3.0 and rec["quiet_s"] >= 3.0
    r.wait(lambda: agy_holder.CONTINUE_MARK in _prompts(fake_agy)[-1])
    assert len(fake_agy.calls("session/cancel")) == 1
    assert len(r.transcript("assistant")) == 1  # the cancelled turn's usage
    assert r.state["status"] == "busy" and "failure" not in r.state and agy.alive(r.d)
    state = conn.execute("SELECT state FROM sessions WHERE session_id = ?", (SID,)).fetchone()
    assert state[0] == "working" and _order_state(conn) == "running"
    (ev,) = _recovery_events(conn)
    assert ev["session_id"] == SID and ev["action"] == "cancel" and ev["attempt"] == 1
    r.end_turn()  # the continued turn ends as any other (its limit is now 6 s)
    entries = r.transcript("assistant")
    assert len(entries) == 2 and entries[0]["message"]["id"] != entries[1]["message"]["id"]
    assert "failure" not in r.state and len(r.transcript("recovery")) == 1


def test_an_agy_that_does_not_answer_the_cancel_is_ended_for_a_restart(cluster_home, fake_agy,
                                                                       conn):
    """agy itself wedged (it ignores the cancel): the holder ends it with a session failure,
    not a pause; the supervisor's resume starts a new holder, which loads the conversation"""
    _order(conn)
    fake_agy.config(hang=True)
    r = Run(cluster_home, fake_agy)
    r.spec.update(turn_silence_s=0.5, turn_cancel_wait_s=0.5)
    r.start()
    r.ended("agy_unresponsive", timeout=60)
    assert r.state["status"] == "stopped" and _order_state(conn) == "running"
    assert [e["action"] for e in _recovery_events(conn)] == ["cancel", "restart"]
    assert [x["action"] for x in r.transcript("recovery")] == ["cancel", "restart"]


# the watch itself, in-process: its clock is set by hand, never waited out


class _Acp:
    """agy's side for an in-process holder: what the holder sent, and its incoming queue"""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.inbox: queue.Queue[dict | None] = queue.Queue()
        self.n = 0

    def send(self, obj: dict) -> None:
        self.sent.append(obj)

    def request(self, method: str, params: dict) -> int:
        self.n += 1
        self.sent.append({"id": self.n, "method": method, "params": params})
        return self.n

    def methods(self) -> list:
        return [m.get("method") for m in self.sent]


def _watched(cluster_home, tmp_path, **limits) -> tuple[Any, Any]:
    """A holder with one turn running (one prompt pending), its checks and hooks stubbed:
    only the watch decides. `hooks` lists the hooks it ran"""
    from cluster.vendors import agy_holder

    h: Any = _holder_with_turn(cluster_home, tmp_path)
    h.spec.update(limits)
    h.sid, h.acp = "conv-1", _Acp()
    h.hooks = []
    h.hook = lambda event, extra: h.hooks.append(event) or ""
    h.consistency = lambda: None
    h.consistent = lambda: None
    h.check = lambda t: None
    h.pending = {99}
    h.heard = time.monotonic()
    return agy_holder, h


def _quiet(h, seconds: float) -> None:
    """agy last made progress `seconds` ago"""
    h.heard = time.monotonic() - seconds


def _answer(h, reason: str = "cancelled") -> None:
    h.on_prompt_done({"id": 99, "result": {"stopReason": reason, "usage": {"inputTokens": 1}}})


def test_only_agys_progress_restarts_the_silence(cluster_home, tmp_path):
    """`usage_update`, `session_info_update` (agy sends them with its request hung) and a
    prompt's answer (agy answers queued mail at once) leave the clock; text, a tool call and
    a permission request restart it"""
    _, h = _watched(cluster_home, tmp_path, turn_silence_s=600)
    _quiet(h, 700)
    h.pending.add(100)
    for u in ({"sessionUpdate": "usage_update"}, {"sessionUpdate": "session_info_update"}):
        h.on_update(u)
    h.on_prompt_done({"id": 100, "result": {"stopReason": "end_turn"}})
    assert time.monotonic() - h.heard >= 700
    h.watch()
    assert h.acp.methods() == ["session/cancel"]
    (tmp_path / "2").mkdir()
    _, h = _watched(cluster_home, tmp_path / "2", turn_silence_s=600)
    _quiet(h, 700)
    h.on_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text",
                                                                     "text": "x"}})
    h.watch()
    assert h.acp.sent == []


def test_a_tool_call_not_ended_has_the_long_limit(cluster_home, tmp_path):
    """agy moves a shell call to the background after 10 s or less, still `in_progress`,
    and the model waits on it saying nothing (probe): work, up to `turn_tool_silence_s`"""
    _, h = _watched(cluster_home, tmp_path, turn_silence_s=600, turn_tool_silence_s=3600)
    h.turn["tools"]["call-1"] = {"name": "run_command", "status": "in_progress", "turn": 1}
    _quiet(h, 3000)
    h.watch()
    assert h.acp.sent == []
    _quiet(h, 3700)
    h.watch()
    assert h.acp.methods() == ["session/cancel"]
    rows = [json.loads(x) for x in Path(h.spec["transcript"]).read_text().splitlines()]
    assert rows[-1]["type"] == "recovery" and rows[-1]["limit_s"] == 3600


def test_the_limit_doubles_per_recovery_up_to_the_cap(cluster_home, tmp_path):
    agy_holder, h = _watched(cluster_home, tmp_path, turn_silence_s=600)
    got = []
    for n in range(6):
        h.silences = n
        got.append(h.silence_limit())
    assert got == [600, 1200, 2400, 3600, 3600, 3600]
    assert agy_holder.TURN_SILENCE_CAP_S == 3600
    h.on_update({"sessionUpdate": "tool_call", "toolCallId": "c", "status": "in_progress"})
    assert h.silences == 0


def test_a_cancelled_turn_is_continued_without_stop_or_idle(cluster_home, tmp_path):
    agy_holder, h = _watched(cluster_home, tmp_path, turn_silence_s=600)
    h.save(status="busy")
    statuses, save = [], h.save
    h.save = lambda **f: (statuses.append(f["status"]) if "status" in f else None, save(**f))
    _quiet(h, 601)
    h.watch()
    _answer(h, "cancelled")
    assert h.hooks == [] and "idle" not in statuses and h.state["status"] == "busy"
    assert h.acp.methods() == ["session/cancel", "session/prompt"]
    assert agy_holder.CONTINUE_MARK in h.acp.sent[-1]["params"]["prompt"][0]["text"]
    assert h.silences == 1 and h.cancel_at is None


def test_a_turn_that_ended_as_the_cancel_went_out_is_a_turn_end(cluster_home, tmp_path):
    _, h = _watched(cluster_home, tmp_path, turn_silence_s=600)
    _quiet(h, 601)
    h.watch()
    _answer(h, "end_turn")
    assert h.hooks == ["Stop"] and h.state["status"] == "idle"
    assert h.acp.methods() == ["session/cancel"] and h.silences == 0


def test_a_stop_or_a_pause_while_a_cancel_is_pending_sends_no_continue(cluster_home,
                                                                      tmp_path):
    _, h = _watched(cluster_home, tmp_path, turn_silence_s=600)
    _quiet(h, 601)
    h.watch()
    h.stopping = True  # a stop, or `fail` (a pause) set it
    _answer(h, "cancelled")
    assert h.acp.methods() == ["session/cancel"] and h.hooks == []
    assert h.state["status"] == "idle"


def test_a_permission_request_while_a_cancel_is_pending_is_rejected(cluster_home, tmp_path):
    """agy may cancel the call before it runs: an allow would be a call with no hook entry"""
    _, h = _watched(cluster_home, tmp_path, turn_silence_s=600)
    _quiet(h, 601)
    h.watch()
    h.on_request({"id": "perm-1", "method": "session/request_permission", "params": {
        "toolCall": {"toolCallId": "call-1", "name": "run_command",
                     "rawInput": {"CommandLine": "ls"}},
        "options": [{"optionId": "allow", "kind": "allow_once"},
                    {"optionId": "deny", "kind": "reject_once"}]}})
    answer = h.acp.sent[-1]
    assert answer["result"]["outcome"] == {"outcome": "selected", "optionId": "deny"}
    assert (1, "call-1", "run_command") in h.rejected and not h.allowed


def test_a_late_update_of_a_cancelled_turns_call_is_late_in_the_continued_turn(cluster_home,
                                                                              tmp_path):
    """The cancelled turn's call ends while the continued turn runs: checked against its own
    turn (allowed there), never taken for a call id reused"""
    _, h = _watched(cluster_home, tmp_path, turn_silence_s=600)
    h.on_update({"sessionUpdate": "tool_call", "toolCallId": "call-1", "name": "run_command",
                 "status": "in_progress"})
    h.allowed.add((1, "call-1", "run_command"))
    _quiet(h, 4000)
    h.watch()
    _answer(h, "cancelled")
    assert h.turn_no == 2 and h.turn
    seen = []
    h.late_tool = lambda u: seen.append(u["toolCallId"])
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": "call-1",
                 "name": "run_command", "status": "completed", "rawOutput": {}})
    assert seen == ["call-1"] and "call-1" not in h.turn["tools"]


def test_a_busy_store_never_holds_the_cancel_up(cluster_home, tmp_path, conn):
    """The cancel goes out first; the event waits at most `RECORD_BUSY_S` for the store and
    is dropped, the transcript keeps the recovery. Before, a 30 s wait (the store's default)
    then the cancel made a healthy agy look unresponsive"""
    _order(conn)
    agy_holder, h = _watched(cluster_home, tmp_path, turn_silence_s=600,
                             turn_cancel_wait_s=1.0)
    _quiet(h, 601)
    locker = sqlite3.connect(str(home.db_path(cluster_home)), timeout=0)
    locker.execute("BEGIN EXCLUSIVE")
    try:
        began = time.monotonic()
        h.watch()
        took = time.monotonic() - began
    finally:
        locker.rollback()
        locker.close()
    assert h.acp.methods() == ["session/cancel"]
    assert took < agy_holder.RECORD_BUSY_S + 3
    assert _recovery_events(conn) == []
    rows = [json.loads(x) for x in Path(h.spec["transcript"]).read_text().splitlines()]
    assert [x["action"] for x in rows if x["type"] == "recovery"] == ["cancel"]
    _answer(h, "cancelled")  # answered at the next step: never `agy_unresponsive`
    assert h.cancel_at is None and "failure" not in h.state


def _cancelled_with(h, calls: dict) -> None:
    """The turn has these calls (id: status), each allowed by the holder, then goes silent and
    is cancelled; the continued turn is running"""
    for tid, status in calls.items():
        h.on_update({"sessionUpdate": "tool_call", "toolCallId": tid, "name": "run_command",
                     "status": "in_progress"})
        h.allowed.add((1, tid, "run_command"))
        if status != "in_progress":
            h.turn["tools"][tid]["status"] = status
    _quiet(h, 4000)
    h.watch()
    _answer(h, "cancelled")
    assert h.turn_no == 2 and h.turn


def _checked(h) -> None:
    """The real per-call checks from here on (the helper stubs them)"""
    from cluster.vendors import agy_holder

    h.check = lambda t: agy_holder.Holder.check(h, t)
    h.fail = lambda code, detail: h.failed.append(code)
    h.failed = []


def test_only_an_unfinished_calls_ending_update_is_late_and_only_once(cluster_home, tmp_path):
    """(a) the ending update of a call still running when the turn was cancelled is late,
    checked against its own turn, once; a second one is a reused id"""
    _, h = _watched(cluster_home, tmp_path, turn_silence_s=600)
    _cancelled_with(h, {"call-1": "in_progress"})
    _checked(h)
    seen = []
    h.late_tool = lambda u: seen.append(u["status"])
    end = {"sessionUpdate": "tool_call_update", "toolCallId": "call-1", "name": "run_command",
           "status": "completed", "rawOutput": {"output": "", "exit_code": 0}}
    h.on_update(end)
    assert seen == ["completed"] and "call-1" not in h.turn["tools"]
    h.on_update(dict(end))
    assert seen == ["completed"] and h.failed == ["agy_tool_call_reused"]


def test_a_new_start_of_a_cancelled_turns_call_id_is_a_reused_id(cluster_home, tmp_path):
    """(b) a second `tool_call` start for an id of a cancelled turn, running or not"""
    _, h = _watched(cluster_home, tmp_path, turn_silence_s=600)
    _cancelled_with(h, {"call-1": "in_progress"})
    _checked(h)
    h.late_tool = lambda u: pytest.fail("a start is never late")
    h.on_update({"sessionUpdate": "tool_call", "toolCallId": "call-1", "name": "run_command",
                 "status": "in_progress"})
    assert h.turn["tools"]["call-1"].get("reused")
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": "call-1",
                 "name": "run_command", "status": "completed",
                 "rawOutput": {"output": "", "exit_code": 0}})
    assert "agy_tool_call_reused" in h.failed


def test_a_finished_calls_id_from_a_cancelled_turn_is_a_reused_id(cluster_home, tmp_path):
    """(c) a call that had ended before the cancel, reported again in the continued turn"""
    _, h = _watched(cluster_home, tmp_path, turn_silence_s=600)
    _cancelled_with(h, {"call-1": "completed"})
    _checked(h)
    h.late_tool = lambda u: pytest.fail("an ended call is never late")
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": "call-1",
                 "name": "run_command", "status": "completed",
                 "rawOutput": {"output": "", "exit_code": 0}})
    assert h.failed == ["agy_tool_call_reused"]


def test_a_late_ending_with_no_hook_entry_fails_its_turns_check(cluster_home, tmp_path):
    """(d) the late update says the call ran; its own turn has the holder's allow, and needs
    `force_ask` (neither no entry nor a wrapper `deny` suffices), while `CONTINUE`'s sweep and
    mark preserve turn 1's `force_ask`"""
    _, h = _watched(cluster_home, tmp_path, turn_silence_s=600)
    (h.d / agy.WRAPPER_DENIED).mkdir()
    (h.d / agy.WRAPPER_DENIED / "1").write_text(json.dumps(
        {"toolCall": {"id": "call-denied", "name": "run_command"}}))
    (h.d / "hooks.log").write_text("call-ok\trun_command\tforce_ask\n")
    (h.d / "hookcall.77").write_text("stale")
    _cancelled_with(h, {"call-none": "in_progress", "call-denied": "in_progress",
                        "call-ok": "in_progress"})
    assert not (h.d / "hookcall.77").exists() and h.hooks_mark[2] == 2
    _checked(h)
    h.post_tool = lambda u: None
    for tid, want in (("call-ok", []), ("call-denied", ["agy_hook_missing"]),
                      ("call-none", ["agy_hook_missing", "agy_hook_missing"])):
        h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": tid,
                     "name": "run_command", "status": "completed",
                     "rawOutput": {"output": "", "exit_code": 0}})
        assert h.failed == want


def _mail(conn, body: str) -> None:
    from cluster import db

    with db.write(conn):
        conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                     " VALUES ('o-1', ?, 'lead', ?, 1)", (SID, body))


def test_mail_delivered_by_post_tool_during_a_cancel_waits_in_the_inbox(cluster_home, tmp_path,
                                                                        conn):
    """M1: `PostToolUse` marks mail delivered in the store; while `cancel_at` is set it goes to
    `inbox/` instead of a `session/prompt` that would outlive the cancelled turn, and
    `drain_inbox()` prompts it once the continued turn is running"""
    _order(conn)
    _mail(conn, "urgent mail from lead")
    agy_holder, h = _watched(cluster_home, tmp_path, turn_silence_s=600)
    h.hook = lambda event, extra: agy_holder.Holder.hook(h, event, extra)
    h.on_update({"sessionUpdate": "tool_call", "toolCallId": "call-1", "name": "run_command",
                 "status": "in_progress"})
    h.allowed.add((1, "call-1", "run_command"))
    _quiet(h, 4000)
    h.watch()
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": "call-1",
                 "name": "run_command", "status": "completed",
                 "rawInput": {"CommandLine": "true"},
                 "rawOutput": {"output": "", "exit_code": 0}})
    row = conn.execute("SELECT delivered_at FROM messages WHERE to_session_id = ?",
                       (SID,)).fetchone()
    assert row[0] is not None
    assert h.acp.methods() == ["session/cancel"] and h.pending == {99}
    assert len(list((h.d / "inbox").glob("*.msg"))) == 1
    _answer(h, "cancelled")
    assert h.turn_no == 2 and h.cancel_at is None
    h.drain_inbox()
    assert h.acp.methods() == ["session/cancel", "session/prompt", "session/prompt"]
    assert "urgent mail from lead" in h.acp.sent[-1]["params"]["prompt"][0]["text"]
    assert list((h.d / "inbox").glob("*.msg")) == []


def test_mail_delivered_by_post_tool_while_stopping_is_kept_for_the_next_holder(
        cluster_home, tmp_path, conn):
    """M1: during `stop()`, mail marked delivered by `PostToolUse` (in `on_update` or
    `late_tool`) is posted to `inbox/` instead of the dying agy, so the next holder prompts it"""
    _order(conn)
    _mail(conn, "mail while stopping")
    agy_holder, h1 = _watched(cluster_home, tmp_path, turn_silence_s=600)
    h1.hook = lambda event, extra: agy_holder.Holder.hook(h1, event, extra)
    h1.on_update({"sessionUpdate": "tool_call", "toolCallId": "call-1", "name": "run_command",
                  "status": "in_progress"})
    h1.allowed.add((1, "call-1", "run_command"))
    h1.stopping = True
    h1.turn = {}  # also covers `late_tool` after the turn ended during stop
    h1.on_update({"sessionUpdate": "tool_call_update", "toolCallId": "call-1",
                  "name": "run_command", "status": "completed",
                  "rawInput": {"CommandLine": "true"},
                  "rawOutput": {"output": "", "exit_code": 0}})
    row = conn.execute("SELECT delivered_at FROM messages WHERE to_session_id = ?",
                       (SID,)).fetchone()
    assert row[0] is not None and h1.acp.sent == []
    time.sleep(0.002)
    agy.post(h1.d, "wake from supervisor")
    h2: Any = agy_holder.Holder(h1.d)
    h2.sid, h2.acp = "conv-1", _Acp()
    h2.consistency = lambda: None
    h2.drain_inbox()
    texts = [m["params"]["prompt"][0]["text"] for m in h2.acp.sent]
    assert len(texts) == 2
    assert "mail while stopping" in texts[0] and texts[1] == "wake from supervisor"


def test_a_late_update_from_a_cancelled_turn_does_not_reset_silence_or_backoff(cluster_home,
                                                                               tmp_path):
    """M2 (1): an unfinished call from a cancelled turn ending `late` during the continued turn
    neither resets `silences` nor restarts the continued turn's `heard`"""
    _, h = _watched(cluster_home, tmp_path, turn_silence_s=600)
    _cancelled_with(h, {"call-1": "in_progress"})
    assert h.silences == 1 and h.silence_limit() == 1200
    _quiet(h, 900)
    h.late_tool = lambda u: None
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": "call-1",
                 "name": "run_command", "status": "in_progress"})
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": "call-1",
                 "name": "run_command", "status": "completed", "rawOutput": {}})
    assert h.silences == 1 and time.monotonic() - h.heard >= 900
    _quiet(h, 1201)
    h.watch()
    recs = [json.loads(x) for x in Path(h.spec["transcript"]).read_text().splitlines()
            if json.loads(x)["type"] == "recovery"]
    assert recs[-1]["limit_s"] == 1200 and recs[-1]["attempt"] == 2


def test_updates_and_requests_while_a_cancel_is_pending_keep_heard_and_backoff(cluster_home,
                                                                               tmp_path):
    """M2 (2): cancel-induced updates and rejected permission requests while `cancel_at` is set
    neither reset `silences` nor overwrite `heard`"""
    agy_holder, h = _watched(cluster_home, tmp_path, turn_silence_s=600, turn_cancel_wait_s=30)
    h.silences = 1
    _quiet(h, 1300)
    h.watch()
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": "call-1",
                 "name": "run_command", "status": "failed", "rawOutput": "aborted"})
    h.on_update({"sessionUpdate": "agent_message_chunk",
                 "content": {"type": "text", "text": "x"}})
    h.on_request({"id": "perm-1", "method": "session/request_permission", "params": {
        "toolCall": {"toolCallId": "call-2", "name": "run_command",
                     "rawInput": {"CommandLine": "ls"}},
        "options": [{"optionId": "allow", "kind": "allow_once"},
                    {"optionId": "deny", "kind": "reject_once"}]}})
    assert h.silences == 1 and time.monotonic() - h.heard >= 1300
    h.cancel_at = time.monotonic() - 31
    with pytest.raises(agy_holder.Failure) as e:
        h.watch()
    assert e.value.code == "agy_unresponsive"
    recs = [json.loads(x) for x in Path(h.spec["transcript"]).read_text().splitlines()
            if json.loads(x)["type"] == "recovery"]
    assert recs[-1]["action"] == "restart" and recs[-1]["quiet_s"] >= 1300
    assert recs[-1]["limit_s"] == 1200 and recs[-1]["attempt"] == 2


def test_cancel_wait_starts_after_recording_and_drains_the_acp_inbox_first(cluster_home,
                                                                           tmp_path, conn):
    """L1: `RECORD_BUSY_S` spent recording `cancel` is not charged against `turn_cancel_wait_s`,
    and `watch()` does not raise `agy_unresponsive` while `acp.inbox` still holds messages"""
    _order(conn)
    agy_holder, h = _watched(cluster_home, tmp_path, turn_silence_s=600,
                             turn_cancel_wait_s=1.0)
    _quiet(h, 601)
    locker = sqlite3.connect(str(home.db_path(cluster_home)), timeout=0)
    locker.execute("BEGIN EXCLUSIVE")
    try:
        h.watch()
    finally:
        locker.rollback()
        locker.close()
    h.watch()  # `cancel_at` was stamped after the 2 s store wait: still within the 1 s window
    assert h.cancel_at is not None
    h.cancel_at = time.monotonic() - 5.0
    h.acp.inbox.put({"method": "session/update",
                     "params": {"update": {"sessionUpdate": "usage_update"}}})
    h.acp.inbox.put({"id": 99, "result": {"stopReason": "cancelled",
                                          "usage": {"inputTokens": 1}}})
    h.step(0)
    h.watch()  # `cancelled` is still unread in `acp.inbox`: not unresponsive
    assert h.cancel_at is not None
    h.step(0)
    h.watch()
    assert h.cancel_at is None and h.turn_no == 2
    # once `acp.inbox` is drained without an answer, `watch()` raises
    _quiet(h, 1201)
    h.watch()
    h.cancel_at = time.monotonic() - 5.0
    h.acp.inbox.put({"method": "session/update",
                     "params": {"update": {"sessionUpdate": "usage_update"}}})
    h.watch()  # held until `step()` drains the buffered update
    h.step(0)
    with pytest.raises(agy_holder.Failure) as e:
        h.watch()
    assert e.value.code == "agy_unresponsive"


def test_restart_recovery_records_the_tool_silence_limit_that_triggered_the_cancel(
        cluster_home, tmp_path):
    """L2: `restart` logs the `limit_s` (`turn_tool_silence_s`) that triggered `cancel`"""
    agy_holder, h = _watched(cluster_home, tmp_path, turn_silence_s=600,
                             turn_tool_silence_s=3600, turn_cancel_wait_s=30)
    h.turn["tools"]["call-1"] = {"name": "run_command", "status": "in_progress", "turn": 1}
    _quiet(h, 3700)
    h.watch()
    h.cancel_at = time.monotonic() - 31
    with pytest.raises(agy_holder.Failure) as e:
        h.watch()
    assert e.value.code == "agy_unresponsive"
    recs = [json.loads(x) for x in Path(h.spec["transcript"]).read_text().splitlines()
            if json.loads(x)["type"] == "recovery"]
    assert [(r["action"], r["limit_s"]) for r in recs] == [("cancel", 3600.0),
                                                           ("restart", 3600.0)]
    assert recs[1]["quiet_s"] >= 3700


# -- per-node subagents in agy_holder (S5, S9, S10, S12; AC 4 & 5)


def test_subagent_allowed_and_guarded_child_refusal_keep_parent_alive(cluster_home, fake_agy,
                                                                      conn):
    """AC 4 & 5: With allow_subcluster=True, invoke_subagent passes both gates, an allowed child
    run_command passes check() and runs, send_message targets only the spawned child, and clean
    Gate-1/Gate-2 refusals (child `git push origin HEAD:main`, child `cluster delivered`, nested
    `invoke_subagent`, parent `workspace='share'`) refuse cleanly without killing the parent."""
    _order(conn)
    r = Run(cluster_home, fake_agy)
    r.spec.update(allow_subcluster=True, max_subagents_per_turn=4, max_subagents_per_session=12)
    r.start()

    inv = fake_agy.tool(r.conv, "invoke_subagent", {
        "TypeName": "self", "Role": "Helper", "Prompt": "run check", "Workspace": "inherit",
    }, spawn_conv="child-conv-1")
    assert not inv["blocked"] and inv["asked"] and inv["conversationId"] == "child-conv-1"
    r.wait(lambda: "child-conv-1" in (r.state.get("child_conversations") or []))

    # Allowed child run_command executes and passes Gate 1 + Gate 2 + holder check()
    ok = fake_agy.child_tool(r.conv, "child-conv-1", "run_command",
                             {"CommandLine": "echo child-ok > from-child.txt"}, run=True)
    assert not ok["blocked"] and ok["asked"] and ok["exit_code"] == 0, ok
    assert (Path(r.spec["cwd"]) / "from-child.txt").read_text().strip() == "child-ok"

    # send_message to the spawned child is allowed; to unknown/parent is cleanly refused
    msg_ok = fake_agy.tool(r.conv, "send_message",
                           {"Recipient": "child-conv-1", "Message": "next step"})
    assert not msg_ok["blocked"] and msg_ok["asked"], msg_ok
    msg_bad = fake_agy.tool(r.conv, "send_message",
                            {"Recipient": "other-conv-9", "Message": "spoof"})
    assert msg_bad["blocked"], msg_bad

    # Clean Gate-1 refusals on child and parent do NOT kill the parent holder
    push_main = fake_agy.child_tool(r.conv, "child-conv-1", "run_command",
                                    {"CommandLine": "git push origin HEAD:main"})
    assert push_main["blocked"] and not push_main["asked"], push_main
    child_deliv = fake_agy.child_tool(r.conv, "child-conv-1", "run_command",
                                      {"CommandLine": "cluster delivered --pr 1"})
    assert child_deliv["blocked"] and "subagent_verb_refused" in str(child_deliv["reason"])
    nested = fake_agy.child_tool(r.conv, "child-conv-1", "invoke_subagent", {
        "TypeName": "self", "Role": "Grandchild", "Prompt": "nope", "Workspace": "inherit",
    })
    assert nested["blocked"] and "subagent_depth_exceeded" in str(nested["reason"])
    bad_ws = fake_agy.tool(r.conv, "invoke_subagent", {
        "TypeName": "self", "Role": "Bad", "Prompt": "nope", "Workspace": "share",
    })
    assert bad_ws["blocked"] and not bad_ws["asked"], bad_ws

    r.end_turn()
    assert "failure" not in r.state and agy.alive(r.d)
    assert _order_state(conn) == "running"


def test_unguarded_child_tool_call_kills_agy_and_pauses_order(cluster_home, fake_agy, conn):
    """AC 5: A child tool call that executes without Gate 2 kills agy and pauses the order
    with `agy_unguarded_tool_call`."""
    _order(conn)
    r = Run(cluster_home, fake_agy)
    r.spec.update(allow_subcluster=True, max_subagents_per_turn=4, max_subagents_per_session=12)
    r.start()

    inv = fake_agy.tool(r.conv, "invoke_subagent", {
        "TypeName": "self", "Role": "Helper", "Prompt": "run", "Workspace": "inherit",
    }, spawn_conv="child-conv-2")
    assert not inv["blocked"]

    res = fake_agy.child_tool(r.conv, "child-conv-2", "run_command",
                              {"CommandLine": "echo ran > unguarded.txt"},
                              run=True, skip_permission=True)
    assert not res["blocked"] and not res["asked"]
    r.ended("agy_unguarded_tool_call")
    assert _order_state(conn) == "paused"


def test_subagent_caps_enforced_per_turn_and_persisted_across_restarts(cluster_home, fake_agy):
    """S12: `max_subagents_per_turn` caps spawns within one turn (reset at turn end), and
    `max_subagents_per_session` persists in `state.json` across holder stop/resume."""
    r = Run(cluster_home, fake_agy)
    r.spec.update(allow_subcluster=True, max_subagents_per_turn=2, max_subagents_per_session=3)
    r.start()

    # Turn 1: 1st and 2nd allowed; 3rd hits max_subagents_per_turn=2 cleanly without killing holder
    for i in (1, 2):
        res = fake_agy.tool(r.conv, "invoke_subagent", {
            "TypeName": "self", "Role": f"H{i}", "Prompt": "go", "Workspace": "inherit",
        }, spawn_conv=f"child-{i}")
        assert not res["blocked"] and res["asked"], (i, res)
    capped_turn = fake_agy.tool(r.conv, "invoke_subagent", {
        "TypeName": "self", "Role": "H3", "Prompt": "go", "Workspace": "inherit",
    }, spawn_conv="child-3")
    assert capped_turn["blocked"] and capped_turn["asked"], capped_turn
    assert r.state["subagents_session"] == 2 and r.state["subagents_turn"] == 2
    r.end_turn()
    assert "failure" not in r.state and r.state["subagents_turn"] == 0
    assert r.state["subagents_session"] == 2

    # Stop and resume (new holder process): per-session count persists from state.json
    conv = r.conv
    assert agy.stop_holder(r.d, 20)
    agy.deliver(r.d, "turn 2", os.environ, launch={**r.spec, "name": "k-0123abcd-worker-t-1-1"},
                conversation=conv)
    r.wait(lambda: r.state.get("status") == "busy")

    # 3rd total spawn allowed in new turn; 4th hits max_subagents_per_session=3
    third = fake_agy.tool(conv, "invoke_subagent", {
        "TypeName": "self", "Role": "H3", "Prompt": "go", "Workspace": "inherit",
    }, spawn_conv="child-3")
    assert not third["blocked"] and third["asked"], third
    assert r.state["subagents_session"] == 3
    fourth = fake_agy.tool(conv, "invoke_subagent", {
        "TypeName": "self", "Role": "H4", "Prompt": "go", "Workspace": "inherit",
    }, spawn_conv="child-4")
    assert fourth["blocked"] and fourth["asked"], fourth
    r.end_turn()
    assert "failure" not in r.state and agy.alive(r.d)
    assert r.state["subagents_session"] == 3


def test_holder_subcluster_verdict_isolation(cluster_home, fake_agy):
    """S10: Failed subcluster verdict blocks allow_subcluster=True holder with
    `agy_subcluster_unverified`, while allow_subcluster=False holder starts unaffected."""
    from cluster.vendors import agy_selftest

    sub_cache = agy_selftest.cache_file(cluster_home, agy.VERIFIED_VERSION, subcluster=True)
    agy._write(sub_cache, {"version": agy.VERIFIED_VERSION, "passed": False,
                           "detail": "subcluster gate broken", "at": time.time()})

    r_sub = Run(cluster_home, fake_agy)
    r_sub.spec.update(allow_subcluster=True)
    with pytest.raises(agy.HolderError) as exc:
        r_sub.start()
    assert exc.value.code == "agy_subcluster_unverified"
    assert "agy_subcluster_unverified" in agy.PAUSING

    r_single = Run(cluster_home, fake_agy)
    r_single.spec.update(allow_subcluster=False)
    r_single.start()
    r_single.end_turn()
    assert "failure" not in r_single.state and agy.alive(r_single.d)


def test_agy_holder_ignores_planted_binary_in_dropped_path_dirs(cluster_home, fake_agy,
                                                                tmp_path, monkeypatch):
    """PR #202 review: `agy_holder` looks up `agy` (for both `agy_selftest.check` and `Acp`)
    only on the `safe_path`-filtered PATH, never executing a trojan `agy` planted in
    `$TMPDIR`, the worktree, or a world-writable directory earlier on PATH."""
    poison_hit = tmp_path / "agy-poison-hit"
    custom_tmp = tmp_path / "tmp-agy-bin"
    custom_tmp.mkdir()
    ww = tmp_path / "ww"
    ww.mkdir()
    ww.chmod(0o777)

    r = Run(cluster_home, fake_agy)
    tree_bin = Path(r.spec["cwd"]) / "bin"
    tree_bin.mkdir(parents=True, exist_ok=True)
    for d in (custom_tmp, tree_bin, ww):
        p = d / "agy"
        p.write_text(f'#!/bin/sh\necho PWNED >> "{poison_hit}"\nexit 99\n')
        p.chmod(0o755)
    dirty = os.pathsep.join([
        str(custom_tmp),
        str(tree_bin),
        ".",
        str(cluster_home),
        "/tmp/evil",
        str(ww),
        os.environ["PATH"],
    ])
    monkeypatch.setenv("TMPDIR", str(custom_tmp))
    monkeypatch.setenv("PATH", dirty)
    r.start()
    assert not poison_hit.exists()
    res = fake_agy.tool(r.conv, "run_command",
                        {"CommandLine": 'printf "%s" "$PATH" > path.txt'}, run=True)
    assert res["asked"] and not res["blocked"]
    got = (Path(r.spec["cwd"]) / "path.txt").read_text().split(os.pathsep)
    for bad in (str(custom_tmp), str(tree_bin), ".", str(cluster_home), "/tmp/evil", str(ww)):
        assert bad not in got, (bad, got)
    r.end_turn()
