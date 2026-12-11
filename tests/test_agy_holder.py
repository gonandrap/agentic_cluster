"""agy sessions on `agy acp` (docs/vendors.md 4): the translation of agy's tools, the two
gates, and the holder black-box on the fake ACP `agy` (start, turns, a message mid-turn, stop
mid tool call, a killed holder, a crashing hook, a tool that ran unasked, an unknown tool, calls
that end after the turn, an agy that ignores a deny or a rejection)"""

import contextlib
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from cluster import guards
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
    ("manage_task", {"Action": "kill", "TaskId": "1"}, ("manage_task", {})),
])
def test_translate_known_tools(tool, args, want):
    assert agy.translate(tool, args) == want


@pytest.mark.parametrize("tool,args", [
    ("search_web", {"query": "x"}), ("read_url_content", {"Url": "x"}), ("browser", {}),
    ("run_command", {"CommandLine": "ls", "BypassSandbox": True}),
    ("run_command", {"CommandLine": "ls", "IsDaemon": True}),
    ("run_command", {"CommandLine": "ls", "Env": {"A": "1"}}),
    ("read_file", {"Path": "/a", "Follow": True}), ("manage_task", {"Action": "send_input"}),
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
    assert fake_agy.live() == []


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
    monkeypatch.setattr(agy, "permission", lambda *a: time.sleep(2))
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
