"""A session verb the hook allowed and the harness permission check then refused (`denials`):
recorded once from the open verb record and the transcript's own refusal, never from one of the
two alone, and shown on the order until a later call of the verb is applied"""

import io
import json
import shlex
from pathlib import Path

import pytest
import verbworld as w
from supfix import make
from test_draft import VERBS as DRAFT_VERBS
from test_supervisor import running

from cluster import db, denials, guards, hook, inbox, layout, machines, transcript
from cluster.cli import main as cli_main
from cluster.ui import snapshot

INTERRUPTED = "[Request interrupted by user for tool use]"
CLASSIFIER = "Permission for this action was denied by the Claude Code auto mode classifier."


@pytest.fixture
def world(conn, cluster_home, tmp_path):
    w.world(conn)
    return conn


@pytest.fixture
def as_(world, cli):
    return w.caller(world, cli)


@pytest.fixture
def tx(tmp_path) -> Path:
    path = tmp_path / "lead.jsonl"
    path.write_text("")
    return path


def refusal(command: str) -> str:
    return f"Permission to use Bash with command {command} has been denied."


def result_line(use_id: str, text, is_error: bool = True) -> str:
    return json.dumps({"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": use_id, "content": text,
         "is_error": is_error}]}}) + "\n"


def call_line(use_id: str, command: str) -> str:
    return json.dumps({"type": "assistant", "message": {"id": f"m-{use_id}", "content": [
        {"type": "tool_use", "id": use_id, "name": "Bash",
         "input": {"command": command}}]}}) + "\n"


def add(path: Path, *lines: str) -> None:
    with path.open("a") as f:
        f.writelines(lines)


def run_hook(cluster_home, tmp_path, event: str, *, sid: str = w.LEAD, role: str = "lead",
             branch: str = f"cluster/{w.CID}", **fields) -> tuple[int, str]:
    env = {"CLUSTER_ROLE": role, "CLUSTER_SESSION": sid, "CLUSTER_HOME": str(cluster_home),
           "CLUSTER_BRANCH": branch, "HOME": str(tmp_path / "home"), "PATH": "/usr/bin:/bin"}
    out, err = io.StringIO(), io.StringIO()
    payload = {"session_id": w.claude_id(sid), "hook_event_name": event,
               "cwd": str(layout.clone_dir(w.CID, cluster_home)), **fields}
    return hook.run([], json.dumps(payload), env, out, err), err.getvalue()


@pytest.fixture
def stop(cluster_home, tmp_path, tx):
    def run(event: str = "Stop", path: Path | str = tx) -> None:
        assert run_hook(cluster_home, tmp_path, event, transcript_path=str(path)) == (0, "")

    return run


def denied(conn) -> list[dict]:
    return w.events_of(conn, denials.EVENT)


def shown(cli) -> list[dict] | None:
    code, out = cli("status", "--order", w.ORDER)
    assert code == 0
    [c] = out["projects"]["p"]["clusters"]
    return c.get("denied_calls")


def end_tasks(conn) -> None:
    with db.write(conn):
        for tid in (w.T1, w.T2):
            machines.move_task(conn, tid, "running", "cancelled")


# -- a refused call


def test_a_refused_complete_is_recorded_once_and_shown(world, cli, cluster_home, tmp_path, tx,
                                                       stop):
    """The whole path: PreToolUse allows the call and records it, the harness refuses it"""
    head = "cluster complete --summary 'SECRET "
    # the longest command the guard lets through: a longer one is `cluster_too_long`
    command = head + "s" * (guards.MAX_CLUSTER_COMMAND - len(head) - 1) + "'"
    layout.clone_dir(w.CID, cluster_home).mkdir(parents=True)
    assert run_hook(cluster_home, tmp_path, "PreToolUse", tool_name="Bash",
                    tool_input={"command": command}, tool_use_id="toolu_A") == (0, "")
    row = world.execute("SELECT * FROM verb_calls").fetchone()
    assert row["consumed_at"] is None
    add(tx, call_line("toolu_A", command), result_line("toolu_A", refusal(command)))
    stop()
    [ev] = denied(world)
    ev.pop("id")
    assert ev == {"reason": "harness_permission_denied", "session_id": w.LEAD, "role": "lead",
                  "verb": "complete", "chars": len(command), "tool_use_id": "toolu_A",
                  "called_at": row["created_at"]}
    assert ev["chars"] == guards.MAX_CLUSTER_COMMAND
    order = world.execute("SELECT * FROM events WHERE type = ?", (denials.EVENT,)).fetchone()
    assert (order["order_id"], order["project"]) == (w.ORDER, "p")

    [d] = shown(cli) or []
    assert d == {"reason": "harness_permission_denied", "verb": "complete",
                 "chars": len(command), "at": row["created_at"], "session_id": w.LEAD,
                 "role": "lead", "hint": denials.HINTS["complete"]}
    # one call: a second `complete` is refused and only the applied summary reaches the PR
    assert ("send the whole summary with `cluster draft '<part>'`, in parts of at most 8,000"
            " characters, then run `cluster complete --draft` once, never one complete per part;"
            " changing an allow rule does not help") in d["hint"]
    assert "\n" not in d["hint"]
    [i] = inbox.inbox(world)["denied_calls"]
    assert i == {"order_id": w.ORDER, "project": "p", "title": "t", **d}
    assert inbox.inbox(world, project="other")["denied_calls"] == []
    ui = snapshot.snapshot(world, db.now(), cluster_home)
    assert ui["projects"]["p"]["clusters"][0]["denied_calls"] == [d]
    for shape in (ev, d, ui):
        assert "SECRET" not in json.dumps(shape)

    stop()
    stop("StopFailure")
    assert len(denied(world)) == 1
    # nothing else of the order moved
    assert w.state(world, "orders", "order_id", w.ORDER) == "running"
    assert world.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 0


def test_the_text_status_names_the_reason(world, tx, stop, capsys):
    use = w.record(world, w.LEAD, "complete", "--summary", "x")
    add(tx, result_line(use, refusal("cluster complete --summary x --json")))
    stop()
    capsys.readouterr()
    assert cli_main(["status", "--order", w.ORDER]) == 0
    text = capsys.readouterr().out
    assert "harness_permission_denied" in text and "`cluster complete --draft` once" in text


def test_the_hint_names_the_draft_for_each_verb_that_takes_it(world, cli, tx, stop):
    """And only for those: `learning` has no `--draft`"""
    calls = {verb: (sid, call, option) for sid, verb, call, option, _ in DRAFT_VERBS}
    assert set(denials.HINTS) == set(calls)
    calls["learning"] = (w.LEAD, ("learning",), None)
    for sid, call, option in calls.values():
        use = w.record(world, sid, *call, *([option] if option else []), "x")
        add(tx, result_line(use, refusal("x")))
    for sid in {sid for sid, _, _ in calls.values()}:
        denials.check(world, sid, tx)
    hints = {d["verb"]: d["hint"] for d in shown(cli) or []}
    assert set(hints) == set(calls)
    for verb, hint in hints.items():
        named = "`cluster draft '<part>'`" in hint and "--draft" in hint and "once" in hint
        assert named == (verb != "learning"), verb
        assert "allow rule does not help" in hint and "\n" not in hint


def test_the_refusal_as_text_blocks_and_without_a_command(world, tx, stop):
    a = w.record(world, w.LEAD, "learning", "one")
    b = w.record(world, w.LEAD, "task", "new", "--title", "t", "--brief", "b")
    add(tx, result_line(a, [{"type": "text", "text": "Permission to use Bash has been denied."}]),
        result_line(b, refusal("cluster task new")))
    stop()
    assert sorted(e["verb"] for e in denied(world)) == ["learning", "task new"]


# -- no confirmation, no record


@pytest.mark.parametrize("lines", [
    pytest.param(lambda u, c: [call_line(u, c)], id="still running"),
    pytest.param(lambda u, c: [call_line(u, c), result_line(
        u, "Command running in background with ID: b1", False)], id="background wait"),
    pytest.param(lambda u, c: [result_line(u, INTERRUPTED)], id="interrupted"),
    pytest.param(lambda u, c: [result_line(u, "Exit code 137")], id="killed"),
    pytest.param(lambda u, c: [result_line(u, CLASSIFIER)], id="auto mode classifier"),
    pytest.param(lambda u, c: [result_line(
        u, f"PreToolUse:Bash hook error: cluster: refused: {refusal(c)}")], id="hook error"),
    pytest.param(lambda u, c: [result_line(u, refusal(c), False)], id="not an error"),
    pytest.param(lambda u, c: [result_line("toolu_other", refusal(c) + u)], id="another call"),
    pytest.param(lambda u, c: [result_line(u, refusal(c))[:-20]], id="cut short"),
    pytest.param(lambda u, c: ["null\n", "[1]\n", f'"{u}"\n', "not json\n"], id="garbage"),
    pytest.param(lambda u, c: [], id="empty"),
])
def test_an_open_record_without_the_refusal_records_nothing(world, cli, tx, stop, lines):
    use = w.record(world, w.LEAD, "wait")
    add(tx, *lines(use, "cluster wait --json"))
    stop()
    assert denied(world) == [] and shown(cli) is None


def test_the_command_s_own_words_are_not_the_refusal(world, tx, stop):
    text = "it said: Permission to use Bash with command x has been denied"
    use = w.record(world, w.LEAD, "learning", text)
    command = shlex.join(["cluster", "learning", text, "--json"])
    add(tx, result_line(use, f"Permission to use Bash with command {command} needs approval"))
    stop()
    assert denied(world) == []


def test_a_missing_transcript_records_nothing(world, tmp_path, stop):
    w.record(world, w.LEAD, "wait")
    stop(path=tmp_path / "missing.jsonl")
    assert denied(world) == []


def test_a_verb_that_ran_and_failed_records_nothing(as_, world, tx, stop):
    code, out = as_(w.LEAD, "complete", "--summary", "x", use_id="toolu_ran")
    assert (code, out["error"]) == (1, "invalid_state")  # its tasks are live
    add(tx, result_line("toolu_ran", "Exit code 1\n" + json.dumps(out)))
    # and even a result that looked like the refusal would not count: the verb ran
    add(tx, result_line("toolu_ran", refusal("x")))
    stop()
    assert denied(world) == []


def test_a_call_the_guard_refused_records_nothing(world, cluster_home, tmp_path, tx, stop):
    layout.clone_dir(w.CID, cluster_home).mkdir(parents=True)
    code, err = run_hook(cluster_home, tmp_path, "PreToolUse", tool_name="Bash",
                         tool_input={"command": "cluster delivered --pr 3"},
                         tool_use_id="toolu_G")
    assert code == 2 and "own area" not in err
    add(tx, result_line("toolu_G", f"PreToolUse:Bash hook error: {err}"))
    stop()
    assert denied(world) == [] and len(w.events_of(world, "guard_refused")) == 1


@pytest.mark.parametrize("vendor", ["codex", "agy"])
def test_other_vendors_sessions_are_never_looked_at(world, tx, stop, vendor, monkeypatch):
    with db.write(world):
        world.execute("UPDATE sessions SET vendor = ? WHERE session_id = ?", (vendor, w.LEAD))
    use = w.record(world, w.LEAD, "complete", "--summary", "x")
    add(tx, result_line(use, refusal("x")))

    def never(*a, **k):
        raise AssertionError("read a transcript")

    monkeypatch.setattr(transcript, "denied_calls", never)
    stop()
    assert denied(world) == []


# -- bounds


def test_no_open_record_reads_no_transcript(world, tx, stop, monkeypatch):
    use = w.record(world, w.LEAD, "learning", "old", at=db.now() - denials.WINDOW_S - 5)
    add(tx, result_line(use, refusal("x")))

    def never(*a, **k):
        raise AssertionError("read a transcript")

    monkeypatch.setattr(transcript, "denied_calls", never)
    stop()  # past the window: given up on
    assert denied(world) == []


def test_only_the_transcript_s_end_is_read(world, tx):
    use = w.record(world, w.LEAD, "complete", "--summary", "x")
    add(tx, result_line(use, refusal("x")), call_line("later", "y" * 5000))
    assert denials.check(world, w.LEAD, tx, tail_bytes=2000) == []
    assert denials.check(world, w.LEAD, tx, tail_bytes=20_000) == ["complete"]


def test_a_failed_check_costs_the_turn_s_end_nothing(world, cluster_home, tmp_path, tx,
                                                     monkeypatch):
    w.record(world, w.LEAD, "complete", "--summary", "x")

    def boom(*a, **k):
        raise RuntimeError("bug")

    monkeypatch.setattr(transcript, "denied_calls", boom)
    code, err = run_hook(cluster_home, tmp_path, "Stop", transcript_path=str(tx))
    assert code == 0 and err.count("\n") == 1 and "RuntimeError" in err
    assert w.state(world, "sessions", "session_id", w.LEAD) == "idle"


# -- the status reason clears


def test_a_later_applied_complete_clears_it_and_the_event_stays(as_, world, cli, tx, stop):
    use = w.record(world, w.LEAD, "complete", "--summary", "long")
    add(tx, result_line(use, refusal("x")))
    stop()
    assert [d["verb"] for d in shown(cli) or []] == ["complete"]
    assert as_(w.LEAD, "complete", "--summary", "short")[0] == 1  # refused by the verb: stays
    assert [d["verb"] for d in shown(cli) or []] == ["complete"]
    assert as_(w.LEAD, "learning", "another verb")[0] == 0
    assert [d["verb"] for d in shown(cli) or []] == ["complete"]
    end_tasks(world)
    code, out = as_(w.LEAD, "complete", "--summary", "short")
    assert code == 0, out
    assert shown(cli) is None and inbox.inbox(world)["denied_calls"] == []
    assert len(denied(world)) == 1


def test_a_refusal_recorded_after_its_retry_was_applied_does_not_show(as_, world, cli, tx,
                                                                      stop):
    end_tasks(world)
    use = w.record(world, w.LEAD, "complete", "--summary", "long")
    assert as_(w.LEAD, "complete", "--summary", "short")[0] == 0
    add(tx, result_line(use, refusal("x")))
    stop()
    assert len(denied(world)) == 1 and shown(cli) is None


def test_a_second_refusal_shows_the_latest(world, cli, tx, stop):
    now = db.now()
    for i, text in enumerate(("aaa", "b")):
        use = w.record(world, w.LEAD, "complete", "--summary", text, at=now - 10 + i)
        add(tx, result_line(use, refusal("x")))
    stop()
    assert len(denied(world)) == 2
    [d] = shown(cli) or []
    assert d["at"] == now - 9 and d["chars"] == len("cluster complete --summary b --json")


def test_a_verb_without_a_command_row_clears_once_it_runs(as_, world, cli, tx, stop):
    use = w.record(world, w.LEAD, "inbox", at=db.now() - 60)
    add(tx, result_line(use, refusal("x")))
    stop()
    assert [d["verb"] for d in shown(cli) or []] == ["inbox"]
    assert as_(w.LEAD, "inbox")[0] == 0
    assert shown(cli) is None


def test_an_ended_order_shows_none(world, cli, tx, stop):
    use = w.record(world, w.LEAD, "complete", "--summary", "x")
    add(tx, result_line(use, refusal("x")))
    stop()
    with db.write(world):
        machines.move_order(world, w.ORDER, "running", "cancelled", reason="cancelled")
    assert shown(cli) is None


# -- the supervisor's late check


def test_the_supervisor_records_what_a_lagging_transcript_hid_from_stop(
        conn, cli, fake_claude, fake_gh, tmp_path):
    sup = make(conn, cli, fake_claude, fake_gh, tmp_path)
    lead = running(sup)
    short = sup.session(lead)["short_id"]
    command = "cluster complete --summary long"
    sup.claude.bash(short, command)  # allowed by the hook; the verb never runs
    use = conn.execute("SELECT tool_use_id FROM verb_calls WHERE command = ?",
                       (command,)).fetchone()[0]
    sup.end_turn(lead)
    assert sup.events(denials.EVENT) == []
    add(Path(sup.session(lead)["transcript_path"]), result_line(use, refusal(command)))
    sup.tick()
    [ev] = sup.events(denials.EVENT)
    assert (ev["verb"], ev["tool_use_id"], ev["chars"]) == ("complete", use, len(command))
    sup.end_turn(lead)
    sup.tick()
    assert len(sup.events(denials.EVENT)) == 1


@pytest.mark.parametrize("command, verb", [
    ("cluster complete --summary 'a\nb'", "complete"),
    ("/opt/bin/cluster task --json new --title t", "task new"),
    ("cluster task SECRET", "task"),
    ("cluster question show q-1", "question show"),
    ("cluster status", None), ("cluster", None), ("cluster ask 'open", None)])
def test_verb_of(command, verb):
    assert denials.verb_of(command) == verb
