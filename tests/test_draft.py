"""Long verb text in short parts: `cluster draft`, `--draft` and the guard's `cluster_too_long`
(design 2.2, 3.7; docs/probes/2026-12-31-long-cluster-commands.md)"""

import io
import json
import shlex

import pytest
import verbworld as w

from cluster import db, drafts, guards, hook, lead_verbs, machines, questions, session_verbs
from cluster.identity import Caller

BRANCHES = {w.LEAD: ("lead", f"cluster/{w.CID}"), w.WORKER: ("worker", w.BRANCH1),
            w.INTEGRATOR: ("integrator", w.BRANCH2), w.REVIEWER: ("reviewer", f"cluster/{w.CID}")}

#: 20,000 characters and more, as a PR body: headings on their own lines, and lines that start
#: with the words a machine's deny rules name (no apostrophe: a lead single-quotes it)
LONG = "\n\n".join(
    f"## Part {n}\n\n"
    f"jarvis restart is not part of change {n}; the line only starts with the word.\n"
    f"gh pr merge {n} stays the user's own step.\n".replace("'", "")
    + f"- item {n}: `code` and $HOME, \"quoted\"\n  indented line\n" + f"Word {n}. " * 40
    for n in range(1, 45))


def in_parts(text, limit=7_900):
    """`text` cut at line ends, so that joining the parts with one newline gives it back"""
    parts, lines = [], text.split("\n")
    here = [lines[0]]
    for line in lines[1:]:
        if len("\n".join([*here, line])) > limit:
            parts.append("\n".join(here))
            here = [line]
        else:
            here.append(line)
    return [*parts, "\n".join(here)]


@pytest.fixture(autouse=True)
def no_session_env(monkeypatch):
    for name in ("CLUSTER_SESSION", "CLUSTER_ROLE", "CLUSTER_BRANCH", "CLUSTER_VENDOR"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def as_(conn, cli):
    w.world(conn)
    return w.caller(conn, cli)


@pytest.fixture
def bash(as_, conn, cli, cluster_home, tmp_path):
    """A session's Bash call as Claude Code runs it: the real PreToolUse hook on the whole
    command, then, when it allows, the verb. Returns (command, hook's words, verb's object)"""
    uses = iter(range(1, 10**6))
    base = cluster_home / "clusters" / w.CID
    dirs = {w.WORKER: base / "wt" / w.T1, w.INTEGRATOR: base / "wt" / w.T2}

    def run(sid, *args, **payload):
        role, branch = BRANCHES[sid]
        cwd = dirs.get(sid, base / "clone")
        cwd.mkdir(parents=True, exist_ok=True)
        command = shlex.join(["cluster", *args, "--json"])
        env = {"CLUSTER_ROLE": role, "CLUSTER_SESSION": sid, "CLUSTER_BRANCH": branch,
               "CLUSTER_HOME": str(cluster_home), "HOME": str(tmp_path / "home")}
        call = {"session_id": w.claude_id(sid), "hook_event_name": "PreToolUse",
                "tool_name": "Bash", "tool_use_id": f"toolu_d{next(uses)}", "cwd": str(cwd),
                "tool_input": {"command": command}, **payload}
        out, err = io.StringIO(), io.StringIO()
        code = hook.run([], json.dumps(call), env, out, err)
        said = out.getvalue() + err.getvalue()
        if code != 0 or "deny" in said:
            return command, said, None
        return command, "", cli(*args)[1]

    return run


def end_tasks(conn):
    with db.write(conn):
        for task in (w.T1, w.T2):
            machines.move_task(conn, task, w.state(conn, "tasks", "task_id", task), "cancelled")


def draft_of(conn, sid):
    return drafts.parts(conn, Caller(role="lead", session_id=sid, order_id=w.ORDER,
                                     tool_use_id="x"))


def stored(conn, verb):
    row = conn.execute("SELECT args, args_hash, state FROM commands WHERE verb = ? ORDER BY"
                       " rowid DESC LIMIT 1", (verb,)).fetchone()
    return json.loads(row["args"]), row["args_hash"], row["state"]


def again(conn, use_id):
    """The same tool call comes again: its record serves once more"""
    with db.write(conn):
        conn.execute("UPDATE verb_calls SET consumed_at = NULL WHERE tool_use_id = ?",
                     (use_id,))


# -- the order that stalled -------------------------------------------------------------------


def test_a_20000_character_summary_goes_through_the_real_guard_in_parts(bash, conn):
    end_tasks(conn)
    assert len(LONG) >= 20_000 and "\njarvis " in LONG and "\ngh pr merge " in LONG
    parts = in_parts(LONG)
    assert len(parts) >= 3 and all(len(p) < 8_000 for p in parts)
    out = {}
    for n, part in enumerate(parts, 1):
        command, said, out = bash(w.LEAD, "draft", part)
        assert said == "" and len(command) <= guards.MAX_CLUSTER_COMMAND
        assert out["ok"] and out["parts"] == n
    assert out["characters"] == len(LONG)
    _, said, out = bash(w.LEAD, "complete", "--draft")
    assert said == "" and (out["ok"], out["state"]) == (True, "finishing"), out
    assert lead_verbs.completion_summary(conn, w.ORDER) == LONG
    assert stored(conn, "complete")[0] == {"summary": LONG}
    assert draft_of(conn, w.LEAD) == []


def test_the_same_summary_inline_is_refused_by_name_and_nothing_is_applied(bash, conn):
    end_tasks(conn)
    command, said, out = bash(w.LEAD, "complete", "--summary", LONG)
    assert out is None
    for words in ("cluster_too_long", str(len(command)), "9000", "cluster draft", "--draft"):
        assert words in said, (words, said)
    assert w.state(conn, "orders", "order_id", w.ORDER) == "running"
    for table in ("commands", "verb_calls"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


# -- the guard's limit ------------------------------------------------------------------------


def _guard(command, role="lead", **env):
    branch = f"cluster/{w.CID}" if role in ("lead", "reviewer") else w.BRANCH1
    ctx = guards.context({"CLUSTER_ROLE": role, "CLUSTER_SESSION": w.LEAD, "HOME": "/home/u",
                          "CLUSTER_HOME": "/home/u/.cluster", "CLUSTER_BRANCH": branch, **env})
    return guards.check_command(command, ctx)


def _command(head, length):
    return f"{head} '{'x' * (length - len(head) - 3)}'"


def test_the_limit_is_on_the_whole_command_and_one_over_is_refused():
    assert guards.MAX_CLUSTER_COMMAND == 9_000
    at, over = (_command("cluster ask", n) for n in (9_000, 9_001))
    assert (len(at), len(over)) == (9_000, 9_001)
    assert _guard(at).refusal is None and _guard(at).verb == "ask"
    refusal = _guard(over).refusal
    assert refusal is not None and refusal.rule == "cluster_too_long"
    assert "9001 characters, the limit is 9000" in refusal.reason
    assert _guard(over, "worker").refusal == refusal


def test_only_a_claude_sessions_commands_have_the_limit():
    over = _command("cluster ask", 9_001)
    assert _guard(over, CLUSTER_VENDOR="claude").refusal is not None
    for vendor in ("codex", "agy"):
        assert _guard(over, CLUSTER_VENDOR=vendor).refusal is None, vendor


@pytest.mark.parametrize("command,rule", [
    (_command("cluster status --order", 9_001), "cluster_too_long"),
    (_command("cluster delivered --pr", 9_001), "cluster_role"),
    (_command("cluster ask", 9_001) + " | head", "cluster_not_simple"),
    (_command("echo", 20_000), None),
])
def test_a_long_command_keeps_its_more_precise_refusal(command, rule):
    refusal = _guard(command).refusal
    assert (refusal.rule if refusal else None) == rule


# -- the draft --------------------------------------------------------------------------------


def test_parts_are_kept_verbatim_joined_with_one_newline_shown_and_cleared(as_):
    given = ["  first line\n", "- a list item", "-h is no option here", "--show me\nthis", "last  "]
    for n, part in enumerate(given, 1):
        code, out = as_(w.WORKER, "draft", part)
        assert (code, out["parts"], out["characters"]) == (0, n, len("\n".join(given[:n])))
    code, out = as_(w.WORKER, "draft", "--show")
    assert (code, out["text"], out["parts"]) == (0, "\n".join(given), 5)
    assert out["characters"] == len("\n".join(given))
    code, out = as_(w.WORKER, "draft", "--clear")
    assert (code, out["parts"], out["characters"]) == (0, 0, 0)
    assert as_(w.WORKER, "draft", "--show")[1]["text"] == ""
    assert as_(w.WORKER, "draft", "again")[1]["parts"] == 1


@pytest.mark.parametrize("args", [(), ("",), ("text", "--show"), ("--show", "--clear")])
def test_draft_takes_exactly_one_of_a_part_show_and_clear(as_, conn, args):
    code, out = as_(w.LEAD, "draft", *args)
    assert (code, out["error"]) == (2, "bad_args")
    assert draft_of(conn, w.LEAD) == []


def test_every_role_has_its_own_draft(as_, conn):
    for sid in BRANCHES:
        assert as_(sid, "draft", f"from {sid}")[1]["parts"] == 1
    assert as_(w.WORKER, "send", "lead", "--draft")[0] == 0
    assert draft_of(conn, w.WORKER) == []
    for sid in (w.LEAD, w.INTEGRATOR, w.REVIEWER):
        assert draft_of(conn, sid) == [f"from {sid}"]
    assert conn.execute("SELECT body FROM messages").fetchone()[0] == f"from {w.WORKER}"


def test_a_retried_draft_call_adds_its_part_once(as_, conn, cli):
    assert as_(w.LEAD, "draft", "one", use_id="toolu_same")[1]["parts"] == 1
    again(conn, "toolu_same")
    code, out = cli("draft", "one")
    assert (code, out["duplicate"], out["parts"]) == (0, True, 1)
    assert draft_of(conn, w.LEAD) == ["one"]
    assert as_(w.LEAD, "draft", "one")[1]["parts"] == 2  # another call: another part


def test_a_retried_verb_replays_after_its_draft_was_emptied_and_refilled(as_, conn, cli):
    as_(w.WORKER, "draft", "the question")
    code, first = as_(w.WORKER, "ask", "--draft", use_id="toolu_ask")
    assert code == 0
    as_(w.WORKER, "draft", "something else")
    again(conn, "toolu_ask")
    code, out = cli("ask", "--draft")
    assert (code, out["duplicate"], out["question_id"]) == (0, True, first["question_id"])
    assert conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 1
    assert draft_of(conn, w.WORKER) == ["something else"]


def test_the_draft_is_kept_when_the_verb_is_refused_and_emptied_when_applied(as_, conn):
    as_(w.LEAD, "draft", "shipped")
    code, out = as_(w.LEAD, "complete", "--draft")  # its tasks still run
    assert (code, out["error"]) == (1, "invalid_state")
    assert draft_of(conn, w.LEAD) == ["shipped"]
    assert stored(conn, "complete")[::2] == ({"summary": "shipped"}, "failed")
    end_tasks(conn)
    code, out = as_(w.LEAD, "complete", "--draft")
    assert (code, out["state"]) == (0, "finishing")
    assert draft_of(conn, w.LEAD) == []


def test_a_refusal_that_is_stored_as_an_event_keeps_the_draft_too(as_, conn):
    code, q = as_(w.WORKER, "ask", "which?")
    as_(w.LEAD, "claim", q["question_id"])
    assert as_(w.LEAD, "answer", q["question_id"], "this one")[0] == 0
    as_(w.LEAD, "draft", "a late answer")
    assert as_(w.LEAD, "answer", q["question_id"], "--draft")[1]["ok"] is False
    assert draft_of(conn, w.LEAD) == ["a late answer"]


def test_an_inline_verb_leaves_the_draft_alone(as_, conn):
    as_(w.WORKER, "draft", "for later")
    assert as_(w.WORKER, "send", "lead", "now")[0] == 0
    assert draft_of(conn, w.WORKER) == ["for later"]


def test_the_draft_is_at_most_64_kib_joining_newlines_included(as_, conn):
    assert drafts.MAX_DRAFT == 65_536
    assert as_(w.LEAD, "draft", "é" * 16_384)[0] == 0  # two bytes each
    assert as_(w.LEAD, "draft", "x" * 32_767)[0] == 0  # with its newline: exactly full
    code, out = as_(w.LEAD, "draft", "y")
    assert (code, out["error"]) == (2, "bad_args")
    assert "65538" in out["detail"] and "65536" in out["detail"]
    code, out = as_(w.LEAD, "draft", "--show")
    assert (out["parts"], len(out["text"].encode())) == (2, 65_536)


@pytest.mark.parametrize("sid", list(BRANCHES))
@pytest.mark.parametrize("args", [("draft", "x"), ("draft", "--show"), ("draft", "--clear")])
def test_a_subagent_may_not_call_draft(bash, conn, sid, args):
    _, said, out = bash(sid, *args, agent_id="a-1")
    assert out is None and "subagent_verb_refused" in said
    assert conn.execute("SELECT COUNT(*) FROM verb_calls").fetchone()[0] == 0


# -- `--draft` on each verb (`task reopen`: tests/test_reopen.py) -------------------------------


@pytest.fixture
def staged(as_, conn):
    """What each verb needs: a question to answer and a PR to review"""
    code, q = as_(w.INTEGRATOR, "ask", "which?")
    assert code == 0 and as_(w.LEAD, "claim", q["question_id"])[0] == 0
    with db.write(conn):
        conn.execute("INSERT INTO prs (order_id, number, task_id, base, state, review_state,"
                     " reviewer_session_id, created_at, updated_at) VALUES (?, 7, ?, ?, 'open',"
                     " 'assigned', ?, 1, 1)", (w.ORDER, w.T1, f"cluster/{w.CID}", w.REVIEWER))
    return q["question_id"]


#: (session, stored verb, the call without its text, the inline text's option, stored argument)
VERBS = [
    (w.LEAD, "complete", ("complete",), "--summary", "summary"),
    (w.LEAD, "task new", ("task", "new", "--title", "t"), "--brief", "brief"),
    (w.LEAD, "task send", ("task", "send", w.T1), None, "text"),
    (w.LEAD, "task reopen", ("task", "reopen", w.T1), "--text", "text"),
    (w.LEAD, "send", ("send", w.WORKER), None, "text"),
    (w.WORKER, "ask", ("ask",), None, "text"),
    (w.LEAD, "answer", ("answer", "QID"), None, "text"),
    (w.REVIEWER, "review", ("review", "7", "--fail", "--findings", "1"), "--notes", "notes"),
]
IDS = [v[1] for v in VERBS]
APPLIED = [v for v in VERBS if v[1] != "task reopen"]


@pytest.mark.parametrize("sid,verb,call,_option,field", APPLIED, ids=[v[1] for v in APPLIED])
def test_each_verb_takes_its_text_from_the_draft(as_, staged, conn, sid, verb, call, _option,
                                                 field):
    if verb == "complete":
        end_tasks(conn)
    call = tuple(staged if a == "QID" else a for a in call)
    as_(sid, "draft", "## Heading")
    as_(sid, "draft", "the rest")
    code, out = as_(sid, *call, "--draft")
    assert code == 0 and out["ok"], out
    args, _, state = stored(conn, verb)
    assert (args[field], state) == ("## Heading\nthe rest", "applied")
    assert draft_of(conn, sid) == []


@pytest.mark.parametrize("sid,verb,call,option,_field", VERBS, ids=IDS)
def test_each_verb_refuses_an_empty_draft_both_forms_and_neither(as_, staged, conn, sid, verb,
                                                                 call, option, _field):
    call = tuple(staged if a == "QID" else a for a in call)
    before = conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0]
    code, out = as_(sid, *call, "--draft")
    assert (code, out["error"]) == (2, "bad_args") and "draft is empty" in out["detail"]
    assert conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == before
    as_(sid, "draft", " \n ")
    assert "draft is empty" in as_(sid, *call, "--draft")[1]["detail"]
    as_(sid, "draft", "drafted")
    inline = (option, "inline") if option else ("inline",)
    for args in ((*call, *inline, "--draft"), (*call, "--draft", *inline), call):
        code, out = as_(sid, *args)
        assert (code, out["error"]) == (2, "bad_args"), args
    assert draft_of(conn, sid) == [" \n ", "drafted"]


def test_the_row_of_a_drafted_verb_is_the_inline_forms(as_, conn):
    as_(w.WORKER, "send", "lead", "one\ntwo")
    inline = stored(conn, "send")
    for part in ("one", "two"):
        as_(w.WORKER, "draft", part)
    as_(w.WORKER, "send", "lead", "--draft")
    assert stored(conn, "send") == inline
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2


def test_the_flags_name_inside_a_text_or_behind_a_double_dash_is_text(as_, conn):
    argv = ["--", "--draft"]
    ns = session_verbs._parser("ask", session_verbs.drafted(argv)).parse_args(argv)
    assert (ns.text, ns.draft) == ("--draft", False)
    assert as_(w.WORKER, "ask", "is --draft in the text fine?")[0] == 0
    assert stored(conn, "ask")[0] == {"text": "is --draft in the text fine?"}


def test_an_inline_text_after_an_option_still_parses(as_, staged):
    assert as_(w.LEAD, "answer", staged, "--project", "p", "this one")[1].get("error") != (
        "bad_args")


def test_the_client_has_no_draft(as_, conn, cli):
    with db.write(conn):
        q = questions.ask(conn, Caller("worker", w.WORKER, w.ORDER, w.T1, w.LEAD, "x"), "?", 1.0)
    for args in (("answer", q["question_id"]), ("send", w.ORDER)):
        code, out = cli(*args, "--draft", "--command-id", "c-1")
        assert (code, out["error"]) == (2, "bad_args") and "only a session" in out["detail"]
    assert cli("draft", "x")[1]["error"] == "no_verb_record"
