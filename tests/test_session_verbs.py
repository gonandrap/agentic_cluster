"""Step 10: session verbs, authenticated by the hook's verb record (design 2.2, 3.7)"""

import io
import json
import subprocess
from pathlib import Path

import pytest
import verbworld as w
from fakes import fake_gh as fg
from gitfix import clean_git_env

from cluster import db, hook, lead_verbs, machines


@pytest.fixture(autouse=True)
def no_session_env(monkeypatch):
    for name in ("CLUSTER_SESSION", "CLUSTER_ROLE", "CLUSTER_BRANCH"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def as_(conn, cli):
    w.world(conn)
    return w.caller(conn, cli)


def refusals(conn):
    return [(e["session_id"], e["rule"]) for e in w.events_of(conn, "guard_refused")]


# -- identity ---------------------------------------------------------------------------------


def test_no_record_inside_a_session_is_refused_and_recorded(as_, cli, conn, monkeypatch):
    monkeypatch.setenv("CLUSTER_SESSION", w.LEAD)
    code, out = cli("learning", "x")
    assert (code, out["error"]) == (1, "no_verb_record")
    assert refusals(conn) == [(None, "verb_no_verb_record")]


def test_no_record_outside_a_session_is_refused_for_a_session_verb(as_, cli):
    assert cli("ask", "why")[1]["error"] == "no_verb_record"
    assert cli("task", "cancel", w.T1)[1]["error"] == "no_verb_record"


def test_a_record_serves_one_call_only(as_, conn, cli):
    w.record(conn, w.LEAD, "learning", "x")
    assert cli("learning", "x")[0] == 0
    code, out = cli("learning", "x")
    assert (code, out["error"]) == (1, "no_verb_record")
    assert len(w.events_of(conn, "learning")) == 1


def test_a_replayed_record_is_refused(as_, conn, cli):
    use = w.record(conn, w.LEAD, "learning", "x")
    assert cli("learning", "x")[0] == 0
    with db.write(conn):  # the same tool call recorded again: the row is already consumed
        conn.execute("UPDATE verb_calls SET created_at = ? WHERE tool_use_id = ?",
                     (db.now(), use))
    assert cli("learning", "x")[1]["error"] == "no_verb_record"


def test_a_forked_claude_session_is_refused_and_its_record_consumed(as_, conn, cli):
    w.record(conn, w.WORKER, "learning", "x", claude="claude-someone-else")
    code, out = cli("learning", "x")
    assert (code, out["error"]) == (1, "forged_session")
    assert refusals(conn) == [(w.WORKER, "verb_forged_session")]
    assert conn.execute("SELECT consumed_at FROM verb_calls").fetchone()[0] is not None


def test_a_record_for_an_unknown_or_ended_session_is_refused(as_, conn, cli):
    w.record(conn, "s-nobody00", "learning", "x")
    assert cli("learning", "x")[1]["error"] == "unknown_session"
    with db.write(conn):
        machines.move_session(conn, w.WORKER, "working", "ended")
    w.record(conn, w.WORKER, "learning", "y")
    assert cli("learning", "y")[1]["error"] == "unknown_session"


def test_a_stale_record_is_refused(as_, conn, cli):
    w.record(conn, w.LEAD, "learning", "x", at=db.now() - 31)
    assert cli("learning", "x")[1]["error"] == "no_verb_record"


def test_a_record_for_another_command_is_refused(as_, conn, cli):
    w.record(conn, w.LEAD, "learning", "x")
    assert cli("learning", "y")[1]["error"] == "no_verb_record"


def test_the_environment_never_names_the_caller(as_, conn, cli, monkeypatch):
    """A worker's process claiming to be the lead is refused: the hint only detects a
    mismatch with the record (under --bg the process inherits the daemon's environment)"""
    monkeypatch.setenv("CLUSTER_SESSION", w.LEAD)
    monkeypatch.setenv("CLUSTER_ROLE", "lead")
    w.record(conn, w.WORKER, "task", "cancel", w.T2)
    code, out = cli("task", "cancel", w.T2)
    assert (code, out["error"]) == (1, "forged_session")
    assert w.state(conn, "tasks", "task_id", w.T2) == "running"
    # the record is consumed: a replay finds nothing
    monkeypatch.delenv("CLUSTER_SESSION")
    assert cli("task", "cancel", w.T2)[1]["error"] == "no_verb_record"


def test_the_role_comes_from_the_record_not_the_environment(as_, conn, cli, monkeypatch):
    monkeypatch.setenv("CLUSTER_ROLE", "lead")
    w.record(conn, w.WORKER, "task", "cancel", w.T2)
    code, out = cli("task", "cancel", w.T2)
    assert (code, out["error"], out["role"]) == (1, "role_refused", "worker")


def test_identical_commands_of_two_sessions_are_refused_whatever_the_hint(as_, conn, cli,
                                                                          monkeypatch):
    """The process hint never picks a record: two identical records of sessions with no
    directory to tell them apart are ambiguous, and the refusal consumes both"""
    w.record(conn, w.WORKER, "learning", "same")
    w.record(conn, w.INTEGRATOR, "learning", "same")
    assert cli("learning", "same")[1]["error"] == "ambiguous_verb_record"
    assert conn.execute("SELECT COUNT(*) FROM verb_calls WHERE consumed_at IS NULL"
                        ).fetchone()[0] == 0
    w.record(conn, w.WORKER, "learning", "same")
    w.record(conn, w.INTEGRATOR, "learning", "same")
    monkeypatch.setenv("CLUSTER_SESSION", w.INTEGRATOR)
    assert cli("learning", "same")[1]["error"] == "ambiguous_verb_record"
    assert w.events_of(conn, "learning") == []


def test_the_hook_record_authenticates_the_verb(as_, conn, cli, cluster_home, tmp_path):
    """End to end: PreToolUse writes the record from the real payload; the verb consumes it"""
    clone = cluster_home / "clusters" / w.CID / "clone"
    clone.mkdir(parents=True)
    env = {"CLUSTER_ROLE": "lead", "CLUSTER_SESSION": w.LEAD, "CLUSTER_HOME": str(cluster_home),
           "CLUSTER_BRANCH": f"cluster/{w.CID}", "HOME": str(tmp_path / "home")}
    payload = {"session_id": w.claude_id(w.LEAD), "hook_event_name": "PreToolUse",
               "tool_name": "Bash", "tool_use_id": "toolu_hook", "cwd": str(clone),
               "tool_input": {"command": "cluster learning 'pin the schema' --json"}}
    out, err = io.StringIO(), io.StringIO()
    assert hook.run([], json.dumps(payload), env, out, err) == 0, err.getvalue()
    code, res = cli("learning", "pin the schema")
    assert code == 0
    row = conn.execute("SELECT issuer FROM commands WHERE command_id = 'toolu_hook'").fetchone()
    assert row["issuer"] == w.LEAD


ROLE_CASES = [
    (("task", "cancel", w.T2), {"lead"}),
    (("edge", "drop", "e-00000000", "--reason", "x"), {"lead"}),
    (("complete", "--summary", "done"), {"lead"}),
    (("claim", "q-00000000"), {"lead"}),
    (("escalate", "q-00000000"), {"lead"}),
    (("answer", "q-00000000", "yes"), {"lead"}),
    (("ask", "why"), {"lead", "worker", "integrator"}),
    (("delivered", "--pr", "1"), {"worker", "integrator"}),
    (("review", "1", "--pass", "--notes", "ok"), {"reviewer"}),
    (("send", "lead", "hi"), {"lead", "worker", "integrator"}),
]
SESSIONS = {"lead": w.LEAD, "worker": w.WORKER, "integrator": w.INTEGRATOR,
            "reviewer": w.REVIEWER}


@pytest.mark.parametrize("args,allowed", ROLE_CASES, ids=[c[0][0] for c in ROLE_CASES])
def test_each_verb_refuses_the_roles_it_does_not_allow(as_, conn, args, allowed):
    for role, sid in SESSIONS.items():
        if role in allowed:
            continue
        code, out = as_(sid, *args)
        assert (code, out["error"], out["role"]) == (1, "role_refused", role), (role, out)
    assert {r for _, r in refusals(conn)} <= {"verb_role"}


def test_learning_from_every_role(as_, conn):
    for sid in SESSIONS.values():
        assert as_(sid, "learning", f"lesson from {sid}")[0] == 0
    assert [e["session_id"] for e in w.events_of(conn, "learning")] == list(SESSIONS.values())


# -- lead verbs -------------------------------------------------------------------------------


def test_task_new_with_dependency_and_overrides(as_, conn):
    code, out = as_(w.LEAD, "task", "new", "--title", "api", "--brief", "build it",
                    "--depends-on", w.T1, "--model", "haiku", "--effort", "low")
    assert code == 0 and out["state"] == "pending" and len(out["edges"]) == 1
    tid = out["task_id"]
    assert out["branch"] == f"work/{w.CID}/{tid}" and "main" not in out["branch"]
    assert lead_verbs.task_overrides(conn, tid) == {"model": "haiku", "effort": "low"}
    created = [e for e in w.events_of(conn, "task_state") if e["task_id"] == tid]
    assert created[0]["to"] == "pending" and created[0]["reason"] == "created"
    cmd = conn.execute("SELECT issuer, verb, state FROM commands WHERE verb = 'task new'"
                       ).fetchone()
    assert tuple(cmd) == (w.LEAD, "task new", "applied")


def test_task_new_refusals(as_, conn):
    assert as_(w.LEAD, "task", "new", "--title", "x", "--brief", "y", "--depends-on",
               "t-nothere0")[1]["error"] == "bad_args"
    assert as_(w.LEAD, "task", "new", "--title", "x", "--brief", "y",
               "--effort", "extreme")[1]["error"] == "bad_args"
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 2
    with db.write(conn):
        machines.move_order(conn, w.ORDER, "running", "paused")
    assert as_(w.LEAD, "task", "new", "--title", "x", "--brief", "y")[1]["error"] == (
        "invalid_state")


def test_edge_add_refuses_a_cycle_and_edge_drop_only_observed(as_, conn):
    code, out = as_(w.LEAD, "edge", "add", w.T2, w.T1)
    assert code == 0
    code, cyc = as_(w.LEAD, "edge", "add", w.T1, w.T2)
    assert (code, cyc["error"]) == (1, "cycle")
    assert as_(w.LEAD, "edge", "drop", out["edge_id"], "--reason", "x")[1]["error"] == (
        "invalid_state")
    with db.write(conn):
        conn.execute("INSERT INTO edges (edge_id, project, kind, from_type, from_id, to_type,"
                     " to_id, state, created_at) VALUES ('e-0000obs1', 'p', 'observed', 'task',"
                     " ?, 'task', ?, 'active', 1)", (w.T1, w.T2))
    code, out = as_(w.LEAD, "edge", "drop", "e-0000obs1", "--reason", "different files")
    assert (code, out["state"]) == (0, "dropped")
    assert w.events_of(conn, "edge_dropped")[-1]["reason"] == "lead_override"


def test_task_cancel_withdraws_its_question(as_, conn):
    code, q = as_(w.WORKER, "ask", "which table?")
    assert code == 0
    code, out = as_(w.LEAD, "task", "cancel", w.T1)
    assert (code, out["withdrawn"]) == (0, [q["question_id"]])
    assert w.state(conn, "tasks", "task_id", w.T1) == "cancelled"
    assert w.state(conn, "questions", "question_id", q["question_id"]) == "withdrawn"
    assert as_(w.LEAD, "task", "cancel", w.T1)[1]["error"] == "invalid_state"


def test_complete_refused_while_tasks_live_then_legal_again_after_feedback(as_, conn):
    code, out = as_(w.LEAD, "complete", "--summary", "done")
    assert (code, out["error"], sorted(out["live_tasks"])) == (1, "invalid_state", [w.T1, w.T2])
    with db.write(conn):
        machines.move_task(conn, w.T1, "running", "cancelled")
        machines.move_task(conn, w.T2, "running", "failed")
    code, out = as_(w.LEAD, "complete", "--summary", "shipped the api")
    assert (code, out["state"]) == (0, "finishing")
    assert lead_verbs.completion_summary(conn, w.ORDER) == "shipped the api"
    assert as_(w.LEAD, "complete", "--summary", "again")[1]["error"] == "invalid_state"
    with db.write(conn):  # feedback review sends it back
        machines.move_order(conn, w.ORDER, "finishing", "running", reason="feedback")
    assert as_(w.LEAD, "complete", "--summary", "fixed review")[0] == 0
    assert lead_verbs.completion_summary(conn, w.ORDER) == "fixed review"


FLAT = "x" * 301


@pytest.mark.parametrize("summary", [
    "Shipped it. ## How to validate in production: run it",   # the flattened real case
    "Done.\nSee below. ### Heading after text",
    "Done.\n\nSteps ###### Six",
    "Done.\tthen\t##\tTabbed heading",                      # a tab after `##`
    "> quoted text ## heading after it",
    "- item text ## heading after it",
    "```x``` Done. ## How to validate: x",                   # an inline span, not a fence
    "Run `make. ## How to validate: x",                      # an unclosed span is literal
    "Uses ``a`` then ` and later. ## How to validate: x",
])
def test_summary_problem_refuses_a_heading_after_text(summary):
    problem = lead_verbs.summary_problem(summary)
    assert problem and "heading is not on its own line" in problem and "single-quoted" in problem


def test_summary_problem_refuses_a_long_single_line_with_its_own_message():
    problem = lead_verbs.summary_problem(FLAT)
    assert problem and "break it into lines" in problem and "heading" not in problem


@pytest.mark.parametrize("summary", [
    "Done.\n\n## How to validate in production\n\nRun it.",
    "   ### indented heading\n> ## quoted heading\n#### deep",
    "- ## H\n1. ## H\n2) ### H\n* > ## H",                  # headings nested in list items
    "| # | Task | PR |\n|---|---|---|\n| 1 | x ## y | 3 |",   # table rows
    "issue # 12 and make test # quick",                      # a single `#` mid-line
    "an escaped \\# x and a\\## y",
    "    make  # c\n    foo ## bar\n\tbaz ## qux",           # indented code
    "Uses `x ## y` and ``a ## b`` in code spans",
    "```bash\necho hi # comment\nfoo ## bar\n```\nafter",
    "~~~\nx ## y\n~~~~\n## real",
    "- step:\n      ```sh\n      run ## it\n      ```\n- next",   # a fence nested in a list item
    "Ported to C# and F# today",
    "Fixes #123, a ##-style rule, #x and a trailing ##",
    "See https://example.invalid/doc#section and a#b",
    "x" * 300,
    "x" * 400 + "\nsecond line",
    "short one-line summary",
])
def test_summary_problem_allows_legitimate_text(summary):
    assert lead_verbs.summary_problem(summary) is None


def test_complete_refuses_a_flattened_summary_and_changes_nothing(as_, conn):
    with db.write(conn):
        machines.move_task(conn, w.T1, "running", "cancelled")
        machines.move_task(conn, w.T2, "running", "cancelled")
    code, out = as_(w.LEAD, "complete", "--summary", "Done. ## How to validate in production")
    assert (code, out["error"]) == (2, "bad_args")
    assert "single-quoted" in out["detail"] and "own line" in out["detail"]
    assert w.state(conn, "orders", "order_id", w.ORDER) == "running"
    assert lead_verbs.completion_summary(conn, w.ORDER) is None
    assert as_(w.LEAD, "complete", "--summary", FLAT)[1]["error"] == "bad_args"
    fixed = "Done.\n\n## How to validate in production\n\nRun it."
    assert as_(w.LEAD, "complete", "--summary", fixed)[0] == 0
    assert lead_verbs.completion_summary(conn, w.ORDER) == fixed


def test_complete_refused_behind_a_pending_pause(as_, conn):
    with db.write(conn):
        machines.move_task(conn, w.T1, "running", "cancelled")
        machines.move_task(conn, w.T2, "running", "cancelled")
        conn.execute("INSERT INTO commands (command_id, verb, issuer, order_id, mode, args,"
                     " args_hash, state, created_at) VALUES ('c-p', 'pause', 'client', ?, 'A',"
                     " '{}', 'h', 'pending', 1)", (w.ORDER,))
    out = as_(w.LEAD, "complete", "--summary", "x")[1]
    assert (out["error"], out["projected"]) == ("invalid_state", "paused")


def test_complete_refused_while_client_feedback_is_on_its_way(as_, conn):
    with db.write(conn):
        machines.move_task(conn, w.T1, "running", "cancelled")
        machines.move_task(conn, w.T2, "running", "cancelled")
        conn.execute("INSERT INTO commands (command_id, verb, issuer, order_id, mode, args,"
                     " args_hash, state, created_at) VALUES ('c-f', 'feedback', 'client', ?,"
                     " 'A', ?, 'h', 'pending', 1)",
                     (w.ORDER, json.dumps({"order_id": w.ORDER, "kind": "review", "text": "x"})))
    out = as_(w.LEAD, "complete", "--summary", "x")[1]
    assert out["error"] == "invalid_state" and "client review feedback" in out["detail"]
    with db.write(conn):  # applied: now it is mail the lead has not read yet
        conn.execute("UPDATE commands SET state = 'applied' WHERE command_id = 'c-f'")
        conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                     " VALUES (?, NULL, 'client', 'more cases', 1)", (w.ORDER,))
    assert as_(w.LEAD, "complete", "--summary", "x")[1]["error"] == "invalid_state"
    with db.write(conn):
        conn.execute("UPDATE messages SET delivered_at = 2, via = 'hook'")
    mid = conn.execute("SELECT id FROM messages").fetchone()[0]
    # delivered is not handled: complete must say what was done about it
    code, out = as_(w.LEAD, "complete", "--summary", "x")
    assert (code, out["error"], out["feedback_ids"]) == (2, "bad_args", [mid])
    assert f"message ids {mid}" in out["detail"] and "--feedback-handled" in out["detail"]
    code, out = as_(w.LEAD, "complete", "--summary", "x", "--feedback-handled",
                    "more cases: added to task t-3")
    assert code == 0, out
    [ev] = [e for e in w.events_of(conn, "cluster_state") if e.get("reason") == "complete"]
    assert (ev["feedback_ids"], ev["feedback_handled"]) == (
        [mid], "more cases: added to task t-3")
    assert lead_verbs.completion_feedback(conn, w.ORDER) == ["more cases: added to task t-3"]
    # the next round starts clean: feedback already accounted for is not asked about again
    with db.write(conn):
        machines.move_order(conn, w.ORDER, "finishing", "running", reason="feedback")
    assert as_(w.LEAD, "complete", "--summary", "y")[0] == 0


def test_complete_local_guard_refuses_zero_commits_ahead_and_allows_when_ahead(
        as_, conn, tmp_path, monkeypatch):
    from gitfix import make_remote

    from cluster import clones, gitcmd

    bare = make_remote(tmp_path / "remote.git", "main")
    with db.write(conn):
        conn.execute("UPDATE orders SET state = 'starting', default_branch = 'main'"
                     " WHERE order_id = ?", (w.ORDER,))
    made = clones.setup_clone(conn, w.ORDER, str(bare), config=tmp_path / "claude.json",
                              install_roles=lambda _t: None)
    with db.write(conn):
        machines.move_order(conn, w.ORDER, "starting", "running")
        machines.move_task(conn, w.T1, "running", "cancelled")
        machines.move_task(conn, w.T2, "running", "cancelled")

    # Guard must never run `git fetch` (local refs only).
    real_git_run = gitcmd.run
    seen_subcmds: list[str] = []

    def spy_git_run(*args, **kw):
        if args:
            seen_subcmds.append(args[0])
        return real_git_run(*args, **kw)

    monkeypatch.setattr(gitcmd, "run", spy_git_run)

    # 1. cluster/<id> == origin/main: refused locally with clear guidance
    code, out = as_(w.LEAD, "complete", "--summary", "nothing changed")
    assert (code, out["error"]) == (1, "invalid_state")
    assert "no commits ahead" in out["detail"]
    assert "cancel" in out["detail"] and "cluster task new" in out["detail"]
    assert w.state(conn, "orders", "order_id", w.ORDER) == "running"
    assert "fetch" not in seen_subcmds

    # 2. origin/main advanced ahead of cluster/<id>: still refused locally
    work = tmp_path / "work"
    _git("clone", "-q", "-b", "main", str(bare), str(work))
    (work / "upstream.txt").write_text("main moved\n")
    _git("add", "-A", cwd=work)
    _git("commit", "-q", "-m", "advance main", cwd=work)
    _git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=work)
    real_git_run("fetch", "-q", "origin", cwd=made.path)
    seen_subcmds.clear()
    code, out = as_(w.LEAD, "complete", "--summary", "still nothing")
    assert (code, out["error"]) == (1, "invalid_state")
    assert "no commits ahead" in out["detail"]
    assert "fetch" not in seen_subcmds

    # 3. An existing main_pr bypasses the local guard (e.g. feedback round)
    with db.write(conn):
        conn.execute("UPDATE orders SET main_pr = 42 WHERE order_id = ?", (w.ORDER,))
    code, out = as_(w.LEAD, "complete", "--summary", "feedback round")
    assert (code, out["state"]) == (0, "finishing")
    with db.write(conn):
        machines.move_order(conn, w.ORDER, "finishing", "running", reason="feedback")
        conn.execute("UPDATE orders SET main_pr = NULL WHERE order_id = ?", (w.ORDER,))

    # 4. Commits on cluster/<id> ahead of origin/main: complete succeeds
    _git("checkout", "-q", "-b", made.branch, f"origin/{made.branch}", cwd=work)
    (work / "feature.txt").write_text("real work\n")
    _git("add", "-A", cwd=work)
    _git("commit", "-q", "-m", "feature commit", cwd=work)
    _git("push", "-q", "origin", f"HEAD:refs/heads/{made.branch}", cwd=work)
    real_git_run("fetch", "-q", "origin", cwd=made.path)
    seen_subcmds.clear()
    code, out = as_(w.LEAD, "complete", "--summary", "shipped feature")
    assert (code, out["state"]) == (0, "finishing")
    assert "fetch" not in seen_subcmds


# -- delivered and review ---------------------------------------------------------------------


def _git(*args: str, cwd: Path | None = None) -> None:
    subprocess.run(["git", *fg.GIT_ID, *args], cwd=cwd, env=clean_git_env(), check=True,
                   capture_output=True)


@pytest.fixture
def remote(fake_gh, tmp_path):
    bare = fg.init_remote(tmp_path / "remote.git")
    work = tmp_path / "work"
    _git("clone", "-q", str(bare), str(work))
    _git("push", "-q", "origin", f"HEAD:refs/heads/cluster/{w.CID}", cwd=work)
    for branch in (w.BRANCH1, w.BRANCH2, "work/other/t-x"):
        _git("checkout", "-q", "-B", branch, "origin/main", cwd=work)
        (work / f"{branch.replace('/', '_')}.txt").write_text(branch)
        _git("add", "-A", cwd=work)
        _git("commit", "-q", "-m", branch, cwd=work)
        _git("push", "-q", "origin", f"HEAD:refs/heads/{branch}", cwd=work)
    fake_gh.add_repo("o/r", bare)
    with fake_gh.state.data() as data:
        for base, head in ((f"cluster/{w.CID}", w.BRANCH1), ("main", w.BRANCH1),
                           (f"cluster/{w.CID}", "work/other/t-x"),
                           (f"cluster/{w.CID}", w.BRANCH2)):
            fg.pr_create(data, ["--repo", "o/r", "--base", base, "--head", head,
                                "--title", "t", "--body", "b"])
    return fake_gh


def test_delivered_checks_base_and_head_then_queues(as_, conn, remote):
    code, out = as_(w.WORKER, "delivered", "--pr", "2")  # based on main
    assert (code, out["error"], out["base"]) == (1, "pr_mismatch", "main")
    assert as_(w.WORKER, "delivered", "--pr", "3")[1]["error"] == "pr_mismatch"  # not its head
    assert as_(w.WORKER, "delivered", "--pr", "4")[1]["error"] == "pr_mismatch"  # T2's branch
    assert as_(w.WORKER, "delivered", "--pr", "99")[1]["error"] == "unknown_pr"
    assert w.state(conn, "tasks", "task_id", w.T1) == "running"
    code, out = as_(w.WORKER, "delivered", "--pr", "1")
    assert (code, out["state"]) == (0, "in_queue")
    t = conn.execute("SELECT pr, delivered_at FROM tasks WHERE task_id = ?", (w.T1,)).fetchone()
    assert t["pr"] == 1 and t["delivered_at"] is not None
    pr = conn.execute("SELECT * FROM prs WHERE number = 1").fetchone()
    assert (pr["state"], pr["base"], pr["task_id"], pr["review_state"]) == (
        "open", f"cluster/{w.CID}", w.T1, "none")
    assert pr["head_sha"] and w.events_of(conn, "pr_opened")[0]["pr"] == 1
    assert as_(w.WORKER, "delivered", "--pr", "1")[1]["error"] == "invalid_state"


def test_integrator_redelivers_a_repaired_pr(as_, conn, remote):
    with db.write(conn):
        machines.move_task(conn, w.T2, "running", "in_queue", sets={"pr": 4,
                                                                   "delivered_at": 5.0})
        machines.move_task(conn, w.T2, "in_queue", "repair")
        conn.execute("INSERT INTO prs (order_id, number, task_id, base, state, review_state,"
                     " created_at, updated_at) VALUES (?, 4, ?, ?, 'open', 'fail', 1, 1)",
                     (w.ORDER, w.T2, f"cluster/{w.CID}"))
    code, out = as_(w.INTEGRATOR, "delivered", "--pr", "4")
    assert (code, out["state"]) == (0, "in_queue")
    assert conn.execute("SELECT delivered_at FROM tasks WHERE task_id = ?",
                        (w.T2,)).fetchone()[0] == 5.0  # keeps its place in the queue
    assert not w.events_of(conn, "pr_opened")


def _assign(conn, reviewer=w.REVIEWER):
    with db.write(conn):
        conn.execute("INSERT INTO prs (order_id, number, task_id, base, state, review_state,"
                     " reviewer_session_id, created_at, updated_at) VALUES (?, 7, ?, ?, 'open',"
                     " 'assigned', ?, 1, 1)", (w.ORDER, w.T1, f"cluster/{w.CID}", reviewer))


def test_review_only_from_the_assigned_reviewer_once(as_, conn):
    _assign(conn, reviewer="s-otherrev")
    w.add_session(conn, "s-otherrev", "reviewer")
    assert as_(w.REVIEWER, "review", "7", "--fail", "--notes", "x")[1]["error"] == (
        "role_refused")
    code, out = as_("s-otherrev", "review", "7", "--fail", "--notes", "a.py:3 drops rows")
    assert (code, out["review_state"]) == (0, "fail")
    pr = conn.execute("SELECT review_state, review_notes FROM prs WHERE number = 7").fetchone()
    assert tuple(pr) == ("fail", "a.py:3 drops rows")
    assert as_("s-otherrev", "review", "7", "--pass", "--notes", "ok")[1]["error"] == (
        "state_changed")
    assert as_(w.REVIEWER, "review", "8", "--pass", "--notes", "ok")[1]["error"] == "unknown_pr"


def test_review_pass(as_, conn):
    _assign(conn)
    assert as_(w.REVIEWER, "review", "7", "--pass", "--notes", "fine")[0] == 0
    assert conn.execute("SELECT review_state FROM prs").fetchone()[0] == "pass"


# -- messages ---------------------------------------------------------------------------------


def _messages(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT to_session_id, sender, body FROM messages ORDER BY id")]


def test_message_routing(as_, conn, cli):
    assert as_(w.LEAD, "task", "send", w.T1, "use the v2 api")[0] == 0
    assert as_(w.LEAD, "send", w.INTEGRATOR, "rebase please")[0] == 0
    assert as_(w.WORKER, "send", "lead", "blocked on CI")[0] == 0
    assert _messages(conn) == [(w.WORKER, w.LEAD, "use the v2 api"),
                               (w.INTEGRATOR, w.LEAD, "rebase please"),
                               (None, w.WORKER, "blocked on CI")]
    refused = [as_(w.LEAD, "send", w.REVIEWER, "x"), as_(w.LEAD, "send", w.LEAD, "x"),
               as_(w.WORKER, "send", w.INTEGRATOR, "x"), as_(w.WORKER, "send", "client", "x")]
    assert [o["error"] for _, o in refused] == ["message_refused"] * 4
    assert as_(w.REVIEWER, "send", "lead", "x")[1]["error"] == "role_refused"
    # a worker of another order is not the lead's
    import rows
    rows.order(conn, "o-2", state="running", cluster_id="k-0000000b")
    w.add_task(conn, "t-00000009", order_id="o-2", cluster_id="k-0000000b")
    w.add_session(conn, "s-foreign0", "worker", order_id="o-2", task_id="t-00000009")
    assert as_(w.LEAD, "task", "send", "t-00000009", "x")[1]["error"] == "unknown_task"
    assert as_(w.LEAD, "send", "s-foreign0", "x")[1]["error"] == "message_refused"
    assert len(_messages(conn)) == 3


def test_task_send_needs_a_live_session(as_, conn):
    with db.write(conn):
        machines.move_session(conn, w.WORKER, "working", "lost")
    assert as_(w.LEAD, "task", "send", w.T1, "x")[1]["error"] == "message_refused"


def test_client_send_reaches_the_lead(as_, conn, cli):
    code, out = cli("send", w.ORDER, "please prioritise auth", "--command-id", "c-1")
    assert (code, out["to"]) == (0, "lead")
    assert cli("send", w.ORDER, "please prioritise auth", "--command-id", "c-1")[1]["duplicate"]
    assert _messages(conn) == [(None, "client", "please prioritise auth")]
    assert cli("send", w.ORDER, "x")[1]["error"] == "bad_args"  # no --command-id
    assert cli("send", "o-none", "x", "--command-id", "c-2")[1]["error"] == "unknown_order"


def test_inbox_hands_over_new_messages_once(as_, conn, capsys):
    from cluster import session_verbs

    as_(w.LEAD, "task", "send", w.T1, "first")
    as_(w.LEAD, "task", "send", w.T1, "second")

    def inbox(sid):
        w.record(conn, sid, "inbox")
        capsys.readouterr()
        assert session_verbs.run("inbox", ["--json"]) == 0
        return json.loads(capsys.readouterr().out)

    out = inbox(w.WORKER)
    assert [m["body"] for m in out["new"]] == ["first", "second"] and out["recent"] == []
    assert {r["via"] for r in conn.execute("SELECT via FROM messages")} == {"inbox"}
    out = inbox(w.WORKER)
    assert out["new"] == [] and [m["body"] for m in out["recent"]] == ["first", "second"]
    assert inbox(w.LEAD)["new"] == []
    w.record(conn, w.REVIEWER, "inbox")
    assert session_verbs.run("inbox", ["--json"]) == 1
