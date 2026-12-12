"""Each client verb end to end through the CLI (design 2.1, build step 3)"""

import io
import json
import subprocess
import sys

import pytest
import rows

from cluster import db, schema
from cluster.errors import VerbError


def push(cli, order_id="o-1", *extra, project="p", brief="do it"):
    return cli("push", "--order-id", order_id, "--project", project, "--repo", "acme/app",
               "--default-branch", "main", "--title", f"title {order_id}", "--brief", brief, *extra)


def ok_push(cli, order_id="o-1", *extra, **kw):
    code, out = push(cli, order_id, "--ci-check", "ci", *extra, **kw)
    assert code == 0, out
    return out


def all_events(cli):
    code, out = cli("events", "--after", "0", "--limit", "1000")
    assert code == 0
    return out["events"]


# push


def test_push_lands_held_with_accepted_event(cli, conn):
    out = ok_push(cli)
    assert out["ok"] and out["state"] == "held" and out["contract"] == 1
    assert out["cluster_id"].startswith("k-")
    row = conn.execute("SELECT * FROM orders").fetchone()
    assert (row["state"], row["kind"], row["ci_timeout_min"]) == ("held", "work", 45)
    assert json.loads(row["ci_checks"]) == ["ci"]
    [e] = all_events(cli)
    assert (e["type"], e["state"], e["order_id"], e["cluster_id"]) == (
        "accepted", "held", "o-1", out["cluster_id"])


def test_push_duplicate_and_reused_order_id(cli, conn):
    first = ok_push(cli)
    code, dup = push(cli, "o-1", "--ci-check", "ci")
    assert code == 0 and dup["duplicate"] is True and dup["cluster_id"] == first["cluster_id"]
    code, reused = push(cli, "o-1", "--ci-check", "ci", brief="something else")
    assert code == 1 and reused["error"] == "order_id_reused"
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
    assert [e["type"] for e in all_events(cli)] == ["accepted"]


def test_push_hash_is_of_brief_content_not_path(cli, tmp_path):
    a, b = tmp_path / "a.md", tmp_path / "b.md"
    a.write_text("same brief")
    b.write_text("same brief")
    ok_push(cli, "o-1", brief=f"@{a}")
    code, dup = push(cli, "o-1", "--ci-check", "ci", brief=f"@{b}")
    assert code == 0 and dup["duplicate"]
    code, dup = push(cli, "o-1", "--ci-check", "ci", brief="same brief")
    assert code == 0 and dup["duplicate"]
    b.write_text("changed")
    code, out = push(cli, "o-1", "--ci-check", "ci", brief=f"@{b}")
    assert out["error"] == "order_id_reused"


def test_push_canonicalises_list_order(cli):
    ok_push(cli, "o-1", "--ci-check", "lint")
    code, dup = cli("push", "--order-id", "o-1", "--project", "p", "--repo", "acme/app",
                    "--default-branch", "main", "--title", "title o-1", "--brief", "do it",
                    "--ci-check", "lint", "--ci-check", "ci")
    assert code == 0 and dup["duplicate"]


def test_push_brief_file_limits(cli, tmp_path, conn):
    big = tmp_path / "big.md"
    big.write_bytes(b"x" * (64 * 1024 + 1))
    code, out = push(cli, "o-1", "--ci-check", "ci", brief=f"@{big}")
    assert (code, out["error"]) == (2, "bad_args")
    bad = tmp_path / "bad.md"
    bad.write_bytes(b"\xff\xfe")
    assert push(cli, "o-1", "--ci-check", "ci", brief=f"@{bad}")[1]["error"] == "bad_args"
    missing = tmp_path / "missing.md"
    assert push(cli, "o-1", "--ci-check", "ci", brief=f"@{missing}")[1]["error"] == "bad_args"
    exact = tmp_path / "exact.md"
    exact.write_bytes(b"y" * (64 * 1024))
    ok_push(cli, "o-1", brief=f"@{exact}")
    assert len(conn.execute("SELECT brief FROM orders").fetchone()[0]) == 64 * 1024


def test_push_without_ci_is_rejected_with_event(cli, conn):
    code, out = push(cli, "o-1")
    assert (code, out["error"]) == (1, "no_ci")
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
    [e] = all_events(cli)
    assert (e["type"], e["reason"]) == ("rejected", "no_ci")
    # the test command alone is CI enough
    assert push(cli, "o-1", "--test-cmd", "make test")[0] == 0


@pytest.mark.parametrize("extra", [
    ("--kind", "review"),                       # review without --pr
    ("--pr", "4"),                              # work with --pr
    ("--pr", "0", "--kind", "review"),
    ("--ci-timeout", "0"),
    ("--ci-timeout", "99999999999999999999999"),   # overflow is bad_args, not a crash
    ("--pr", "99999999999999999999999", "--kind", "review"),
    ("--default-branch", "cluster"),            # every cluster branch would contain it
])
def test_push_bad_args(cli, extra):
    code, out = push(cli, "o-1", "--ci-check", "ci", *extra)
    assert (code, out["error"]) == (2, "bad_args")


def test_push_review_order(cli, conn):
    ok_push(cli, "o-1", "--kind", "review", "--pr", "12", "--model", "m", "--effort", "high",
            "--ci-timeout", "10", "--bundle", "default@1")
    row = conn.execute("SELECT * FROM orders").fetchone()
    assert (row["kind"], row["pr"], row["ci_timeout_min"], row["bundle"]) == (
        "review", 12, 10, "default@1")


@pytest.mark.parametrize("ref", ["lean@1", "not a ref"])
def test_push_bad_bundle(cli, conn, ref):
    code, out = push(cli, "o-1", "--ci-check", "ci", "--bundle", ref)
    assert (code, out["error"]) == (1, "bad_bundle")
    [e] = all_events(cli)
    assert (e["type"], e["reason"]) == ("rejected", "bad_bundle")


def test_push_missing_required_flag_is_bad_args(cli):
    code, out = cli("push", "--order-id", "o-1")
    assert (code, out["ok"], out["error"]) == (2, False, "bad_args")


def test_push_rejection_is_stored_once(cli, conn):
    assert push(cli, "o-1")[1]["error"] == "no_ci"
    code, again = push(cli, "o-1")
    assert (code, again["error"], again["duplicate"]) == (1, "no_ci", True)
    assert [e["type"] for e in all_events(cli)] == ["rejected"]  # no second event
    ok_push(cli, "o-1")                                  # corrected push, same order id
    assert [e["type"] for e in all_events(cli)] == ["rejected", "accepted"]


def test_push_dependencies(cli, conn):
    assert push(cli, "a", "--ci-check", "ci", "--depends-on", "a")[1]["error"] == "cycle"
    code, out = push(cli, "a", "--ci-check", "ci", "--depends-on", "nope")
    assert (code, out["error"]) == (2, "bad_args") and "not a pushed order" in out["detail"]
    ok_push(cli, "b")
    ok_push(cli, "a", "--depends-on", "b")
    edges = conn.execute("SELECT from_id, to_id, kind FROM edges").fetchall()
    assert [tuple(e) for e in edges] == [("a", "b", "declared")]
    for dead in ("cancelled", "failed"):
        rows.order(conn, f"d-{dead}", dead)
        code, out = push(cli, f"x-{dead}", "--ci-check", "ci", "--depends-on", f"d-{dead}")
        assert out["error"] == "bad_args" and dead in out["detail"]


def test_push_dependency_in_another_project(cli):
    ok_push(cli, "a", project="p1")
    code, out = push(cli, "b", "--ci-check", "ci", "--depends-on", "a", project="p2")
    assert out["error"] == "bad_args"


def test_push_records_default_branch(cli, conn):
    ok_push(cli, "o-1")
    assert conn.execute("SELECT default_branch FROM orders").fetchone()[0] == "main"


# release


def test_release_and_its_idempotency(cli, conn):
    pushed = ok_push(cli)
    code, out = cli("release", "o-1", "--command-id", "c-1")
    assert code == 0 and out["state"] == "starting" and out["cluster_id"] == pushed["cluster_id"]
    code, dup = cli("release", "o-1", "--command-id", "c-1")
    assert code == 0 and dup["duplicate"] is True and dup["state"] == "starting"
    code, other = cli("release", "o-2", "--command-id", "c-1")
    assert (code, other["error"]) == (1, "command_id_reused")
    code, again = cli("release", "o-1", "--command-id", "c-2")
    assert (code, again["error"], again["state"]) == (1, "state_changed", "starting")
    code, replay = cli("release", "o-1", "--command-id", "c-2")  # the refusal is replayed
    assert (replay["error"], replay["duplicate"]) == ("state_changed", True)
    row = conn.execute("SELECT state, released_at FROM orders").fetchone()
    assert row["state"] == "starting" and row["released_at"] is not None
    states = [(e["from"], e["to"]) for e in all_events(cli) if e["type"] == "cluster_state"]
    assert states == [("held", "starting")]


def test_release_needs_command_id_and_known_order(cli):
    assert cli("release", "o-1")[1]["error"] == "bad_args"
    assert cli("release", "o-9", "--command-id", "c")[1]["error"] == "unknown_order"


# mode A verbs


@pytest.mark.parametrize(("verb", "state", "accepted"), [
    ("cancel", "held", True), ("cancel", "running", True), ("cancel", "ready_for_main", True),
    ("cancel", "merged", False), ("cancel", "failed", False),
    ("pause", "running", True), ("pause", "held", True), ("pause", "paused", False),
    ("pause", "starting", True), ("pause", "finishing", True), ("pause", "ready_for_main", True),
    ("pause", "merged", False),
    ("resume", "paused", True), ("resume", "running", False),
    ("sync", "running", True), ("sync", "ready_for_main", True), ("sync", "held", False),
])
def test_mode_a_verbs_validate_then_record(cli, conn, verb, state, accepted):
    rows.order(conn, "o-1", state)
    code, out = cli(verb, "o-1", "--command-id", "c-1")
    count = conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0]
    if accepted:
        assert code == 0 and out["state"] == "pending" and out["verb"] == verb
        cmd = conn.execute("SELECT * FROM commands").fetchone()
        assert (cmd["mode"], cmd["issuer"], cmd["order_id"]) == ("A", "client", "o-1")
        assert json.loads(cmd["args"]) == {"order_id": "o-1"}
        assert count == 1
    else:
        assert (code, out["error"], out["state"]) == (1, "invalid_state", state)
        cmd = conn.execute("SELECT state, mode FROM commands").fetchone()
        assert count == 1 and tuple(cmd) == ("failed", "A")  # the refusal is stored
    # recording a command never changes the order: the supervisor applies it
    assert conn.execute("SELECT state FROM orders").fetchone()[0] == state


def test_mode_a_duplicate_and_reused(cli, conn):
    rows.order(conn, "o-1", "running")
    rows.order(conn, "o-2", "running")
    assert cli("cancel", "o-1", "--command-id", "c-1")[0] == 0
    code, dup = cli("cancel", "o-1", "--command-id", "c-1")
    assert code == 0 and dup["duplicate"] and dup["state"] == "pending"
    assert cli("cancel", "o-2", "--command-id", "c-1")[1]["error"] == "command_id_reused"
    assert cli("pause", "o-1", "--command-id", "c-1")[1]["error"] == "command_id_reused"
    # a duplicate reports the command's current state once the supervisor applied it
    with db.write(conn):
        conn.execute("UPDATE commands SET state = 'applied' WHERE command_id = 'c-1'")
    assert cli("cancel", "o-1", "--command-id", "c-1")[1]["state"] == "applied"
    assert conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == 1


def test_sync_by_project(cli, conn):
    code, out = cli("sync", "--project", "p", "--command-id", "c-1")
    assert code == 0 and out["order_id"] is None
    assert json.loads(conn.execute("SELECT args FROM commands").fetchone()[0]) == {"project": "p"}
    assert cli("sync", "--command-id", "c-2")[0] == 2
    rows.order(conn, "o-1", "running")
    assert cli("sync", "o-1", "--project", "p", "--command-id", "c-3")[1]["error"] == "bad_args"


def test_pause_then_resume_straight_after(cli, conn):
    rows.order(conn, "o-1", "running")
    assert cli("pause", "o-1", "--command-id", "c-1")[0] == 0
    assert cli("resume", "o-1", "--command-id", "c-2")[0] == 0     # projected: paused
    assert cli("resume", "o-1", "--command-id", "c-3")[1]["error"] == "invalid_state"
    assert cli("pause", "o-1", "--command-id", "c-4")[0] == 0      # projected: running
    assert cli("cancel", "o-1", "--command-id", "c-5")[0] == 0
    out = cli("pause", "o-1", "--command-id", "c-6")[1]
    assert (out["error"], out["state"], out["projected"]) == (
        "invalid_state", "running", "cancelled")


@pytest.mark.parametrize("state", ["ready_for_main", "finishing"])
def test_feedback(cli, conn, state):
    rows.order(conn, "o-1", state, main_pr=9)
    rows.order(conn, "o-2", "running", main_pr=9)
    rows.order(conn, "o-3", "finishing")                       # no PR to main yet
    code, out = cli("feedback", "o-1", "--kind", "review", "--text", "rename x",
                    "--command-id", "c-1")
    assert code == 0 and out["verb"] == "feedback"
    args = json.loads(conn.execute("SELECT args FROM commands").fetchone()[0])
    assert args == {"order_id": "o-1", "kind": "review", "text": "rename x"}
    # review projects the cluster to running, where merged can no longer arrive
    assert cli("feedback", "o-1", "--kind", "merged", "--command-id", "c-2")[1]["error"] == (
        "invalid_state")
    assert cli("feedback", "o-1", "--kind", "review", "--command-id", "c-3")[1]["error"] == (
        "bad_args")
    assert cli("feedback", "o-2", "--kind", "closed", "--command-id", "c-4")[1]["error"] == (
        "invalid_state")
    assert cli("feedback", "o-3", "--kind", "merged", "--command-id", "c-6")[1]["error"] == (
        "invalid_state")
    assert cli("feedback", "o-1", "--kind", "nope", "--command-id", "c-5")[1]["error"] == (
        "bad_args")


@pytest.mark.parametrize("state", ["running", "paused"])
def test_review_feedback_is_accepted_during_a_round(cli, conn, state):
    rows.order(conn, "o-1", state, main_pr=9)
    code, out = cli("feedback", "o-1", "--kind", "review", "--text", "more cases",
                    "--command-id", "c-1")
    assert code == 0 and out["state"] == "pending"
    dup = cli("feedback", "o-1", "--kind", "review", "--text", "more cases",
              "--command-id", "c-1")[1]
    assert dup["duplicate"] and conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == 1
    # merged and closed still need the PR to main to be up for review
    assert cli("feedback", "o-1", "--kind", "closed", "--command-id", "c-2")[1]["error"] == (
        "invalid_state")
    assert conn.execute("SELECT state FROM orders").fetchone()[0] == state


@pytest.mark.parametrize("state", ["held", "starting", "merged", "cancelled", "failed"])
def test_review_feedback_outside_a_round_or_the_pr_is_refused(cli, conn, state):
    rows.order(conn, "o-1", state, main_pr=9)
    out = cli("feedback", "o-1", "--kind", "review", "--text", "x", "--command-id", "c-1")[1]
    assert out["error"] == "invalid_state"


def test_review_feedback_on_a_held_in_place_order_is_still_refused(cli, conn):
    rows.order(conn, "o-1", "ready_for_main", main_pr=9)
    assert cli("pause", "o-1", "--command-id", "c-1")[0] == 0
    out = cli("feedback", "o-1", "--kind", "review", "--text", "x", "--command-id", "c-2")[1]
    assert out["error"] == "order_paused"


def test_feedback_text_from_a_file_or_stdin(cli, conn, tmp_path, monkeypatch):
    rows.order(conn, "o-1", "running", main_pr=9)
    f = tmp_path / "review.md"
    f.write_text("line one\n--not-an-option\n", encoding="utf-8")
    assert cli("feedback", "o-1", "--kind", "review", "--text-file", str(f),
               "--command-id", "c-1")[0] == 0
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"from stdin\n")))
    assert cli("feedback", "o-1", "--kind", "review", "--text-file", "-",
               "--command-id", "c-2")[0] == 0
    texts = [json.loads(r["args"])["text"] for r in conn.execute(
        "SELECT args FROM commands ORDER BY rowid")]
    assert texts == ["line one\n--not-an-option\n", "from stdin\n"]
    # a file's content, not its path, is the idempotency key's input
    assert cli("feedback", "o-1", "--kind", "review", "--text", "line one\n--not-an-option\n",
               "--command-id", "c-1")[1]["duplicate"]


def test_feedback_text_and_text_file_together_or_unreadable(cli, conn, tmp_path):
    rows.order(conn, "o-1", "running", main_pr=9)
    f = tmp_path / "r.md"
    f.write_text("x", encoding="utf-8")
    out = cli("feedback", "o-1", "--kind", "review", "--text", "x", "--text-file", str(f),
              "--command-id", "c-1")[1]
    assert (out["error"], out["detail"]) == ("bad_args", "give --text or --text-file, not both")
    out = cli("feedback", "o-1", "--kind", "review", "--text-file", str(tmp_path / "nope"),
              "--command-id", "c-2")[1]
    assert out["error"] == "bad_args"
    (tmp_path / "big.md").write_bytes(b"a" * (64 * 1024 + 1))
    out = cli("feedback", "o-1", "--kind", "review", "--text-file", str(tmp_path / "big.md"),
              "--command-id", "c-3")[1]
    assert out["error"] == "bad_args"
    assert conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == 0


@pytest.mark.parametrize("kind", ["merged", "closed"])
def test_feedback_merged_or_closed_during_resync(cli, conn, kind):
    rows.order(conn, "o-1", "finishing", main_pr=9)
    assert cli("feedback", "o-1", "--kind", kind, "--command-id", "c-1")[0] == 0


# answer


def test_answer_client_owned_question(cli, conn):
    rows.order(conn, "o-1", "running")
    rows.question(conn, "q-1", owner="client", level=3)
    code, out = cli("answer", "q-1", "use postgres", "--command-id", "c-1")
    assert code == 0 and out["state"] == "answered"
    q = conn.execute("SELECT * FROM questions").fetchone()
    assert (q["state"], q["answer"], q["answered_by"]) == ("answered", "use postgres", "client")
    assert cli("answer", "q-1", "use postgres", "--command-id", "c-1")[1]["duplicate"]
    assert cli("answer", "q-1", "use mysql", "--command-id", "c-1")[1]["error"] == (
        "command_id_reused")
    assert [e["type"] for e in all_events(cli)] == ["answered"]


@pytest.mark.parametrize("asker_live", [True, False])
def test_a_second_client_answer_is_a_follow_up_mailed_to_the_asker(cli, conn, asker_live):
    """Real run: the client answered `wait` to an escalated question, then the real answer
    was refused. It is now a follow-up: the question stays answered"""
    rows.order(conn, "o-1", "running")
    rows.session(conn, "s-asker", "idle" if asker_live else "done")
    rows.question(conn, "q-1", owner="client", level=3)
    assert cli("answer", "q-1", "wait", "--command-id", "c-1")[0] == 0
    code, out = cli("answer", "q-1", "use postgres 16", "--command-id", "c-2")
    assert code == 0 and out["follow_up"] and out["state"] == "answered"
    assert out["to"] == ("s-asker" if asker_live else "lead")
    q = conn.execute("SELECT state, answer FROM questions").fetchone()
    assert tuple(q) == ("answered", "wait")
    [m] = conn.execute("SELECT to_session_id, sender, body FROM messages WHERE sender ="
                       " 'client'").fetchall()
    assert m["to_session_id"] == ("s-asker" if asker_live else None) and m["sender"] == "client"
    assert m["body"] == "Follow-up to your question q-1 from the client:\nuse postgres 16"
    # the lead's notices (sender `supervisor`, never client feedback): of the first answer, and
    # of the follow-up when the asker got it (an ended asker's follow-up is the lead's own mail)
    notices = [r["body"] for r in conn.execute("SELECT body FROM messages WHERE sender ="
                                               " 'supervisor' ORDER BY id")]
    assert len(notices) == (2 if asker_live else 1)
    assert notices[0].startswith("The client answered question q-1, asked by the worker")
    assert out["lead_message_id"] == (3 if asker_live else None)
    assert cli("answer", "q-1", "use postgres 16", "--command-id", "c-2")[1]["duplicate"]
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1 + len(notices)
    ev = [e for e in all_events(cli) if e["type"] == "client_feedback"]
    assert [(e["kind"], e["question_id"]) for e in ev] == [("follow_up", "q-1")]


@pytest.mark.parametrize("state", ["held", "merged", "cancelled", "failed"])
def test_a_follow_up_on_a_held_or_ended_order_is_refused_as_send_is(conn, state):
    """Review of PR 30 (repro): a follow-up on a cancelled order returned ok"""
    from cluster import client_commands, questions

    rows.order(conn, "o-1", "running")
    with db.write(conn):
        qid = questions.ask_client(conn, "o-1", "Required check 'ci' never started: `wait` or"
                                   " `skip-check`", 10.0)
    assert client_commands.answer(conn, qid, "wait", "c-1", 11.0)["ok"]
    with db.write(conn):
        conn.execute("UPDATE orders SET state = ?", (state,))
    with pytest.raises(VerbError) as exc:
        client_commands.answer(conn, qid, "later text", "c-3", 13.0)
    assert exc.value.error == "invalid_state"
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


def test_a_follow_up_on_a_plain_supervisor_question_is_mailed_to_the_lead(conn):
    """The repro's question has no `ci_absent` record: not a CI question, so mail"""
    from cluster import client_commands, questions

    rows.order(conn, "o-1", "running")
    with db.write(conn):
        qid = questions.ask_client(conn, "o-1", "which?", 10.0)
    client_commands.answer(conn, qid, "wait", "c-1", 11.0)
    out = client_commands.answer(conn, qid, "skip-check", "c-2", 12.0)
    assert out["follow_up"] and out["to"] == "lead" and "ci" not in out
    assert conn.execute("SELECT answer FROM questions").fetchone()[0] == "wait"


def test_a_question_someone_else_answered_takes_no_client_follow_up(cli, conn):
    rows.order(conn, "o-1", "running")
    rows.question(conn, "q-1", owner="s-lead")
    with db.write(conn):
        conn.execute("UPDATE questions SET state = 'answered', answered_by = 's-lead'")
    out = cli("answer", "q-1", "x", "--command-id", "c-1")[1]
    assert out["error"] == "answer_refused"
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


def test_answer_on_someone_elses_question_is_refused(cli, conn):
    rows.order(conn, "o-1", "running")
    rows.question(conn, "q-1", owner="s-lead")
    code, out = cli("answer", "q-1", "x", "--command-id", "c-1")
    assert (code, out["error"], out["current_owner"]) == (1, "answer_refused", "s-lead")
    code, again = cli("answer", "q-1", "x", "--command-id", "c-1")
    assert (again["error"], again["duplicate"]) == ("answer_refused", True)
    [e] = all_events(cli)                                       # one event for both tries
    assert (e["type"], e["by"], e["current_owner"]) == ("answer_refused", "client", "s-lead")
    assert conn.execute("SELECT state FROM commands").fetchone()[0] == "failed"
    assert cli("answer", "q-9", "x", "--command-id", "c-2")[1]["error"] == "unknown_question"


# status and events


def test_status_live_count_held_queue_and_clusters(cli, conn):
    for oid in ("o-1", "o-2", "o-3", "o-4"):
        ok_push(cli, oid)
    ok_push(cli, "x-1", project="other", )
    cli("release", "o-1", "--command-id", "r-1")
    cli("release", "o-2", "--command-id", "r-2")
    with db.write(conn):
        conn.execute("UPDATE orders SET state = 'ready_for_main' WHERE order_id = 'o-2'")
    rows.task(conn, "t-1", "running", order_id="o-1")
    rows.session(conn, "s-lead", "working", order_id="o-1", role="lead")
    rows.session(conn, "s-w", "working", order_id="o-1", task_id="t-1")
    rows.question(conn, "q-1", owner="s-lead", order_id="o-1")
    code, out = cli("status")
    assert code == 0 and out["contract"] == 1 and out["as_of"] is None
    p = out["projects"]["p"]
    assert p["live_count"] == 1                      # ready_for_main is not live
    assert p["held"] == ["o-3", "o-4"]
    c1 = next(c for c in p["clusters"] if c["order_id"] == "o-1")
    assert c1["state"] == "starting"
    assert [s["session_id"] for s in c1["sessions"]] == ["s-lead"]
    assert c1["tasks"][0]["sessions"][0]["session_id"] == "s-w"
    assert set(c1["tasks"][0]["sessions"][0]) == {
        "session_id", "role", "state", "start_context", "last_wake_calls", "last_wake_reads",
        "usage", "cache_hit_rate", "resumes", "resume_cache_writes", "vendor"}
    assert c1["questions"][0]["question_id"] == "q-1"
    assert out["projects"]["other"]["held"] == ["x-1"]
    code, one = cli("status", "--project", "other")
    assert list(one["projects"]) == ["other"]


def test_status_by_order_includes_terminal(cli, conn):
    rows.order(conn, "o-1", "merged")
    assert cli("status", "--project", "p")[1]["projects"]["p"]["clusters"] == []
    code, out = cli("status", "--order", "o-1")
    assert [c["state"] for c in out["projects"]["p"]["clusters"]] == ["merged"]
    assert cli("status", "--order", "nope")[1]["error"] == "unknown_order"


def test_events_cursor_through_cli(cli):
    for oid in ("o-1", "o-2", "o-3"):
        ok_push(cli, oid)
    code, page = cli("events", "--after", "0", "--limit", "2")
    assert [e["order_id"] for e in page["events"]] == ["o-1", "o-2"]
    code, page2 = cli("events", "--after", str(page["next_after"]))
    assert [e["order_id"] for e in page2["events"]] == ["o-3"]
    code, empty = cli("events", "--after", str(page2["next_after"]))
    assert empty["events"] == [] and empty["next_after"] == page2["next_after"]
    for bad in ([], ["--after", "-1"], ["--after", "99999999999999999999999"],
                ["--after", "0", "--limit", "0"], ["--after", "0", "--limit", "1001"]):
        code, out = cli("events", *bad)
        assert (code, out["error"]) == (2, "bad_args"), bad


def test_too_new_schema_is_reported_not_crashed(cli, conn):
    conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'",
                 (str(schema.SCHEMA_VERSION + 1),))
    code, out = cli("status")
    assert (code, out["ok"], out["error"]) == (4, False, "schema_too_new")


def test_a_crash_is_internal_not_a_refusal(cli, monkeypatch, capsys):
    from cluster import status

    def boom(*_a, **_k):
        raise KeyError("bug")

    monkeypatch.setattr(status, "status", boom)
    code, out = cli("status")
    assert (code, out["error"], out["exception"]) == (4, "internal", "KeyError")


def test_human_output_and_subprocess_entry(cluster_home):
    out = subprocess.run(
        [sys.executable, "-m", "cluster", "push", "--order-id", "o-1", "--project", "p",
         "--repo", "a/b", "--default-branch", "trunk", "--title", "t", "--brief", "b",
         "--test-cmd", "true"],
        capture_output=True, text=True, check=True).stdout
    assert json.loads(out)["state"] == "held"
    assert (cluster_home / "cluster.db").exists()


# -- subcluster overrides & validation_contract (schema v4)


def _push_ci(cli, order_id: str, *extra: str):
    return push(cli, order_id, "--ci-check", "ci", *extra)


def test_push_role_subcluster_and_validation_contract_flags(cli, conn):
    code, out = _push_ci(cli, "o-sub", "--role-subcluster", "worker=true",
                         "--role-subcluster", "integrator=false",
                         "--validation-contract", "outer_owns_review")
    assert code == 0, out
    row = conn.execute(
        "SELECT role_subclusters, validation_contract FROM orders WHERE order_id = 'o-sub'"
    ).fetchone()
    assert json.loads(row["role_subclusters"]) == {"integrator": False, "worker": True}
    assert row["validation_contract"] is None  # default omitted in DB

    # status --order and report --order expose both fields
    code, st = cli("status", "--order", "o-sub")
    assert code == 0
    [c] = st["projects"]["p"]["clusters"]
    assert c["role_subclusters"] == {"integrator": False, "worker": True}
    assert c["validation_contract"] == "outer_owns_review"

    code, rep = cli("report", "--order", "o-sub")
    assert code == 0
    assert rep["role_subclusters"] == {"integrator": False, "worker": True}
    assert rep["validation_contract"] == "outer_owns_review"

    # Order without flags defaults to {} and outer_owns_review
    assert _push_ci(cli, "o-plain")[0] == 0
    [c_plain] = cli("status", "--order", "o-plain")[1]["projects"]["p"]["clusters"]
    assert c_plain["role_subclusters"] == {}
    assert c_plain["validation_contract"] == "outer_owns_review"
    rep_plain = cli("report", "--order", "o-plain")[1]
    assert rep_plain["role_subclusters"] == {}
    assert rep_plain["validation_contract"] == "outer_owns_review"


@pytest.mark.parametrize("extra, needle", [
    (["--role-subcluster", "worker"], "not <role>=true|false"),
    (["--role-subcluster", "worker=yes"], "not <role>=true|false"),
    (["--role-subcluster", "worker=True"], "not <role>=true|false"),
    (["--role-subcluster", "worker=1"], "not <role>=true|false"),
    (["--role-subcluster", "=true"], "not <role>=true|false"),
    (["--role-subcluster", "coder=true"], "unknown role 'coder'"),
    (["--role-subcluster", "worker=true", "--role-subcluster", "worker=false"],
     "role 'worker' given twice"),
    (["--validation-contract", "inner_owns_task_review"], "not available yet"),
    (["--validation-contract", "bogus"], "validation_contract must be one of"),
])
def test_push_rejects_bad_subcluster_and_validation_contract_flags(cli, conn, extra, needle):
    code, out = _push_ci(cli, "o-bad", *extra)
    assert (code, out["error"]) == (2, "bad_args"), out
    assert needle in out["detail"], out
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_push_rejects_subcluster_on_unsupported_vendor(cli, conn, monkeypatch, tmp_path):
    import shutil

    from cluster import harness, home, vendors

    monkeypatch.setattr(vendors.get("claude"), "supports_subcluster", False)
    # Order-level override rejected
    code, out = _push_ci(cli, "o-no-sub", "--role-subcluster", "worker=true")
    assert (code, out["error"]) == (2, "bad_args")
    assert "claude" in out["detail"] and "does not support subclusters" in out["detail"]

    # Explicit false is allowed
    assert _push_ci(cli, "o-false-ok", "--role-subcluster", "worker=false")[0] == 0

    # Bundle-level allow_subcluster=true rejected unless order overrides to false
    bdir = tmp_path / "sub-bundle"
    shutil.copytree(harness.DEFAULT_BUNDLE_DIR, bdir)
    m = json.loads((bdir / "manifest.json").read_text())
    m["name"], m["version"] = "subtest", "1"
    m["roles"]["worker"]["allow_subcluster"] = True
    (bdir / "manifest.json").write_text(json.dumps(m))
    harness.add(bdir, home.cluster_home())

    code, out = _push_ci(cli, "o-bundle-sub", "--bundle", "subtest@1")
    assert (code, out["error"]) == (2, "bad_args")
    assert "claude" in out["detail"] and "does not support subclusters" in out["detail"]

    # Order overriding both worker and integrator (which inherits worker) to false succeeds
    code, out = _push_ci(cli, "o-bundle-override", "--bundle", "subtest@1",
                         "--role-subcluster", "worker=false",
                         "--role-subcluster", "integrator=false")
    assert code == 0, out


def test_real_session_compose_applies_mode_a_and_resolved_subcluster(cli, conn):
    from cluster import layout, orders, sessions

    assert _push_ci(cli, "o-real", "--role-subcluster", "worker=true")[0] == 0
    order = orders.order_row(conn, "o-real")
    rows.task(conn, "t-0000000a", "running", order_id="o-real")
    layout.task_worktree(order["cluster_id"], "t-0000000a").mkdir(parents=True, exist_ok=True)
    lead_row = sessions._find_or_insert(  # noqa: SLF001
        conn, order, "lead", None, "go", None, None, None)
    worker_row = sessions._find_or_insert(  # noqa: SLF001
        conn, order, "worker", "t-0000000a", "go", None, None, None)
    lead_comp = sessions._compose(conn, lead_row, order, "cluster", None)  # noqa: SLF001
    worker_comp = sessions._compose(conn, worker_row, order, "cluster", None)  # noqa: SLF001

    assert "Agent" in lead_comp.settings["permissions"]["deny"]
    assert "Agent" not in worker_comp.settings["permissions"]["deny"]
    lead_prompt = json.loads(
        lead_comp.flags[lead_comp.flags.index("--agents") + 1])["cluster-lead"]["prompt"]
    worker_prompt = json.loads(
        worker_comp.flags[worker_comp.flags.index("--agents") + 1])["cluster-worker"]["prompt"]
    assert "outer_owns_review" in lead_prompt and "prefer coarser, cohesive tasks" in lead_prompt
    assert "outer_owns_review" in worker_prompt and "enabled for this role" in worker_prompt
