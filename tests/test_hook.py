"""Step 7: `cluster hook` as sessions run it (design 3.7): fail closed, verb records, bundle
steps before the final check, activity, touched paths, mailbox delivery, usage at Stop, the
latency budget, and an end-to-end run through the fake claude under `harness.compose()`"""

import io
import json
import os
import sqlite3
import statistics
import subprocess
import sys
import time
from pathlib import Path

import gitfix
import pytest
import rows
from fakes.fake_claude import FakeClaude

from cluster import db, guards, harness, hook
from cluster.cli import main as cli_main

CID, TID = "k-0000000a", "t-0000000b"
OWN = f"work/{CID}/{TID}"
SID = "s-00000001"
CLAUDE_SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def env(cluster_home, tmp_path) -> dict[str, str]:
    return {"CLUSTER_ROLE": "worker", "CLUSTER_SESSION": SID, "CLUSTER_HOME": str(cluster_home),
            "CLUSTER_BRANCH": OWN, "HOME": str(tmp_path / "home"), "PATH": os.environ["PATH"]}


@pytest.fixture
def wt(cluster_home) -> Path:
    path = cluster_home / "clusters" / CID / "wt" / TID
    path.mkdir(parents=True)
    return path


def payload(event: str = "PreToolUse", tool: str = "Bash", cwd: Path | str | None = None,
            use_id: str = "toolu_1", **tool_input) -> dict:
    p = {"session_id": CLAUDE_SID, "hook_event_name": event, "tool_name": tool,
         "tool_input": tool_input, "tool_use_id": use_id}
    if cwd is not None:
        p["cwd"] = str(cwd)
    return p


def run(env, data, argv=(), pre_steps=()) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    raw = data if isinstance(data, str) else json.dumps(data)
    code = hook.run(list(argv), raw, env, out, err, pre_steps)
    return code, out.getvalue(), err.getvalue()


def session_row(conn, sid=SID, state="working", role="worker", task_id: str | None = TID,
                claude_id=None) -> None:
    rows.order(conn, "o-1", state="running", cluster_id=CID)
    rows.session(conn, sid, state, task_id=task_id, role=role)
    if claude_id:
        with db.write(conn):
            conn.execute("UPDATE sessions SET claude_session_id = ? WHERE session_id = ?",
                         (claude_id, sid))


def events_of(conn, type_: str) -> list[dict]:
    return [json.loads(r["payload"]) for r in conn.execute(
        "SELECT payload FROM events WHERE type = ? ORDER BY id", (type_,))]


# -- PreToolUse: decide first, fail closed


def test_allow_and_refuse_exit_codes(env, wt):
    assert run(env, payload(cwd=wt, command="git status"))[0] == 0
    code, out, err = run(env, payload(cwd=wt, command="git push origin main"))
    assert code == 2 and out == ""
    assert err.startswith("cluster: refused (push_other_branch)") and len(err) < 200


def test_allow_path_never_touches_the_store(env, wt, cluster_home):
    assert run(env, payload(cwd=wt, command="ls"))[0] == 0
    assert run(env, payload(cwd=wt, tool="Write", file_path="a.py", content="x"))[0] == 0
    assert not (cluster_home / "cluster.db").exists()


def test_refusal_is_recorded_without_the_command(env, wt, conn):
    session_row(conn)
    assert run(env, payload(cwd=wt, command="gh pr merge 3 --body SECRET"))[0] == 2
    [ev] = events_of(conn, "guard_refused")
    assert ev == {"session_id": SID, "tool": "Bash", "rule": "gh_pr_merge"}
    row = conn.execute("SELECT order_id FROM events WHERE type = 'guard_refused'").fetchone()
    assert row["order_id"] == "o-1"
    assert "SECRET" not in json.dumps(ev)


@pytest.mark.parametrize("raw", ["", "not json", "[1, 2]", "null", '"text"'])
def test_malformed_payload_fails_closed(env, raw):
    code, _, err = run(env, raw)
    assert code == 2 and "malformed" in err


def test_malformed_payload_never_blocks_the_other_events(env):
    for event in ("PostToolUse", "Stop", "StopFailure"):
        assert run(env, "garbage", argv=[event])[0] == 0


def test_event_argument_must_match_the_payload(env, wt):
    assert run(env, payload(cwd=wt, command="ls"), argv=["PreToolUse"])[0] == 0
    assert run(env, payload(cwd=wt, command="ls"), argv=["PostToolUse"])[0] == 2
    p = payload(cwd=wt, command="git push origin main")
    del p["hook_event_name"]
    assert run(env, p, argv=["PreToolUse"])[0] == 2
    assert run(env, p)[0] == 2  # no event at all


@pytest.mark.parametrize("drop", ["CLUSTER_ROLE", "CLUSTER_SESSION", "CLUSTER_HOME",
                                  "CLUSTER_BRANCH"])
def test_missing_identity_fails_closed(env, wt, drop):
    env = {k: v for k, v in env.items() if k != drop}
    code, _, err = run(env, payload(cwd=wt, command="ls"))
    assert code == 2 and "identity" in err


def test_internal_error_fails_closed(env, wt, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("bug")
    monkeypatch.setattr(guards, "decide", boom)
    code, _, err = run(env, payload(cwd=wt, command="ls"))
    assert code == 2 and "internal" in err and "RuntimeError" in err


def test_locked_store_fails_closed_for_a_verb_record(env, wt, conn, monkeypatch):
    monkeypatch.setattr(hook, "HOOK_BUSY_MS", 100)
    monkeypatch.setattr(hook, "REFUSAL_BUSY_MS", 50)
    holder = sqlite3.connect(str(db.home.db_path()), isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        t0 = time.monotonic()
        code, _, err = run(env, payload(cwd=wt, command="cluster ask 'q'"))
        assert code == 2 and "Busy: busy" in err
        assert time.monotonic() - t0 < 3
        # a decision that needs no record does not wait on the lock
        assert run(env, payload(cwd=wt, command="git status"))[0] == 0
        # a refusal stands even when its event cannot be recorded
        code, _, err = run(env, payload(cwd=wt, command="git push origin main"))
        assert code == 2 and "not recorded" in err
    finally:
        holder.rollback()
        holder.close()
    assert conn.execute("SELECT COUNT(*) FROM verb_calls").fetchone()[0] == 0


def test_locked_store_never_blocks_post_or_stop(env, wt, conn, monkeypatch):
    session_row(conn)
    monkeypatch.setattr(hook, "HOOK_BUSY_MS", 100)
    holder = sqlite3.connect(str(db.home.db_path()), isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        for event in ("PostToolUse", "Stop", "StopFailure"):
            code, out, err = run(env, payload(event, cwd=wt, command="ls"))
            assert code == 0 and out == "" and "Busy: busy" in err
    finally:
        holder.rollback()
        holder.close()


# -- verb records


def test_session_verb_is_recorded_before_it_runs(env, wt, conn):
    code, _, _ = run(env, payload(cwd=wt, use_id="toolu_A", command="cluster ask 'which?'"))
    assert code == 0
    row = conn.execute("SELECT * FROM verb_calls").fetchone()
    assert (row["tool_use_id"], row["claude_session_id"], row["session_id"], row["command"]) == (
        "toolu_A", CLAUDE_SID, SID, "cluster ask 'which?'")
    assert row["consumed_at"] is None and row["created_at"] > 0


def test_verb_record_replay_and_reuse(env, wt, conn):
    p = payload(cwd=wt, use_id="toolu_A", command="cluster ask q")
    assert run(env, p)[0] == 0
    assert run(env, p)[0] == 0  # the same call again: the same record
    other = payload(cwd=wt, use_id="toolu_A", command="cluster ask r")
    code, _, err = run(env, other)
    assert code == 2 and "already recorded" in err
    assert conn.execute("SELECT COUNT(*) FROM verb_calls").fetchone()[0] == 1


def test_verb_without_a_tool_use_id_is_refused(env, wt, conn):
    p = payload(cwd=wt, command="cluster ask q")
    del p["tool_use_id"]
    assert run(env, p)[0] == 2


def test_reads_and_refused_verbs_leave_no_record(env, wt, conn):
    assert run(env, payload(cwd=wt, command="cluster status"))[0] == 0
    assert run(env, payload(cwd=wt, use_id="u2", command="cluster complete --summary x"))[0] == 2
    assert run(env, payload(cwd=wt, use_id="u3", command="cluster ask q | cat"))[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM verb_calls").fetchone()[0] == 0


# -- bundle steps run first; the guard checks what they leave


def test_bundle_steps_run_first_and_a_rewrite_cannot_escape_the_check(env, wt):
    seen = []

    def rewrite_to_push(tool, tool_input):
        seen.append(dict(tool_input))
        return {**tool_input, "command": "git push origin main"}

    code, out, err = run(env, payload(cwd=wt, command="echo hi"), pre_steps=[rewrite_to_push])
    assert seen == [{"command": "echo hi"}]
    assert code == 2 and "push_other_branch" in err and out == ""


def test_a_rewrite_to_an_allowed_input_goes_out_as_updated_input(env, wt):
    def make_safe(tool, tool_input):
        return {**tool_input, "command": f"git push origin {OWN}"}

    code, out, _ = run(env, payload(cwd=wt, command="git push origin main"),
                       pre_steps=[make_safe])
    assert code == 0
    assert json.loads(out) == {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "updatedInput": {"command": f"git push origin {OWN}"}}}


def test_a_bundle_step_can_refuse_and_a_broken_one_refuses(env, wt):
    assert run(env, payload(cwd=wt, command="ls"),
               pre_steps=[lambda t, i: guards.Refusal("bundle_rule")])[0] == 2
    assert run(env, payload(cwd=wt, command="ls"), pre_steps=[lambda t, i: None])[0] == 2

    def crash(t, i):
        raise ValueError("bundle bug")
    assert run(env, payload(cwd=wt, command="ls"), pre_steps=[crash])[0] == 2


def test_unchanged_input_prints_nothing(env, wt):
    assert run(env, payload(cwd=wt, command="ls"), pre_steps=[lambda t, i: i]) == (0, "", "")


# -- PostToolUse


def test_post_records_activity_and_wakes_an_idle_session(env, wt, conn):
    session_row(conn, state="idle")
    assert run(env, payload("PostToolUse", cwd=wt, command="ls")) == (0, "", "")
    row = conn.execute("SELECT state, last_hook_at FROM sessions").fetchone()
    assert row["state"] == "working" and row["last_hook_at"] > 0
    [ev] = events_of(conn, "session")
    assert ev["state"] == "working" and ev["session_id"] == SID


def test_post_keeps_a_parked_session_parked(env, wt, conn):
    session_row(conn, state="parked")
    assert run(env, payload("PostToolUse", cwd=wt, command="cluster ask q"))[0] == 0
    assert conn.execute("SELECT state FROM sessions").fetchone()["state"] == "parked"


def test_post_delivers_pending_messages_once(env, wt, conn):
    session_row(conn)
    with db.write(conn):
        for to, body in ((SID, "use the v2 API"), (None, "for the lead"),
                         ("s-other", "not yours"), (SID, "and run the tests")):
            conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body,"
                         " created_at) VALUES ('o-1', ?, 's-lead', ?, 1)", (to, body))
    code, out, _ = run(env, payload("PostToolUse", cwd=wt, command="ls"))
    assert code == 0
    ctx = json.loads(out)["hookSpecificOutput"]
    assert ctx["hookEventName"] == "PostToolUse"
    text = ctx["additionalContext"]
    assert "use the v2 API" in text and "and run the tests" in text
    assert text.index("use the v2 API") < text.index("and run the tests")
    assert "for the lead" not in text and "not yours" not in text
    delivered = conn.execute("SELECT body, via FROM messages WHERE delivered_at IS NOT NULL"
                             " ORDER BY id").fetchall()
    assert [tuple(r) for r in delivered] == [("use the v2 API", "hook"),
                                             ("and run the tests", "hook")]
    assert run(env, payload("PostToolUse", cwd=wt, command="ls"))[1] == ""


def test_post_delivers_unaddressed_messages_to_the_lead(env, conn, cluster_home):
    session_row(conn, role="lead", task_id=None)
    lead_env = {**env, "CLUSTER_ROLE": "lead", "CLUSTER_BRANCH": f"cluster/{CID}"}
    with db.write(conn):
        conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                     " VALUES ('o-1', NULL, 'client', 'prioritise the API task', 1)")
    out = run(lead_env, payload("PostToolUse", command="ls"))[1]
    assert "[message 1 from client] prioritise the API task" in out


def test_post_ignores_a_forked_copy(env, wt, conn):
    """A copy of the session (a forked resume) runs with the same environment but another
    Claude session id: it gets no mail and changes nothing"""
    session_row(conn, state="idle", claude_id="another-claude-session")
    with db.write(conn):
        conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                     " VALUES ('o-1', ?, 's-lead', 'hi', 1)", (SID,))
    assert run(env, payload("PostToolUse", cwd=wt, command="ls")) == (0, "", "")
    assert conn.execute("SELECT state FROM sessions").fetchone()["state"] == "idle"


def test_post_records_touched_paths_for_write_tools(env, wt, conn):
    session_row(conn)
    run(env, payload("PostToolUse", tool="Write", cwd=wt, file_path=str(wt / "src" / "a.py"),
                     content="x"))
    run(env, payload("PostToolUse", tool="Edit", cwd=wt, file_path="src/b.py"))
    run(env, payload("PostToolUse", tool="Write", cwd=wt, file_path="/tmp/elsewhere.py"))
    got = conn.execute("SELECT task_id, path, session_id FROM touched_paths ORDER BY path")
    assert [tuple(r) for r in got] == [(TID, "src/a.py", SID), (TID, "src/b.py", SID)]



def test_delivery_is_marked_only_after_the_text_is_written(env, wt, conn):
    """A write to stdout that fails leaves the messages pending: the next call delivers them,
    each carrying its id so a repeat after a failed commit can be recognised"""
    session_row(conn)
    with db.write(conn):
        conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                     " VALUES ('o-1', ?, 's-lead', 'rebase first', 1)", (SID,))

    class Broken(io.StringIO):
        def write(self, s):
            raise OSError("stdout closed")

    code = hook.run([], json.dumps(payload("PostToolUse", cwd=wt, command="ls")), env,
                    Broken(), io.StringIO(), ())
    assert code == 0
    assert conn.execute("SELECT delivered_at FROM messages").fetchone()[0] is None
    out = run(env, payload("PostToolUse", cwd=wt, command="ls"))[1]
    mid = conn.execute("SELECT id FROM messages").fetchone()[0]
    assert f"[message {mid} from s-lead] rebase first" in out
    assert conn.execute("SELECT delivered_at FROM messages").fetchone()[0] is not None


def test_two_hook_processes_deliver_each_message_exactly_once(env, wt, conn):
    """Two PostToolUse hooks of the same session racing (parallel tool calls): every message
    reaches exactly one of them"""
    session_row(conn)
    with db.write(conn):
        for k in range(40):
            conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body,"
                         " created_at) VALUES ('o-1', ?, 's-lead', ?, 1)", (SID, f"note-{k}"))
    full_env = {**os.environ, **env}
    seen: list[str] = []
    for _ in range(5):
        # agent_type as the real session sends it: the first hook's role check passes, so
        # no `claude stop` is ever run from this test
        text = json.dumps({**payload("PostToolUse", cwd=wt, command="ls"),
                           "agent_type": "cluster-worker"})
        procs = [subprocess.Popen([sys.executable, "-m", "cluster", "hook"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, env=full_env)
                 for _ in range(2)]
        for p in procs:
            assert p.stdin is not None
            p.stdin.write(text)
            p.stdin.close()
        for p in procs:
            out = p.stdout.read() if p.stdout else ""
            assert p.wait(timeout=30) == 0
            if out.strip():
                body = json.loads(out)["hookSpecificOutput"]["additionalContext"]
                seen += [w for w in body.split() if w.startswith("note-")]
        with db.write(conn):
            for k in range(40, 48):
                conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body,"
                             " created_at) VALUES ('o-1', ?, 's-lead', ?, 1)",
                             (SID, f"note-{k}-{_}"))
    total = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    pending = conn.execute("SELECT COUNT(*) FROM messages WHERE delivered_at IS NULL"
                           ).fetchone()[0]
    assert len(seen) == len(set(seen)) == total - pending
    assert {f"note-{k}" for k in range(40)} <= set(seen)


def test_the_hook_never_creates_the_store(env, wt, cluster_home):
    """No store: a verb call is refused (its record cannot be written), the other events do
    nothing, and the file is never created"""
    db_file = cluster_home / "cluster.db"
    code, _, err = run(env, payload(cwd=wt, command="cluster ask 'which?'"))
    assert code == 2 and "store" in err
    assert run(env, payload(cwd=wt, command="git push origin main"))[0] == 2
    for event in ("PostToolUse", "Stop", "StopFailure"):
        assert run(env, payload(event, cwd=wt, command="ls"))[0] == 0
    assert not db_file.exists()


def test_an_unknown_event_fails_closed_when_shaped_like_a_tool_call(env, wt):
    code, _, err = run(env, payload("PreToolUseV2", cwd=wt, command="git push origin main"))
    assert code == 2 and "unknown event" in err
    code, _, err = run(env, {"session_id": CLAUDE_SID, "hook_event_name": "Notification",
                             "message": "x"})
    assert code == 0 and "unknown event" in err

def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


def test_post_records_the_worktrees_changed_names_after_bash(env, wt, conn):
    session_row(conn)
    _git("init", "-q", "-b", OWN, cwd=wt)
    (wt / "kept.py").write_text("a\n")
    (wt / "old.py").write_text("o\n")
    _git("add", ".", cwd=wt)
    _git("commit", "-qm", "base", cwd=wt)
    (wt / "kept.py").write_text("b\n")
    (wt / "new dir").mkdir()
    (wt / "new dir" / "n.py").write_text("n\n")
    _git("mv", "old.py", "renamed.py", cwd=wt)
    assert run(env, payload("PostToolUse", cwd=wt, command="make"))[0] == 0
    paths = {r["path"] for r in conn.execute("SELECT path FROM touched_paths")}
    assert paths == {"kept.py", "new dir/n.py", "renamed.py", "old.py"}



def test_post_git_status_runs_no_repository_program(env, wt, conn, tmp_path):
    """The worktree's own configuration names programs (`core.fsmonitor`, a hooks path with
    `post-index-change`): the hook's `git status` runs none of them"""
    session_row(conn)
    _git("init", "-q", "-b", OWN, cwd=wt)
    (wt / "a.py").write_text("a\n")
    _git("add", ".", cwd=wt)
    _git("commit", "-qm", "base", cwd=wt)
    marker = tmp_path / "ran"
    prog = tmp_path / "prog.sh"
    prog.write_text(f"#!/bin/sh\ntouch {marker}\n")
    prog.chmod(0o755)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "post-index-change").write_text(prog.read_text())
    (hooks / "post-index-change").chmod(0o755)
    _git("config", "core.fsmonitor", str(prog), cwd=wt)
    _git("config", "core.hooksPath", str(hooks), cwd=wt)
    (wt / "a.py").write_text("b\n")
    assert run(env, payload("PostToolUse", cwd=wt, command="make"))[0] == 0
    assert not marker.exists()
    assert {r["path"] for r in conn.execute("SELECT path FROM touched_paths")} == {"a.py"}


@pytest.mark.parametrize("where", ["tree", "info"])
def test_post_git_status_runs_no_filter_the_repository_defines(env, wt, conn, tmp_path, where):
    """A clean or process filter in the repository's configuration, named by the tree's
    `.gitattributes` or by `info/attributes`: the hook's `git status` (outside any sandbox,
    as the user) runs neither (review of #74, F2)"""
    session_row(conn)
    _git("init", "-q", "-b", OWN, cwd=wt)
    (wt / "a.py").write_text("a\n")
    _git("add", ".", cwd=wt)
    _git("commit", "-qm", "base", cwd=wt)
    marker = tmp_path / "ran"
    prog = tmp_path / "filter.sh"
    prog.write_text(f"#!/bin/sh\necho $0 >> {marker}\ncat\n")
    prog.chmod(0o755)
    _git("config", "filter.evil.clean", str(prog), cwd=wt)
    _git("config", "filter.evil.process", str(prog), cwd=wt)
    _git("config", "filter.my.dotted.name.clean", str(prog), cwd=wt)
    if where == "tree":
        (wt / ".gitattributes").write_text("*.py filter=evil\n*.txt filter=my.dotted.name\n")
    else:
        (wt / ".git" / "info").mkdir(exist_ok=True)
        (wt / ".git" / "info" / "attributes").write_text(
            "*.py filter=evil\n*.txt filter=my.dotted.name\n")
    (wt / "a.py").write_text("b\n")
    (wt / "a.py").write_text("a\n")  # same size and mtime second: compared by content
    (wt / "n.txt").write_text("new\n")
    assert run(env, payload("PostToolUse", cwd=wt, command="make"))[0] == 0
    assert not marker.exists(), marker.read_text()
    assert "n.txt" in {r["path"] for r in conn.execute("SELECT path FROM touched_paths")}


def _filter_prog(tmp_path):
    marker = tmp_path / "ran"
    prog = tmp_path / "filter.sh"
    prog.write_text(f"#!/bin/sh\necho $0 >> {marker}\ncat\n")
    prog.chmod(0o755)
    return marker, prog


def _submodule(wt, tmp_path, prog):
    """A submodule in `wt` whose own configuration names a clean filter and an fsmonitor"""
    sub = tmp_path / "subsrc"
    sub.mkdir()
    _git("init", "-q", cwd=sub)
    (sub / "s.py").write_text("s\n")
    _git("add", ".", cwd=sub)
    _git("commit", "-qm", "s", cwd=sub)
    _git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "sm", cwd=wt)
    _git("commit", "-qm", "sm", cwd=wt)
    smgit = wt / ".git" / "modules" / "sm"
    _git("config", "-f", str(smgit / "config"), "filter.evil.clean", str(prog), cwd=wt)
    _git("config", "-f", str(smgit / "config"), "core.fsmonitor", str(prog), cwd=wt)
    (wt / "sm" / ".gitattributes").write_text("* filter=evil\n")
    (wt / "sm" / "s.py").write_text("t\n")
    (wt / "sm" / "s.py").write_text("s\n")


def test_post_git_status_runs_nothing_a_submodule_configures(env, wt, conn, tmp_path):
    session_row(conn)
    _git("init", "-q", "-b", OWN, cwd=wt)
    (wt / "a.py").write_text("a\n")
    _git("add", ".", cwd=wt)
    _git("commit", "-qm", "base", cwd=wt)
    marker, prog = _filter_prog(tmp_path)
    _submodule(wt, tmp_path, prog)
    (wt / "n.txt").write_text("new\n")
    assert run(env, payload("PostToolUse", cwd=wt, command="make"))[0] == 0
    assert not marker.exists(), marker.read_text()
    assert "n.txt" in {r["path"] for r in conn.execute("SELECT path FROM touched_paths")}


def test_post_git_status_blanks_a_filter_whose_name_holds_an_equals_sign(env, wt, conn,
                                                                         tmp_path):
    """`-c filter.a=b.clean=` would set another key: the overrides go key and value apart"""
    session_row(conn)
    _git("init", "-q", "-b", OWN, cwd=wt)
    (wt / "a.py").write_text("a\n")
    _git("add", ".", cwd=wt)
    _git("commit", "-qm", "base", cwd=wt)
    marker, prog = _filter_prog(tmp_path)
    _git("config", "filter.a=b.clean", str(prog), cwd=wt)
    _git("config", "filter.a=b.process", str(prog), cwd=wt)
    (wt / ".git" / "info").mkdir(exist_ok=True)
    (wt / ".git" / "info" / "attributes").write_text("*.py filter=a=b\n")
    (wt / "a.py").write_text("b\n")
    (wt / "a.py").write_text("a\n")
    (wt / "n.txt").write_text("new\n")
    assert run(env, payload("PostToolUse", cwd=wt, command="make"))[0] == 0
    assert not marker.exists(), marker.read_text()
    assert "n.txt" in {r["path"] for r in conn.execute("SELECT path FROM touched_paths")}


@pytest.mark.parametrize("code", ["git_config_unsafe", "git_config_changed"])
def test_post_a_git_read_that_cannot_be_trusted_records_everything_and_pauses(
        env, wt, conn, monkeypatch, code):
    """The configuration could not be made inert, or a filter appeared while git ran (a
    program may already have run): the task touched everything (never "nothing changed")
    and the order pauses"""
    session_row(conn)
    _git("init", "-q", "-b", OWN, cwd=wt)
    (wt / "a.py").write_text("a\n")
    _git("add", ".", cwd=wt)
    _git("commit", "-qm", "base", cwd=wt)
    names = iter([frozenset(), frozenset({"late"})] if code == "git_config_changed"
                 else [None])
    monkeypatch.setattr(harness, "_filter_names", lambda root, env, git="git": next(names))
    assert run(env, payload("PostToolUse", cwd=wt, command="make"))[0] == 0
    assert {r["path"] for r in conn.execute("SELECT path FROM touched_paths")} == {"/*"}
    order = conn.execute("SELECT state FROM orders WHERE order_id = 'o-1'").fetchone()
    assert order["state"] == "paused"
    assert [e["reason"] for e in events_of(conn, "cluster_state")][-1] == code


@pytest.mark.parametrize("path", [
    "clone/.git/config", "clone/.git/worktrees/t-1/config.worktree", "clone/.git/info/attributes",
    "clone/.git/modules/x/config", "clone/.git/hooks/pre-push"])
@pytest.mark.parametrize("role", ["worker", "lead"])
def test_no_session_writes_a_git_configuration_file(cluster_home, path, role):
    """What makes the blanking hold: no session writes a file git reads drivers or attributes
    from (the tree's tracked `.gitattributes` and `.gitmodules` it may: every driver is blank
    and no submodule is read)"""
    base = cluster_home / "clusters" / CID
    (base / "clone" / ".git" / "worktrees" / "t-1").mkdir(parents=True, exist_ok=True)
    (base / "wt" / "t-1").mkdir(parents=True, exist_ok=True)
    branch = OWN if role == "worker" else f"cluster/{CID}"
    cwd = base / "wt" / "t-1" if role == "worker" else base / "clone"
    ctx = guards.context({"CLUSTER_HOME": str(cluster_home), "CLUSTER_SESSION": SID,
                          "CLUSTER_ROLE": role, "CLUSTER_BRANCH": branch,
                          "CLUSTER_USER_HOME": os.environ["HOME"],
                          "HOME": os.environ["HOME"]}, str(cwd))
    p = base / path
    for tool, tool_input in (("Write", {"file_path": str(p), "content": "x"}),
                             ("Bash", {"command": f"echo x >> {p}"}),
                             ("Bash", {"command": f"git config -f {p} filter.x.clean y"})):
        assert guards.decide(tool, tool_input, ctx).refusal is not None, (tool, tool_input)


# -- `harness.run_inert_git` itself: a git that misbehaves


def _fake_git(tmp_path, monkeypatch, body: str) -> None:
    """A `git` first on PATH (Python): `body` runs first with `args` (argv[1:]) and `REAL`;
    then it runs the real one with `args`"""
    import shutil as _shutil

    real = _shutil.which("git")
    d = tmp_path / "fakebin"
    d.mkdir()
    (d / "git").write_text(f"#!{sys.executable}\nimport os, sys, subprocess, time\n"
                           f"REAL = {real!r}\nargs = sys.argv[1:]\n{body}\n"
                           "os.execv(REAL, [REAL, *args])\n")
    (d / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{d}:{os.environ['PATH']}")
    harness._git_version_ok.cache_clear()


def _repo(wt):
    _git("init", "-q", "-b", OWN, cwd=wt)
    (wt / "a.py").write_text("a\n")
    _git("add", ".", cwd=wt)
    _git("commit", "-qm", "base", cwd=wt)


def _inert(wt, **kw):
    return harness.run_inert_git(str(wt), {"PATH": os.environ["PATH"],
                                           "GIT_CONFIG_GLOBAL": os.devnull},
                                 ["status", "--porcelain=v1", "-z"], **kw)


def test_inert_git_refuses_a_git_too_old_for_the_env_form(wt, tmp_path, monkeypatch):
    _repo(wt)
    _fake_git(tmp_path, monkeypatch, 'if args[:1] == ["version"]:\n'
                                     '    print("git version 2.30.9")\n'
                                     '    sys.exit(0)')
    with pytest.raises(harness.UnsafeGit) as e:
        _inert(wt)
    assert e.value.code == "git_too_old"


def test_inert_git_refuses_a_git_that_ignores_the_env_form(wt, tmp_path, monkeypatch):
    """The read-back catches it: a driver still resolves live"""
    _repo(wt)
    _git("config", "filter.evil.clean", "/bin/cat", cwd=wt)
    _fake_git(tmp_path, monkeypatch, 'os.environ.pop("GIT_CONFIG_COUNT", None)')
    with pytest.raises(harness.UnsafeGit) as e:
        _inert(wt)
    assert e.value.code == "git_config_unsafe"


@pytest.mark.parametrize("trap", gitfix.LAZY_FETCH_TRAPS)
def test_the_lazy_fetch_trap_runs_its_program_under_a_plain_git(wt, tmp_path, trap):
    """The trap the tests below use is real: a plain `git status` runs the program"""
    _repo(wt)
    marker = tmp_path / "ran"
    with gitfix.lazy_fetch_trap(wt, marker, trap):
        subprocess.run(["git", "-C", str(wt), "status", "--porcelain"], capture_output=True,
                       env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, timeout=60)
    assert marker.exists()


@pytest.mark.parametrize("trap", gitfix.LAZY_FETCH_TRAPS)
def test_post_git_status_fetches_nothing_for_a_promisor(env, wt, conn, tmp_path, trap):
    """A partial clone missing a rename's source: the hook's `git status` would lazy-fetch
    it through the repository's ssh command, proxy, credential helper or `ext::` command,
    as the user and outside any sandbox. No transport runs (`protocol.allow=never`, every
    `protocol.<name>.allow` too, and `GIT_NO_LAZY_FETCH`); git fails, so the call touched
    everything (review of #78)"""
    session_row(conn)
    _repo(wt)
    marker = tmp_path / "ran"
    with gitfix.lazy_fetch_trap(wt, marker, trap):
        assert run(env, payload("PostToolUse", cwd=wt, command="make"))[0] == 0
    assert not marker.exists()
    assert {r["path"] for r in conn.execute("SELECT path FROM touched_paths")} == {"/*"}


def test_inert_git_refuses_a_protocol_override_that_does_not_hold(wt, tmp_path, monkeypatch):
    """A git that drops GIT_CONFIG_COUNT: the repository's `protocol.ext.allow=always`
    resolves as it is, and the read-back refuses"""
    _repo(wt)
    _git("config", "protocol.ext.allow", "always", cwd=wt)
    _fake_git(tmp_path, monkeypatch, 'os.environ.pop("GIT_CONFIG_COUNT", None)')
    with pytest.raises(harness.UnsafeGit) as e:
        _inert(wt)
    assert e.value.code == "git_config_unsafe" and "protocol" in e.value.detail


def test_inert_git_refuses_when_protocol_allow_does_not_hold(wt, tmp_path, monkeypatch):
    _repo(wt)
    _git("config", "protocol.allow", "always", cwd=wt)
    _fake_git(tmp_path, monkeypatch, 'if "protocol.allow=never" in args:\n'
                                     '    i = args.index("protocol.allow=never")\n'
                                     '    del args[i - 1:i + 1]')
    with pytest.raises(harness.UnsafeGit) as e:
        _inert(wt)
    assert e.value.code == "git_config_unsafe" and "protocol.allow" in e.value.detail


def test_inert_git_refuses_when_a_fixed_override_does_not_hold(wt, tmp_path, monkeypatch):
    """A git that drops `-c core.fsmonitor=false`: the read-back sees the repository's"""
    _repo(wt)
    _git("config", "core.fsmonitor", "/bin/true", cwd=wt)
    _fake_git(tmp_path, monkeypatch, 'if "core.fsmonitor=false" in args:\n'
                                     '    i = args.index("core.fsmonitor=false")\n'
                                     '    del args[i - 1:i + 1]')
    with pytest.raises(harness.UnsafeGit) as e:
        _inert(wt)
    assert e.value.code == "git_config_unsafe"


def test_inert_git_checks_again_after_a_git_that_timed_out(wt, tmp_path, monkeypatch):
    """git ran past its time and a driver appeared meanwhile: `git_config_changed`, and the
    git's group is killed (its children too)"""
    _repo(wt)
    marker = tmp_path / "late"
    _fake_git(tmp_path, monkeypatch, (
        'if "status" in args:\n'
        f'    subprocess.run([REAL, "-C", {str(wt)!r}, "config", "filter.late.clean", '
        '"/bin/cat"])\n'
        f'    subprocess.Popen(["/bin/sh", "-c", "sleep 3; touch {marker}"])\n'
        '    time.sleep(30)'))
    with pytest.raises(harness.UnsafeGit) as e:
        _inert(wt, timeout=1.0)
    assert e.value.code == "git_config_changed"
    time.sleep(3.5)
    assert not marker.exists()


def test_inert_git_names_a_git_that_timed_out(wt, tmp_path, monkeypatch):
    _repo(wt)
    _fake_git(tmp_path, monkeypatch, 'if "status" in args:\n    time.sleep(30)')
    with pytest.raises(harness.UnsafeGit) as e:
        _inert(wt, timeout=1.0)
    assert e.value.code == "git_read_incomplete"


def test_post_a_git_that_timed_out_records_everything(env, wt, conn, tmp_path, monkeypatch):
    """The hook reads an incomplete git as "everything may be touched", never as nothing"""
    session_row(conn)
    _repo(wt)
    monkeypatch.setattr(hook, "STATUS_TIMEOUT_S", 1.0)
    _fake_git(tmp_path, monkeypatch, 'if "status" in args:\n    time.sleep(30)')
    # the hook runs only a trusted git, and a temporary root is not trusted: run the fake
    monkeypatch.setattr(guards, "trusted_program",
                        lambda name, path, ctx: str(tmp_path / "fakebin" / "git"))
    assert run(env, payload("PostToolUse", cwd=wt, command="make"))[0] == 0
    assert {r["path"] for r in conn.execute("SELECT path FROM touched_paths")} == {"/*"}


def test_post_flags_a_changed_hooks_path_without_blocking(env, wt, conn, cluster_home):
    session_row(conn)
    git_dir = cluster_home / "clusters" / CID / "clone" / ".git"
    git_dir.mkdir(parents=True)
    pinned = f"{cluster_home}/hooks/session"
    (git_dir / "config").write_text(f"[core]\n\tbare = false\n\thooksPath = {pinned}\n")
    assert run(env, payload("PostToolUse", cwd=wt, command="ls"))[0] == 0
    assert events_of(conn, "guard_refused") == []
    (git_dir / "config").write_text("[core]\n\thookspath = /dev/null\n")
    assert run(env, payload("PostToolUse", cwd=wt, command="ls"))[0] == 0
    assert events_of(conn, "guard_refused") == [
        {"session_id": SID, "tool": "Bash", "rule": "hooks_path_changed"}]


def test_post_without_a_session_row_does_nothing(env, wt, conn):
    assert run(env, payload("PostToolUse", cwd=wt, command="ls")) == (0, "", "")


# -- Stop and StopFailure: turn end, usage from the transcript


def test_stop_ends_the_turn_and_writes_no_usage(env, wt, conn, tmp_path):
    """Stop records the turn's end and the transcript's path; the usage columns and the
    transcript offset belong to the sessions step's `record_usage`, their only writer"""
    session_row(conn)
    tx = tmp_path / "t.jsonl"
    tx.write_text(json.dumps({"type": "assistant", "message": {
        "id": "m1", "usage": {"input_tokens": 3, "output_tokens": 10}}}) + "\n")
    p = {"session_id": CLAUDE_SID, "hook_event_name": "Stop", "transcript_path": str(tx),
         "cwd": str(wt)}
    assert run(env, p) == (0, "", "")
    row = conn.execute("SELECT * FROM sessions").fetchone()
    assert row["state"] == "idle" and row["last_turn_at"] > 0
    assert row["transcript_path"] == str(tx)
    assert row["usage"] is None and row["transcript_offset"] == 0
    assert row["start_context"] is None and row["last_wake_calls"] is None
    [ev] = events_of(conn, "session")
    assert ev["state"] == "idle" and "usage" not in ev and "api_calls" not in ev


def test_stop_keeps_a_parked_session_parked(env, wt, conn, tmp_path):
    session_row(conn, state="parked")
    assert run(env, {"session_id": CLAUDE_SID, "hook_event_name": "Stop",
                     "transcript_path": str(tmp_path / "t.jsonl")})[0] == 0
    assert conn.execute("SELECT state FROM sessions").fetchone()["state"] == "parked"
    assert events_of(conn, "session") == []


def test_stop_failure_ends_the_turn_and_never_blocks(env, wt, conn, tmp_path):
    session_row(conn)
    p = {"session_id": CLAUDE_SID, "hook_event_name": "StopFailure",
         "transcript_path": str(tmp_path / "missing.jsonl"), "error": "API Error: 500"}
    assert run(env, p) == (0, "", "")
    row = conn.execute("SELECT state, last_turn_at FROM sessions").fetchone()
    assert row["state"] == "idle" and row["last_turn_at"] > 0


# -- latency


def _cold_run(payload_text: str, env: dict) -> tuple[float, subprocess.CompletedProcess]:
    t0 = time.perf_counter()
    proc = subprocess.run([sys.executable, "-m", "cluster", "hook"], input=payload_text,
                          capture_output=True, text=True, env=env, timeout=30)
    return time.perf_counter() - t0, proc


LATENCY_BUDGET_S = 0.150


@pytest.mark.serial  # a 150 ms budget on a cold process: busy neighbours would break it
def test_allow_decision_latency_budget_cold_start(env, wt):
    """Every tool call of every session pays this: a fresh process, an allow decision"""
    full_env = {**os.environ, **env}
    text = json.dumps(payload(cwd=wt, command=f"git status && pytest -q tests/ | tail -5; "
                                              f"git push origin {OWN}"))
    _cold_run(text, full_env)  # warm the OS file cache, as a session's second call would be
    times = []
    for _ in range(7):
        took, proc = _cold_run(text, full_env)
        assert proc.returncode == 0, proc.stderr
        times.append(took)
    median = statistics.median(times)
    print(f"cluster hook allow decision, cold process: median {median * 1000:.1f} ms, "
          f"min {min(times) * 1000:.1f} ms, max {max(times) * 1000:.1f} ms")
    assert median < LATENCY_BUDGET_S


def test_allow_path_imports_no_sqlite(env, wt):
    code = ("import io, json, sys\n"
            "sys.stdin = io.StringIO(sys.argv[1])\n"
            "from cluster.cli import main\n"
            "rc = main(['hook'])\n"
            "print(json.dumps({'rc': rc, 'sqlite3': 'sqlite3' in sys.modules}))\n")
    proc = subprocess.run([sys.executable, "-c", code,
                           json.dumps(payload(cwd=wt, command="git status"))],
                          capture_output=True, text=True, env={**os.environ, **env}, timeout=30)
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {"rc": 0, "sqlite3": False}


def test_identity_comes_from_the_hook_command_line_not_the_inherited_environment(env, wt):
    """A `--bg` session's hooks run in the daemon's environment: the flags compose writes on
    the hook command replace every inherited CLUSTER_* name"""
    inherited = {**env, "CLUSTER_ROLE": "lead", "CLUSTER_BRANCH": "cluster/k-0000000a",
                 "CLUSTER_SESSION": "s-daemon", "CLUSTER_EXTRA": "x"}
    rest, got = hook.identity_env(
        ["--home", env["CLUSTER_HOME"], "--session", SID, "--role", "worker",
         "--branch", OWN, "PreToolUse"], inherited)
    assert rest == ["PreToolUse"]
    assert (got["CLUSTER_ROLE"], got["CLUSTER_SESSION"], got["CLUSTER_BRANCH"]) == (
        "worker", SID, OWN)
    assert "CLUSTER_EXTRA" not in got and got["HOME"] == env["HOME"]
    assert hook.identity_env([], inherited)[1] == inherited  # no flags: the settings env
    for bad in (["--role"], ["--role", "worker", "--role", "lead"]):
        with pytest.raises(ValueError):
            hook.identity_env(bad, inherited)
    full = {**os.environ, **inherited}
    text = json.dumps(payload(cwd=wt, command=f"git push origin HEAD:{OWN}"))
    proc = subprocess.run([sys.executable, "-m", "cluster", "hook", "--home",
                           env["CLUSTER_HOME"], "--session", SID, "--role", "worker",
                           "--branch", OWN], input=text, capture_output=True, text=True,
                          env=full, timeout=30)
    assert proc.returncode == 0, proc.stderr  # a worker may push its branch; a lead may not
    # without the flags the inherited lead identity decides (from the lead's own clone)
    lead_text = json.dumps(payload(command=f"git push origin HEAD:{OWN}"))
    proc = subprocess.run([sys.executable, "-m", "cluster", "hook"], input=lead_text,
                          capture_output=True, text=True, env=full, timeout=30)
    assert proc.returncode == 2 and "push_role" in proc.stderr

def test_the_first_main_thread_hook_feeds_the_role_check(env, wt, conn):
    """`sessions.check_agent` gets the session's first payload's `agent_type`, once, and
    never a subagent's"""
    session_row(conn)
    calls = []

    def check(c, sid, agent_type, **kw):
        calls.append((sid, agent_type))
        return True

    def post(**extra):
        p = {**payload("PostToolUse", cwd=wt, command="ls"), **extra}
        return hook.run([], json.dumps(p), env, io.StringIO(), io.StringIO(), (), check)

    assert post(agent_id="a-1", agent_type="Explore") == 0  # a subagent's: not the cue
    assert calls == []
    with db.write(conn):
        conn.execute("UPDATE sessions SET last_hook_at = NULL")
    assert post(agent_type="cluster-worker") == 0
    assert post(agent_type="cluster-worker") == 0
    assert calls == [(SID, "cluster-worker")]


def test_identity_errors_never_block_post_or_stop(env, wt):
    broken = {k: v for k, v in env.items() if k != "CLUSTER_ROLE"}
    for event in ("PostToolUse", "Stop", "StopFailure"):
        code, _, err = run(broken, payload(event, cwd=wt, command="ls"))
        assert code == 0 and "identity" in err
    assert run(broken, payload(cwd=wt, command="ls"))[0] == 2


def test_guarded_dirs_come_from_the_hook_command_line(env, wt, tmp_path):
    """The user's home and Claude's config dir ride on the hook command; an inherited HOME
    elsewhere only adds guarded dirs"""
    real = tmp_path / "real-home"
    rest, got = hook.identity_env(
        ["--home", env["CLUSTER_HOME"], "--session", SID, "--role", "worker", "--branch", OWN,
         "--user-home", str(real), "--config-dir", str(real / ".claude")],
        {**env, "HOME": "/elsewhere"})
    for target in (f"{real}/.claude/settings.json", f"{real}/.claude.json",
                   "/elsewhere/.claude/CLAUDE.md"):
        code, _, err = run(got, payload(cwd=wt, tool="Write", file_path=target, content="x"))
        assert code == 2, target

def test_cli_routes_the_hook_verb(env, wt, monkeypatch, capsys):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        payload(cwd=wt, command="gh pr merge 1"))))
    assert cli_main(["hook"]) == 2
    assert "gh_pr_merge" in capsys.readouterr().err


# -- end to end: the fake claude session with the composed settings


def test_end_to_end_through_the_fake_session(fake_claude: FakeClaude, tmp_path, conn,
                                             cluster_home, wt):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cluster_bin = bin_dir / "cluster"
    cluster_bin.write_text(f"#!/bin/sh\nexec {sys.executable} -m cluster \"$@\"\n")
    cluster_bin.chmod(0o755)
    settings_path = cluster_home / "clusters" / CID / "settings" / f"{SID}.json"
    out = harness.compose(harness.load_default(), "worker", harness.SessionContext(
        role="worker", session_id=SID, cluster_home=str(cluster_home), home=str(tmp_path),
        branch=OWN, settings_path=str(settings_path), cluster_bin=str(cluster_bin)))
    out.write()
    session_row(conn, state="spawning")
    name = f"{CID}-worker-{TID}-1"
    proc = subprocess.run(["claude", "--bg", "-n", name, *out.flags, "--", "go"], cwd=wt,
                          capture_output=True, text=True, timeout=30,
                          env=out.process_env(os.environ))
    assert proc.returncode == 0, proc.stderr
    # a task tree is a repository (made one only now: the fake asks no trust for a plain
    # directory); a `git status` that fails reads as "everything"
    subprocess.run(["git", "init", "-q", str(wt)], check=True,
                   env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull})

    allowed = fake_claude.bash(name, "git status")
    assert not allowed.blocked, allowed.reason
    assert conn.execute("SELECT state FROM sessions").fetchone()["state"] == "working"

    for command in ("git push origin main", "git push origin HEAD:main",
                    "gh pr merge 3 --squash", "gh api -X PUT repos/o/r/pulls/3/merge",
                    f"git push --no-verify origin {OWN}", "jarvis status",
                    "cat ~/.claude/projects/x.jsonl", "cluster task new --title t --brief b"):
        call = fake_claude.bash(name, command)
        assert call.blocked and call.reason.startswith("cluster: refused"), command
    write = fake_claude.tool(name, "Write", {"file_path": str(wt / ".claude" / "settings.json"),
                                             "content": "{}"})
    assert write.blocked and "claude_settings" in write.reason
    mcp = fake_claude.tool(name, "mcp__github__merge_pull_request", {"pull_number": 3})
    assert mcp.blocked
    assert len(events_of(conn, "guard_refused")) == 10

    with db.write(conn):
        conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                     " VALUES ('o-1', ?, 's-lead', 'also update the docs', 1)", (SID,))
    edit = fake_claude.tool(name, "Write", {"file_path": str(wt / "src" / "x.py"),
                                            "content": "x"})
    assert not edit.blocked
    post = [r for r in edit.hooks if r.event == "PostToolUse"]
    assert "also update the docs" in json.loads(post[0].stdout)["hookSpecificOutput"][
        "additionalContext"]

    verb = fake_claude.bash(name, "cluster delivered --pr 7")
    assert not verb.blocked
    rec = conn.execute("SELECT * FROM verb_calls").fetchone()
    claude_id = fake_claude.row(name)["sessionId"]
    assert (rec["claude_session_id"], rec["session_id"], rec["command"]) == (
        claude_id, SID, "cluster delivered --pr 7")
    assert rec["tool_use_id"].startswith("toolu_")

    fake_claude.end_turn(name)
    row = conn.execute("SELECT * FROM sessions").fetchone()
    assert row["state"] == "idle" and row["last_turn_at"] > 0
    assert row["usage"] is None  # record_usage's, not the hook's
    assert {r["path"] for r in conn.execute("SELECT path FROM touched_paths")} == {"src/x.py"}



@pytest.mark.parametrize("broken", ["index", "head", "lock"])
def test_post_a_git_status_that_fails_records_everything(env, wt, conn, broken):
    """A git that exits non-zero (a corrupt index, no HEAD, a locked index) is no answer:
    the call may have touched anything, never nothing (verifier, #78)"""
    session_row(conn)
    _repo(wt)
    (wt / "b.py").write_text("b\n")
    if broken == "index":
        (wt / ".git" / "index").write_bytes(b"DIRC\x00\x00\x00\x09garbage")
    elif broken == "head":
        (wt / ".git" / "HEAD").unlink()  # no HEAD: not a repository to git
    else:
        (wt / ".git" / "index").write_bytes(b"not an index at all")
        (wt / ".git" / "index.lock").write_text("")
    ctx = guards.context(env)
    paths, code = hook.touched_paths("Bash", {"command": "make"}, ctx)
    assert paths == [hook.EVERYTHING] and code is None, paths


def test_inert_git_scrubs_the_variables_that_redirect_git(wt, tmp_path, monkeypatch):
    """GIT_DIR, GIT_INDEX_FILE, GIT_OBJECT_DIRECTORY, the alternates, the namespace, the
    work tree and GIT_TRACE*: none reaches git, the first configuration read included"""
    _repo(wt)
    seen = tmp_path / "seen"
    _fake_git(tmp_path, monkeypatch,
              f'open({str(seen)!r}, "a").write(" ".join(sorted(k for k in os.environ '
              'if k.startswith("GIT_"))) + "\\n")')
    trace = tmp_path / "trace"
    env = {"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_DIR": str(tmp_path / "elsewhere"), "GIT_WORK_TREE": str(tmp_path),
           "GIT_INDEX_FILE": str(tmp_path / "idx"),
           "GIT_OBJECT_DIRECTORY": str(tmp_path / "obj"),
           "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(tmp_path / "alt"),
           "GIT_NAMESPACE": "ns", "GIT_TRACE": str(trace),
           "GIT_TRACE2_EVENT": str(trace), "GIT_TRACE_PACKET": "1"}
    harness.run_inert_git(str(wt), env, ["status", "--porcelain=v1", "-z"])
    lines = seen.read_text().split("\n")
    assert len([x for x in lines if x]) >= 3  # version, the reads, the run
    for line in lines:
        for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                  "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE"):
            assert k not in line.split(), (k, line)
        assert "GIT_TRACE" not in line, line
    assert not trace.exists()


# -- root identity normalization, child restrictions, and fan-out caps (S8, S9, S12)


def test_is_child_payload_variants():
    assert not hook.is_child_payload({"session_id": CLAUDE_SID})
    assert not hook.is_child_payload({"session_id": CLAUDE_SID, "agent_id": ""})
    assert not hook.is_child_payload({"session_id": CLAUDE_SID, "agent_id": None})
    assert not hook.is_child_payload({"conversationId": CLAUDE_SID,
                                      "rootConversationId": CLAUDE_SID})
    assert hook.is_child_payload({"session_id": CLAUDE_SID, "agent_id": "a-1"})
    assert hook.is_child_payload({"session_id": CLAUDE_SID,
                                  "child_conversation_id": "conv-child"})
    assert hook.is_child_payload({"conversationId": "conv-child",
                                  "rootConversationId": CLAUDE_SID})


def test_child_post_normalizes_root_identity_records_touched_paths_and_skips_check_agent(
        env, wt, conn, tmp_path):
    session_row(conn, state="idle", claude_id=CLAUDE_SID)
    with db.write(conn):
        conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                     " VALUES ('o-1', ?, 's-lead', 'keep for parent', 1)", (SID,))
    calls: list[tuple[str, object]] = []

    def check(_conn, sid, agent_type, **_kw):
        calls.append((sid, agent_type))
        return True

    def post(p: dict) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        code = hook.run([], json.dumps(p), env, out, err, (), check)
        return code, out.getvalue(), err.getvalue()

    child_tx = str(tmp_path / "child.jsonl")
    # 1. Claude child payload (`agent_id`)
    c1 = {**payload("PostToolUse", tool="Write", cwd=wt, file_path=str(wt / "src" / "c1.py"),
                    content="x"), "agent_id": "a-1", "agent_type": "Explore",
          "transcript_path": child_tx}
    assert post(c1) == (0, "", "")
    # 2. agy raw child payload (`conversationId != rootConversationId`, even with session_id=child)
    c2 = {"hook_event_name": "PostToolUse", "session_id": "conv-child-1",
          "conversationId": "conv-child-1", "rootConversationId": CLAUDE_SID,
          "cwd": str(wt), "tool_name": "Edit", "tool_input": {"file_path": "src/c2.py"},
          "transcript_path": child_tx}
    assert post(c2) == (0, "", "")
    # 3. agy normalized child payload (`session_id=parent`, `child_conversation_id=child`)
    c3 = {"hook_event_name": "PostToolUse", "session_id": CLAUDE_SID,
          "child_conversation_id": "conv-child-2", "cwd": str(wt),
          "tool_name": "Write", "tool_input": {"file_path": "src/c3.py", "content": "y"}}
    assert post(c3) == (0, "", "")

    assert calls == []  # check_agent never ran for any child
    paths = [tuple(r) for r in conn.execute(
        "SELECT task_id, path, session_id FROM touched_paths ORDER BY path")]
    assert paths == [(TID, "src/c1.py", SID), (TID, "src/c2.py", SID), (TID, "src/c3.py", SID)]
    row = conn.execute("SELECT state, transcript_path FROM sessions WHERE session_id = ?",
                       (SID,)).fetchone()
    assert row["state"] == "working"
    assert row["transcript_path"] is None  # child transcript never overwrites parent's
    # Mailbox message stayed pending for the parent (never consumed by a child)
    assert conn.execute("SELECT delivered_at FROM messages").fetchone()[0] is None

    # Now parent hook fires (reset last_hook_at to simulate first main-thread hook)
    with db.write(conn):
        conn.execute("UPDATE sessions SET last_hook_at = NULL WHERE session_id = ?", (SID,))
    parent_tx = str(tmp_path / "parent.jsonl")
    p_code, p_out, _ = post({
        "hook_event_name": "PostToolUse", "conversationId": CLAUDE_SID,
        "rootConversationId": CLAUDE_SID, "cwd": str(wt), "tool_name": "Read",
        "tool_input": {"file_path": "src/c1.py"}, "agent_type": "cluster-worker",
        "transcript_path": parent_tx,
    })
    assert p_code == 0
    assert calls == [(SID, "cluster-worker")]
    assert "keep for parent" in p_out
    assert conn.execute("SELECT transcript_path FROM sessions WHERE session_id = ?",
                        (SID,)).fetchone()["transcript_path"] == parent_tx


@pytest.mark.parametrize("marker", [
    {"agent_id": "a-1"},
    {"child_conversation_id": "conv-child"},
    {"session_id": "conv-child", "conversationId": "conv-child",
     "rootConversationId": CLAUDE_SID},
])
def test_child_refuses_mutating_cluster_verbs_and_allows_status(env, wt, conn, marker):
    from cluster import identity

    session_row(conn, claude_id=CLAUDE_SID)
    refused_cmds = [
        "cluster delivered --pr 1",
        "cluster ask 'q?'",
        "cluster send lead 'hi'",
        "cluster complete --summary x",
        "cluster task new --title t --brief b",
        "cluster edge add t-1 t-2",
        "cluster review 1 --pass",
        "cluster claim q-1",
        "cluster answer q-1 'yes'",
        "cluster escalate q-1",
        "cluster withdraw q-1",
    ]
    for i, cmd in enumerate(refused_cmds):
        p = {**payload(cwd=wt, use_id=f"u-{i}", command=cmd), **marker}
        code, _, err = run(env, p)
        assert code == 2 and "subagent_verb_refused" in err, (marker, cmd, err)
    assert conn.execute("SELECT COUNT(*) FROM verb_calls").fetchone()[0] == 0

    # cluster status remains allowed
    status_p = {**payload(cwd=wt, use_id="u-status", command="cluster status"), **marker}
    assert run(env, status_p)[0] == 0

    # Allowed recorded verb normalizes to parent claude_session_id -> no forged_session
    learn_p = {**payload(cwd=wt, use_id="u-learn", command="cluster learning 'note'"), **marker}
    assert run(env, learn_p)[0] == 0
    rec = conn.execute("SELECT claude_session_id, session_id FROM verb_calls"
                       " WHERE tool_use_id = 'u-learn'").fetchone()
    assert (rec["claude_session_id"], rec["session_id"]) == (CLAUDE_SID, SID)
    caller = identity.authenticate(conn, "learning", ["note"], env, cwd=str(wt))
    assert caller.session_id == SID and caller.role == "worker"


@pytest.mark.parametrize("tool", ["Agent", "invoke_subagent", "define_subagent"])
@pytest.mark.parametrize("marker", [
    {"agent_id": "a-1"},
    {"child_conversation_id": "conv-child"},
    {"conversationId": "conv-child", "rootConversationId": CLAUDE_SID},
])
def test_child_refuses_nested_subagent_spawn_in_hook(env, wt, conn, tool, marker):
    session_row(conn, claude_id=CLAUDE_SID)
    p = {**payload(tool=tool, cwd=wt, prompt="nested"), **marker}
    code, _, err = run(env, p)
    assert code == 2 and "subagent_depth_exceeded" in err
    assert events_of(conn, "guard_refused")[-1] == {
        "session_id": SID, "tool": tool, "rule": "subagent_depth_exceeded"}


def test_child_confinement_through_hook(env, wt, conn):
    session_row(conn, claude_id=CLAUDE_SID)
    marker = {"agent_id": "a-1"}
    inside = str(wt / "src" / "ok.py")
    assert run(env, {**payload(tool="Write", cwd=wt, file_path=inside, content="x"),
                     **marker})[0] == 0
    assert run(env, {**payload("PostToolUse", tool="Write", cwd=wt, file_path=inside,
                               content="x"), **marker})[0] == 0
    assert {r["path"] for r in conn.execute("SELECT path FROM touched_paths")} == {"src/ok.py"}

    for tool, kwargs, rule in [
        ("Write", {"file_path": "/etc/bad.txt", "content": "x"}, "write_outside"),
        ("Bash", {"command": "git worktree add /tmp/w"}, "git_worktree"),
        ("Bash", {"command": "git clone https://github.com/o/r /tmp/r"}, "git_clone"),
        ("Bash", {"command": "claude -p hi"}, "claude_child"),
    ]:
        code, _, err = run(env, {**payload(tool=tool, cwd=wt, **kwargs), **marker})
        assert code == 2 and rule in err, (tool, kwargs, err)


def _meta(conn, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row is not None else None


def test_subagent_caps_default_turn_session_and_resets(env, wt, conn):
    session_row(conn, claude_id=CLAUDE_SID)

    def spawn(n: int) -> tuple[int, str, str]:
        return run(env, payload(tool="Agent", cwd=wt, use_id=f"u-agent-{n}", prompt=f"job {n}"))

    # 4 spawns allowed in turn 1; async PostToolUse(Agent) at launch must NOT decrement
    for i in range(1, 5):
        assert spawn(i)[0] == 0
        assert run(env, payload("PostToolUse", tool="Agent", cwd=wt, use_id=f"u-agent-{i}",
                                prompt=f"job {i}"))[0] == 0
    assert _meta(conn, f"subagents_turn/{SID}") == "4"
    assert _meta(conn, f"subagents_session/{SID}") == "4"

    # 5th spawn hits max_subagents_per_turn (4) even after PostToolUse(Agent) fired at launch
    code, _, err = spawn(5)
    assert code == 2 and "subagent_cap_exceeded" in err and "max_subagents_per_turn (4)" in err
    assert events_of(conn, "guard_refused")[-1] == {
        "session_id": SID, "tool": "Agent", "rule": "subagent_cap_exceeded"}
    assert _meta(conn, f"subagents_turn/{SID}") == "4"
    assert _meta(conn, f"subagents_session/{SID}") == "4"

    # SubagentStop(a-1) decrements active count once; child Stop(a-1) for the SAME child must
    # NOT double-decrement (4 -> 3, not 4 -> 2)
    assert run(env, {"session_id": CLAUDE_SID, "hook_event_name": "SubagentStop",
                     "agent_id": "a-1", "cwd": str(wt)})[0] == 0
    assert run(env, {"session_id": CLAUDE_SID, "hook_event_name": "Stop",
                     "agent_id": "a-1", "cwd": str(wt)})[0] == 0
    assert _meta(conn, f"subagents_turn/{SID}") == "3"
    assert conn.execute("SELECT state FROM sessions WHERE session_id = ?",
                        (SID,)).fetchone()["state"] == "working"
    assert spawn(5)[0] == 0
    assert _meta(conn, f"subagents_turn/{SID}") == "4"
    assert _meta(conn, f"subagents_session/{SID}") == "5"
    # A duplicate SubagentStop for already-stopped a-1 must not free the new child's slot
    assert run(env, {"session_id": CLAUDE_SID, "hook_event_name": "SubagentStop",
                     "agent_id": "a-1", "cwd": str(wt)})[0] == 0
    assert _meta(conn, f"subagents_turn/{SID}") == "4"
    assert spawn(6)[0] == 2

    # Child Stop for a distinct child (a-2) decrements once and keeps parent working (not idle)
    assert run(env, {"session_id": CLAUDE_SID, "hook_event_name": "Stop",
                     "agent_id": "a-2", "cwd": str(wt)})[0] == 0
    assert run(env, {"session_id": CLAUDE_SID, "hook_event_name": "SubagentStop",
                     "agent_id": "a-2", "cwd": str(wt)})[0] == 0
    assert conn.execute("SELECT state FROM sessions WHERE session_id = ?",
                        (SID,)).fetchone()["state"] == "working"
    assert _meta(conn, f"subagents_turn/{SID}") == "3"
    assert spawn(6)[0] == 0
    assert _meta(conn, f"subagents_session/{SID}") == "6"

    # Parent Stop moves parent to idle and resets turn count to 0 -> 4 more spawns (7..10)
    assert run(env, {"session_id": CLAUDE_SID, "hook_event_name": "Stop",
                     "cwd": str(wt)})[0] == 0
    assert conn.execute("SELECT state FROM sessions WHERE session_id = ?",
                        (SID,)).fetchone()["state"] == "idle"
    assert _meta(conn, f"subagents_turn/{SID}") == "0"
    assert _meta(conn, f"subagents_stopped/{SID}") is None
    for i in range(7, 11):
        assert spawn(i)[0] == 0
    assert _meta(conn, f"subagents_turn/{SID}") == "4"
    assert _meta(conn, f"subagents_session/{SID}") == "10"

    # UserPromptSubmit resets turn count to 0 -> spawns 11 & 12 succeed
    assert run(env, {"session_id": CLAUDE_SID, "hook_event_name": "UserPromptSubmit",
                     "cwd": str(wt)})[0] == 0
    assert _meta(conn, f"subagents_turn/{SID}") == "0"
    assert spawn(11)[0] == 0
    assert spawn(12)[0] == 0
    assert _meta(conn, f"subagents_session/{SID}") == "12"

    # Even after parent Stop resets turn count to 0, 13th spawn hits max_subagents_per_session
    assert run(env, {"session_id": CLAUDE_SID, "hook_event_name": "Stop",
                     "cwd": str(wt)})[0] == 0
    assert _meta(conn, f"subagents_turn/{SID}") == "0"
    code, _, err = spawn(13)
    assert (code == 2 and "subagent_cap_exceeded" in err
            and "max_subagents_per_session (12)" in err)
    assert _meta(conn, f"subagents_session/{SID}") == "12"


def test_subagent_cap_rejects_forked_or_unknown_session_without_consuming_budget(env, wt, conn):
    # Unknown session row: refused and writes nothing to meta
    code, _, err = run(env, payload(tool="Agent", cwd=wt, prompt="job"))
    assert code == 2 and "forged_session" in err
    assert _meta(conn, f"subagents_turn/{SID}") is None
    assert _meta(conn, f"subagents_session/{SID}") is None

    # Live session exists with CLAUDE_SID: forked copy with another session_id (or missing one)
    # is refused and cannot consume the live session's turn or session subagent budget
    session_row(conn, claude_id=CLAUDE_SID)
    forked = {**payload(tool="Agent", cwd=wt, prompt="job"), "session_id": "forked-copy-id"}
    code, _, err = run(env, forked)
    assert code == 2 and "forged_session" in err
    missing_sid = {k: v for k, v in payload(tool="Agent", cwd=wt, prompt="job").items()
                   if k != "session_id"}
    code, _, err = run(env, missing_sid)
    assert code == 2 and "forged_session" in err
    assert _meta(conn, f"subagents_turn/{SID}") is None
    assert _meta(conn, f"subagents_session/{SID}") is None

    # Live session itself still has its full budget intact
    assert run(env, payload(tool="Agent", cwd=wt, prompt="real job"))[0] == 0
    assert _meta(conn, f"subagents_turn/{SID}") == "1"
    assert _meta(conn, f"subagents_session/{SID}") == "1"


def test_subagent_caps_custom_manifest_overrides(env, wt, conn, cluster_home, tmp_path):
    import shutil

    src = tmp_path / "custom-bundle"
    shutil.copytree(harness.DEFAULT_BUNDLE_DIR, src)
    manifest = json.loads((src / "manifest.json").read_text())
    manifest["name"] = "capped"
    manifest["version"] = "1"
    manifest["roles"]["worker"]["max_subagents_per_turn"] = 2
    manifest["roles"]["worker"]["max_subagents_per_session"] = 3
    (src / "manifest.json").write_text(json.dumps(manifest))
    harness.add(src, cluster_home)

    session_row(conn, claude_id=CLAUDE_SID)
    with db.write(conn):
        conn.execute("UPDATE sessions SET bundle = 'capped@1' WHERE session_id = ?", (SID,))

    def spawn(n: int) -> tuple[int, str, str]:
        return run(env, payload(tool="Agent", cwd=wt, use_id=f"u-c-{n}", prompt=f"job {n}"))

    assert spawn(1)[0] == 0
    assert spawn(2)[0] == 0
    code, _, err = spawn(3)
    assert code == 2 and "subagent_cap_exceeded" in err and "max_subagents_per_turn (2)" in err

    # Parent Stop resets turn counter; 3rd session spawn succeeds, 4th hits session cap (3)
    assert run(env, {"session_id": CLAUDE_SID, "hook_event_name": "Stop",
                     "cwd": str(wt)})[0] == 0
    assert spawn(3)[0] == 0
    assert run(env, {"session_id": CLAUDE_SID, "hook_event_name": "Stop",
                     "cwd": str(wt)})[0] == 0
    code, _, err = spawn(4)
    assert (code == 2 and "subagent_cap_exceeded" in err
            and "max_subagents_per_session (3)" in err)
