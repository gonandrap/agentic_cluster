"""Step 10 review fixes: the one role table through the real hook, whole answers, no
cross-order writes, print-before-commit, identity hint, lost owners, withdraw, cancelled PRs,
one wait per session (design 2.2, 2.4, 3.4, 3.7, 3.8)"""

import io
import json

import pytest
import rows
import verbworld as w

from cluster import db, delivery, graph, guards, hook, machines, questions, roleverbs, waitverb
from cluster.errors import VerbError
from cluster.identity import CLIENT_CALLER, Caller


@pytest.fixture(autouse=True)
def no_session_env(monkeypatch):
    for name in ("CLUSTER_SESSION", "CLUSTER_ROLE", "CLUSTER_BRANCH"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def ready(conn):
    w.world(conn)
    return conn


@pytest.fixture
def as_(ready, cli):
    return w.caller(ready, cli)


def message(conn, to, body, sender=w.LEAD):
    with db.write(conn):
        cur = conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body,"
                           " created_at) VALUES (?, ?, ?, ?, 1)", (w.ORDER, to, sender, body))
    return cur.lastrowid


def worker() -> Caller:
    return Caller("worker", w.WORKER, w.ORDER, w.T1, w.LEAD, "x")


def ask(conn, text="which table?", now=1.0, who=None):
    with db.write(conn):
        return questions.ask(conn, who or worker(), text, now)["question_id"]


def answer(conn, qid, text, by=w.LEAD, order_id=w.ORDER, now=2.0):
    with db.write(conn):
        return questions.apply_answer(conn, qid, text, by, now, order_id=order_id)


def run_wait(sid, timeout=5.0, **kw):
    return waitverb.wait(sid, timeout, poll=0.001, sleep=lambda s: None, **kw)


def qrow(conn, qid):
    return conn.execute("SELECT * FROM questions WHERE question_id = ?", (qid,)).fetchone()


# -- 1. one role table, every verb through the real hook --------------------------------------

SESSIONS = {"lead": w.LEAD, "worker": w.WORKER, "integrator": w.INTEGRATOR,
            "reviewer": w.REVIEWER}
BRANCHES = {"lead": f"cluster/{w.CID}", "worker": w.BRANCH1, "integrator": w.BRANCH2,
            "reviewer": f"cluster/{w.CID}"}
#: One call per recorded verb (per role where the arguments differ)
CALLS: dict[str, dict[str, tuple[str, ...]]] = {
    "task": {"lead": ("task", "send", w.T1, "use v2")},
    "edge": {"lead": ("edge", "add", w.T1, w.T2)},
    "complete": {"lead": ("complete", "--summary", "done")},
    "claim": {"lead": ("claim", "q-00000000")},
    "answer": {"lead": ("answer", "q-00000000", "yes")},
    "escalate": {"lead": ("escalate", "q-00000000")},
    "withdraw": {"lead": ("withdraw", "q-00000000")},
    "ask": {"*": ("ask", "which one?")},
    "send": {"lead": ("send", w.T1, "hi"), "*": ("send", "lead", "hi")},
    "inbox": {"*": ("inbox",)},
    "question": {"*": ("question", "show", "q-00000000")},
    "wait": {"*": ("wait", "--timeout", "5")},
    "delivered": {"*": ("delivered", "--pr", "1")},
    "review": {"*": ("review", "1", "--pass", "--notes", "ok")},
    "judge": {"*": ("judge", "j-00000000", "--scores-json", "{}")},
    "learning": {"*": ("learning", "noted")},
    "draft": {"*": ("draft", "one part")},
}
AUTH_ERRORS = {"no_verb_record", "role_refused", "forged_session", "unknown_session",
               "ambiguous_verb_record"}


def args_for(verb, role):
    calls = CALLS[verb]
    return calls.get(role) or calls["*"]


def hook_env(role, cluster_home, tmp_path):
    return {"CLUSTER_ROLE": role, "CLUSTER_SESSION": SESSIONS[role],
            "CLUSTER_HOME": str(cluster_home), "CLUSTER_BRANCH": BRANCHES[role],
            "HOME": str(tmp_path / "home")}


def cwd_for(role, cluster_home):
    base = cluster_home / "clusters" / w.CID
    path = {"worker": base / "wt" / w.T1, "integrator": base / "wt" / w.T2}.get(role,
                                                                                base / "clone")
    path.mkdir(parents=True, exist_ok=True)
    return str(path)


_uses = iter(range(1, 10**6))


def pre_tool_use(role, command, cluster_home, tmp_path):
    sid = SESSIONS[role]
    payload = {"session_id": w.claude_id(sid), "hook_event_name": "PreToolUse",
               "tool_name": "Bash", "tool_use_id": f"toolu_rv{next(_uses)}",
               "cwd": cwd_for(role, cluster_home), "tool_input": {"command": command}}
    out, err = io.StringIO(), io.StringIO()
    code = hook.run([], json.dumps(payload), hook_env(role, cluster_home, tmp_path), out, err)
    return code, out.getvalue() + err.getvalue()


def test_the_table_covers_every_recorded_verb_and_guards_uses_it():
    assert guards.ROLE_VERBS is roleverbs.ROLE_VERBS
    assert guards.RECORDED_VERBS == frozenset(roleverbs.VERB_ROLES)
    assert set(CALLS) == set(roleverbs.VERB_ROLES)
    for role in ("lead", "worker", "integrator"):
        assert {"send", "inbox", "wait", "question"} <= roleverbs.ROLE_VERBS[role]


@pytest.mark.parametrize("verb", sorted(roleverbs.VERB_ROLES))
def test_every_verb_runs_for_every_allowed_role_through_the_real_hook(
        verb, ready, cli, cluster_home, tmp_path, monkeypatch):
    monkeypatch.setattr(delivery, "gh_pr_view", lambda repo, n: {"number": n, "state": "OPEN",
                                                                "baseRefName": "main"})
    for role in sorted(roleverbs.VERB_ROLES[verb]):
        if verb == "wait":
            message(ready, None if role == "lead" else SESSIONS[role], f"for {role}")
        args = args_for(verb, role)
        command = " ".join(["cluster", *(f"'{a}'" if " " in a else a for a in args),
                            "--json"])
        code, said = pre_tool_use(role, command, cluster_home, tmp_path)
        assert code == 0 and "deny" not in said, (verb, role, said)
        # the verb's own process: the session's environment, as Bash gives it
        monkeypatch.setenv("CLUSTER_SESSION", SESSIONS[role])
        monkeypatch.setenv("CLUSTER_ROLE", role)
        rc, out = cli(*args)
        monkeypatch.delenv("CLUSTER_SESSION")
        monkeypatch.delenv("CLUSTER_ROLE")
        assert out.get("error") not in AUTH_ERRORS, (verb, role, out)
        used = ready.execute("SELECT COUNT(*) FROM verb_calls WHERE consumed_at IS NULL"
                             ).fetchone()[0]
        assert used == 0, (verb, role)


@pytest.mark.parametrize("verb", sorted(roleverbs.VERB_ROLES))
def test_every_verb_is_refused_by_the_hook_for_every_other_role(verb, ready, cluster_home,
                                                                tmp_path):
    for role in sorted(set(SESSIONS) - set(roleverbs.VERB_ROLES[verb])):
        args = args_for(verb, role) if role in CALLS[verb] or "*" in CALLS[verb] else \
            next(iter(CALLS[verb].values()))
        command = " ".join(["cluster", *(f"'{a}'" if " " in a else a for a in args)])
        code, said = pre_tool_use(role, command, cluster_home, tmp_path)
        assert "deny" in said or code != 0, (verb, role, said)
    assert ready.execute("SELECT COUNT(*) FROM verb_calls").fetchone()[0] == 0


@pytest.mark.parametrize("role,command,allowed", [
    ("worker", "cluster wait", True), ("worker", "cluster send lead hi", True),
    ("worker", "cluster inbox", True), ("lead", "cluster send t-00000001 hi", True),
    ("lead", "cluster inbox", True), ("lead", "cluster wait", True),
    ("integrator", "cluster wait", True), ("lead", "cluster task send t-1 hi", True),
    ("worker", "env -u CLUSTER_SESSION -u CLUSTER_ROLE cluster answer q-1 yes --command-id x",
     False),
    ("worker", "CLUSTER_SESSION= CLUSTER_ROLE= cluster answer q-1 yes --command-id x", False),
])
def test_reviewer_probe_guards(role, command, allowed, cluster_home, tmp_path):
    ctx = guards.context(hook_env(role, cluster_home, tmp_path), "/tmp")
    d = guards.check_command(command, ctx)
    assert (d.refusal is None) == allowed
    assert (d.verb is not None) == allowed


# -- 2. an answer reaches its asker whole -----------------------------------------------------


@pytest.mark.parametrize("size", [450, 5000])
def test_a_long_answer_is_previewed_not_delivered_then_read_whole(size, ready, as_):
    qid = ask(ready)
    body = ("y" * (size - 5)) + "FINAL"
    assert answer(ready, qid, body)["ok"]
    out = run_wait(w.WORKER)
    assert out["ok"] and f"cluster question show {qid}" in out["digest"]
    assert "FINAL" not in out["digest"]
    assert out["items"][0]["whole"] is False
    assert qrow(ready, qid)["answer_delivered_at"] is None
    assert w.state(ready, "sessions", "session_id", w.WORKER) == "parked"
    again = run_wait(w.WORKER)  # still pending: shown again, same id
    assert qid in again["digest"]
    code, shown = as_(w.WORKER, "question", "show", qid)
    assert code == 0 and shown["answer"] == body and shown["delivered"] is True
    assert qrow(ready, qid)["answer_delivered_at"] is not None
    assert w.state(ready, "sessions", "session_id", w.WORKER) == "working"
    assert w.state(ready, "tasks", "task_id", w.T1) == "running"
    assert run_wait(w.WORKER, timeout=0.01)["error"] == "timed_out"


def test_a_short_answer_is_printed_whole_and_delivered(ready):
    qid = ask(ready)
    answer(ready, qid, "orders")
    out = run_wait(w.WORKER)
    assert out["digest"] == f"answer to {qid} from your lead: orders"
    assert qrow(ready, qid)["answer_delivered_at"] is not None


def test_a_multiline_answer_is_not_flattened_into_the_digest(ready):
    qid = ask(ready)
    answer(ready, qid, "step one\nstep two")
    out = run_wait(w.WORKER)
    assert "question show" in out["digest"]
    assert qrow(ready, qid)["answer_delivered_at"] is None


def test_a_long_message_is_previewed_and_read_with_inbox_id(ready, as_):
    mid = message(ready, w.WORKER, "z" * 600 + "END")
    out = run_wait(w.WORKER)
    assert f"cluster inbox --id {mid}" in out["digest"] and "END" not in out["digest"]
    assert ready.execute("SELECT delivered_at FROM messages").fetchone()[0] is None
    code, got = as_(w.WORKER, "inbox", "--id", str(mid))
    assert code == 0 and got["body"].endswith("END") and got["delivered"] is True
    assert ready.execute("SELECT via FROM messages").fetchone()[0] == "inbox"


def test_inbox_id_of_someone_elses_message_is_unknown(ready, as_):
    mid = message(ready, w.INTEGRATOR, "not yours")
    code, got = as_(w.WORKER, "inbox", "--id", str(mid))
    assert (code, got["error"]) == (1, "unknown_message")
    assert ready.execute("SELECT delivered_at FROM messages").fetchone()[0] is None


def test_question_show_of_another_askers_question_is_unknown_to_a_worker(ready, as_):
    with db.write(ready):
        qid = questions.ask(ready, Caller("integrator", w.INTEGRATOR, w.ORDER, w.T2, w.LEAD, "x"),
                            "mine", 1.0)["question_id"]
    assert as_(w.WORKER, "question", "show", qid)[1]["error"] == "unknown_question"
    code, got = as_(w.LEAD, "question", "show", qid)
    assert code == 0 and got["text"] == "mine" and got["delivered"] is False


# -- 3. no verb writes into another order -----------------------------------------------------

O2, CID2, LEAD2, WORK2, T9 = "o-2", "k-0000000b", "s-lead0002", "s-work0002", "t-00000009"


@pytest.fixture
def two(ready):
    rows.order(ready, O2, state="running", cluster_id=CID2)
    w.add_task(ready, T9, order_id=O2, cluster_id=CID2)
    w.add_session(ready, LEAD2, "lead", order_id=O2)
    w.add_session(ready, WORK2, "worker", order_id=O2, task_id=T9, parent=LEAD2)
    with db.write(ready):
        qid = questions.ask(ready, Caller("worker", WORK2, O2, T9, LEAD2, "x"), "secret?",
                            1.0)["question_id"]
    return qid


def events_count(conn, order_id):
    return conn.execute("SELECT COUNT(*) FROM events WHERE order_id = ?",
                        (order_id,)).fetchone()[0]


def test_an_answer_into_another_orders_question_writes_nothing(ready, two, as_):
    before = events_count(ready, O2)
    code, out = as_(w.LEAD, "answer", two, "INJECTED")
    assert (code, out["error"]) == (1, "unknown_question")
    assert events_count(ready, O2) == before
    assert not ready.execute("SELECT 1 FROM events WHERE payload LIKE '%INJECTED%'").fetchone()
    assert qrow(ready, two)["state"] == "open"


@pytest.mark.parametrize("args", [("claim",), ("escalate",), ("withdraw",)])
def test_other_question_verbs_see_another_orders_question_as_unknown(args, ready, two, as_):
    before = events_count(ready, O2)
    code, out = as_(w.LEAD, *args, two)
    assert (code, out["error"]) == (1, "unknown_question")
    assert events_count(ready, O2) == before


def test_task_and_message_verbs_never_reach_another_order(ready, two, as_):
    before = events_count(ready, O2)
    assert as_(w.LEAD, "task", "send", T9, "x")[0] == 1
    assert as_(w.LEAD, "task", "cancel", T9)[0] == 1
    assert as_(w.LEAD, "send", T9, "x")[0] == 1
    assert as_(w.LEAD, "edge", "add", w.T1, T9)[0] != 0
    assert events_count(ready, O2) == before
    assert ready.execute("SELECT COUNT(*) FROM messages WHERE order_id = ?",
                         (O2,)).fetchone()[0] == 0


def test_the_client_still_answers_any_order(ready, two, cli):
    with db.write(ready):
        questions.escalate(ready, Caller("lead", LEAD2, O2, None, None, "x"), two, 2.0)
    code, out = cli("answer", two, "yes", "--command-id", "c-1")
    assert (code, out["state"]) == (0, "answered")


# -- 4. print before commit -------------------------------------------------------------------


def test_a_failed_print_marks_nothing_and_the_next_wait_delivers_again(ready):
    qid = ask(ready)
    answer(ready, qid, "orders")
    message(ready, w.WORKER, "use v2")

    def broken(d):
        raise BrokenPipeError

    with pytest.raises(BrokenPipeError):
        waitverb.collect(ready, w.WORKER, 3.0, broken)
    assert qrow(ready, qid)["answer_delivered_at"] is None
    assert ready.execute("SELECT delivered_at FROM messages").fetchone()[0] is None
    printed = []
    out = run_wait(w.WORKER, emit=printed.append)
    assert out["emitted"] and len(printed) == 1
    assert qid in printed[0].text() and "use v2" in printed[0].text()
    assert qrow(ready, qid)["answer_delivered_at"] is not None


def test_the_cli_prints_the_digest_once(ready, as_, capsys):
    message(ready, w.WORKER, "use v2")
    code, out = as_(w.WORKER, "wait", "--timeout", "5")
    assert code == 0 and "use v2" in out["digest"]


# -- 5. the process hint only detects a mismatch ----------------------------------------------


def test_a_hint_naming_another_session_is_refused(ready, cli, monkeypatch):
    w.record(ready, w.WORKER, "learning", "x")
    monkeypatch.setenv("CLUSTER_SESSION", w.INTEGRATOR)
    code, out = cli("learning", "x")
    assert (code, out["error"]) == (1, "forged_session")
    assert w.events_of(ready, "learning") == []


def test_a_matching_hint_is_fine(ready, cli, monkeypatch):
    w.record(ready, w.WORKER, "learning", "x")
    monkeypatch.setenv("CLUSTER_SESSION", w.WORKER)
    assert cli("learning", "x")[0] == 0


# -- 6. a lost owner ---------------------------------------------------------------------------


def test_a_dead_leads_question_goes_to_its_replacement_at_the_next_tick(ready):
    qid = ask(ready)
    with db.write(ready):
        machines.move_session(ready, w.LEAD, "working", "lost")
    w.add_session(ready, "s-lead0new", "lead", created_at=5.0)
    out = questions.tick(ready, 10.0)  # well before the 5-minute deadline
    assert out["escalated"] == [{"question_id": qid, "from_owner": w.LEAD,
                                 "to_owner": "s-lead0new", "level": 1, "cause": "owner_lost"}]
    row = qrow(ready, qid)
    assert (row["owner"], row["level"], row["deadline"]) == ("s-lead0new", 1, 10.0 + 300)


def test_a_dead_owner_without_replacement_escalates_at_once(ready):
    ask(ready)
    with db.write(ready):
        machines.move_session(ready, w.LEAD, "working", "lost")
    out = questions.tick(ready, 10.0)
    assert out["escalated"][0]["to_owner"] == "client"
    assert out["escalated"][0]["cause"] == "owner_lost"


def test_reassign_owner_for_the_supervisors_lead_replacement(ready):
    qid = ask(ready)
    w.add_session(ready, "s-lead0new", "lead", created_at=5.0)
    with db.write(ready):
        assert questions.reassign_owner(ready, w.LEAD, "s-lead0new", 7.0) == [qid]
    assert qrow(ready, qid)["owner"] == "s-lead0new"
    ev = w.events_of(ready, "escalated")[-1]
    assert (ev["cause"], ev["to_owner"]) == ("owner_lost", "s-lead0new")


def test_a_worker_question_after_its_lead_was_replaced_goes_to_the_new_lead(ready):
    with db.write(ready):
        machines.move_session(ready, w.LEAD, "working", "lost")
    w.add_session(ready, "s-lead0new", "lead", created_at=5.0)
    qid = ask(ready)
    assert qrow(ready, qid)["owner"] == "s-lead0new"


# -- 7. withdraw, and waiting on the client ---------------------------------------------------


def test_the_lead_withdraws_a_question_and_the_asker_unparks(ready, as_):
    qid = ask(ready)
    code, out = as_(w.LEAD, "withdraw", qid)
    assert (code, out["state"]) == (0, "withdrawn")
    assert w.state(ready, "sessions", "session_id", w.WORKER) == "working"
    assert w.state(ready, "tasks", "task_id", w.T1) == "running"
    note = ready.execute("SELECT body FROM messages WHERE to_session_id = ?",
                         (w.WORKER,)).fetchone()
    assert qid in note["body"] and "withdrawn" in note["body"]
    assert w.events_of(ready, "question_withdrawn")[-1]["reason"] == "withdrawn_by_lead"


def test_the_client_withdraws_with_a_command_id(ready, cli):
    with db.write(ready):
        qid = questions.ask(ready, Caller("lead", w.LEAD, w.ORDER, None, None, "x"), "go?",
                            1.0)["question_id"]
    assert cli("withdraw", qid)[1]["error"] == "bad_args"
    code, out = cli("withdraw", qid, "--command-id", "c-w")
    assert (code, out["state"]) == (0, "withdrawn")
    assert cli("withdraw", qid, "--command-id", "c-w")[0] == 0  # replay
    assert w.state(ready, "sessions", "session_id", w.LEAD) == "working"


def test_workers_cannot_withdraw(ready, as_):
    qid = ask(ready)
    assert as_(w.INTEGRATOR, "withdraw", qid)[1]["error"] == "role_refused"


def test_a_client_question_is_never_auto_answered_but_shows_waiting_on_you(ready):
    with db.write(ready):
        qid = questions.ask(ready, Caller("lead", w.LEAD, w.ORDER, None, None, "x"), "go?",
                            1.0)["question_id"]
    assert questions.waiting_on_client(ready, 1.0 + 299) == []
    questions.tick(ready, 10**6)
    assert qrow(ready, qid)["state"] == "open"
    got = questions.waiting_on_client(ready, 1.0 + 300)
    assert [(g["order_id"], g["question_id"]) for g in got] == [(w.ORDER, qid)]


def test_waiting_on_client_counts_from_the_escalation(ready):
    qid = ask(ready)
    questions.tick(ready, 301.0)  # lead -> client at 301
    assert questions.waiting_on_client(ready, 301.0 + 299) == []
    assert questions.waiting_on_client(ready, 301.0 + 300)[0]["question_id"] == qid


# -- 8. a cancelled task's PR is never taken --------------------------------------------------


def test_cancelling_a_delivered_task_keeps_its_pr_out_of_the_queue(ready, as_):
    with db.write(ready):
        ready.execute("UPDATE tasks SET state = 'in_queue', pr = 5, delivered_at = 1"
                      " WHERE task_id = ?", (w.T1,))
        ready.execute("INSERT INTO prs (order_id, number, task_id, state, created_at,"
                      " updated_at) VALUES (?, 5, ?, 'open', 1, 1)", (w.ORDER, w.T1))
    assert graph.next_ready(ready, w.ORDER) == w.T1
    code, out = as_(w.LEAD, "task", "cancel", w.T1)
    assert (code, out["pr"]) == (0, 5)
    assert graph.next_ready(ready, w.ORDER) is None
    # the PR is left for the supervisor to close: the mirror is untouched
    assert ready.execute("SELECT state FROM prs WHERE number = 5").fetchone()[0] == "open"
    ev = w.events_of(ready, "task_state")[-1]
    assert (ev["to"], ev["reason"], ev["pr"]) == ("cancelled", "lead_cancel", 5)


# -- 9. one wait per session ------------------------------------------------------------------


def test_a_second_wait_of_one_session_is_refused(ready):
    waitverb.claim_wait(ready, w.WORKER, 100.0)
    with pytest.raises(VerbError) as e:
        run_wait(w.WORKER, wall=lambda: 101.0)
    assert e.value.error == "already_waiting"
    # the first wait's mark is untouched; a stale one is taken over
    assert ready.execute("SELECT waiting_since FROM sessions WHERE session_id = ?",
                         (w.WORKER,)).fetchone()[0] == 100.0
    out = run_wait(w.WORKER, timeout=0.01, wall=lambda: 100.0 + waitverb.STALE_WAIT_S + 1)
    assert out["error"] == "timed_out"
    assert ready.execute("SELECT waiting_since FROM sessions WHERE session_id = ?",
                         (w.WORKER,)).fetchone()[0] is None


def test_a_second_wait_through_the_cli(ready, as_):
    waitverb.claim_wait(ready, w.WORKER, db.now())
    code, out = as_(w.WORKER, "wait", "--timeout", "1")
    assert (code, out["error"]) == (1, "already_waiting")


# -- 10. no --blocking ------------------------------------------------------------------------


def test_ask_has_no_blocking_flag(ready, as_):
    code, out = as_(w.WORKER, "ask", "which?", "--blocking")
    assert (code, out["error"]) == (2, "bad_args")


def test_client_caller_constant_is_the_client():
    assert CLIENT_CALLER.is_client and CLIENT_CALLER.name == "client"
