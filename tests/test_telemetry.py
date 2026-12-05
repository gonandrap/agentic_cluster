"""Review-efficiency telemetry: usage counted when a session ends, `review --findings` and the
`reviewed` event, the per-PR and per-round fields of `status`, `cluster report`"""

import json
import subprocess
from pathlib import Path

import pytest
import rows
import verbworld as w
from gitfix import git
from supfix import REPO, make

from cluster import db, events, sessions, transcript
from cluster.cli import main


@pytest.fixture(autouse=True)
def no_session_env(monkeypatch):
    for name in ("CLUSTER_SESSION", "CLUSTER_ROLE", "CLUSTER_BRANCH"):
        monkeypatch.delenv(name, raising=False)


def _assistant(mid: str, output: int = 5, *, read: int = 100, write: int = 0,
               split: tuple[int, int] | None = None) -> str:
    usage: dict[str, object] = {
        "input_tokens": 10, "output_tokens": output, "cache_read_input_tokens": read,
        "cache_creation_input_tokens": write}
    if split is not None:
        usage["cache_creation"] = {"ephemeral_5m_input_tokens": split[0],
                                   "ephemeral_1h_input_tokens": split[1]}
    return json.dumps({"type": "assistant", "message": {
        "id": mid, "model": "m", "content": [{"type": "text", "text": "x"}],
        "usage": usage}}) + "\n"


def _user(text: str) -> str:
    return json.dumps({"type": "user", "message": {"content": text}}) + "\n"


def _usage_events(conn, sid):
    return [e for e in (json.loads(r["payload"]) for r in conn.execute(
        "SELECT payload FROM events WHERE type = 'session' ORDER BY id"))
        if e["session_id"] == sid and "usage" in e]


# -- 1. usage counted once more when a session is stopped or ends -----------------------------


def test_a_session_stopped_before_its_turn_ended_is_counted_once(conn, tmp_path):
    rows.order(conn, "o-1", state="running")
    rows.session(conn, "s-rev", "working", role="reviewer")
    path = tmp_path / "t.jsonl"
    path.write_text(_user("review 7") + _assistant("m1") + _assistant("m2", output=7))
    with db.write(conn):
        conn.execute("UPDATE sessions SET transcript_path = ? WHERE session_id = 's-rev'",
                     (str(path),))
    row = sessions.stop(conn, "s-rev", end=True)
    assert row["state"] == "ended"
    usage = json.loads(sessions.session_row(conn, "s-rev")["usage"])
    assert (usage["api_calls"], usage["output"], usage["input"]) == (2, 12, 20)
    [ev] = _usage_events(conn, "s-rev")
    # no `cache_creation` in these entries: the lifetime split is unknown, not 0
    assert ev["counted"] == {"input": 20, "output": 12, "cache_read": 200, "cache_write": 0,
                             "api_calls": 2, "cache_write_5m": None, "cache_write_1h": None}
    # the turn-end count and further stops add nothing
    assert sessions.record_usage(conn, "s-rev") is None
    sessions.stop(conn, "s-rev", end=True)
    assert json.loads(sessions.session_row(conn, "s-rev")["usage"])["api_calls"] == 2
    assert len(_usage_events(conn, "s-rev")) == 1


def test_a_lost_session_is_counted_and_an_unreadable_transcript_never_raises(conn, tmp_path):
    rows.order(conn, "o-1", state="running")
    rows.session(conn, "s-w", "working")
    rows.session(conn, "s-gone", "working")
    path = tmp_path / "t.jsonl"
    path.write_text(_user("go") + _assistant("m1"))
    with db.write(conn):
        conn.execute("UPDATE sessions SET transcript_path = ? WHERE session_id = 's-w'",
                     (str(path),))
        conn.execute("UPDATE sessions SET transcript_path = ? WHERE session_id = 's-gone'",
                     (str(tmp_path / "missing.jsonl"),))
    sessions._lose(conn, "s-w", "spawn_timeout")
    assert json.loads(sessions.session_row(conn, "s-w")["usage"])["api_calls"] == 1
    assert sessions._lose(conn, "s-gone", "spawn_timeout") is not None
    assert sessions.session_row(conn, "s-gone")["state"] == "lost"


def _point(conn, sid, path):
    with db.write(conn):
        conn.execute("UPDATE sessions SET transcript_path = ? WHERE session_id = ?",
                     (str(path), sid))


def test_cache_hits_misses_split_and_cold_resume_writes(conn, tmp_path):
    rows.order(conn, "o-1", state="running")
    rows.session(conn, "s-l", "idle", role="lead")
    path = tmp_path / "t.jsonl"
    path.write_text(_user("start") + _assistant("m1", read=0, write=5000, split=(0, 5000))
                    + _assistant("m2", read=5000, write=200, split=(0, 200)))
    _point(conn, "s-l", path)
    sessions.record_usage(conn, "s-l")
    u = json.loads(sessions.session_row(conn, "s-l")["usage"])
    assert (u["input"], u["cache_read"], u["cache_write"], u["cache_write_5m"],
            u["cache_write_1h"]) == (20, 5000, 5200, 0, 5200)
    assert u["resume_cache_writes"] == []  # the first prompt is the start, not a resume
    with open(path, "a") as f:  # a resume after the cache expired, then a notification wake
        f.write(_user("wake up: new mail") + _assistant("m3", read=0, write=6000,
                                                          split=(6000, 0)))
        f.write(_user("<task-notification>done</task-notification>")
                + _assistant("m4", read=6000, write=10, split=(10, 0)))
        f.write(_user("again") + _assistant("m5", read=6010, write=40, split=(40, 0)))
    sessions.record_usage(conn, "s-l")
    u = json.loads(sessions.session_row(conn, "s-l")["usage"])
    assert u["resume_cache_writes"] == [6000, 40]
    assert (u["cache_write_5m"], u["cache_write_1h"], u["api_calls"]) == (6050, 5200, 5)
    # a call without the split makes the session's split unknown from then on
    with open(path, "a") as f:
        f.write(_assistant("m6", write=7))
    sessions.record_usage(conn, "s-l")
    u = json.loads(sessions.session_row(conn, "s-l")["usage"])
    assert (u["cache_write_5m"], u["cache_write_1h"]) == (None, None)
    assert u["cache_write"] == 5200 + 6050 + 7


def test_a_session_counted_before_the_split_keeps_it_null(conn, tmp_path):
    rows.order(conn, "o-1", state="running")
    rows.session(conn, "s-old", "idle", role="lead")
    path = tmp_path / "t.jsonl"
    path.write_text(_user("start") + _assistant("m1"))
    old = {"input": 10, "output": 5, "cache_read": 100, "cache_write": 0, "api_calls": 1,
           "counted_path": str(path), "last_message_id": "m1"}
    with db.write(conn):
        conn.execute("UPDATE sessions SET usage = ?, transcript_offset = ?, transcript_path = ?"
                     " WHERE session_id = 's-old'",
                     (json.dumps(old), path.stat().st_size, str(path)))
    with open(path, "a") as f:
        f.write(_user("resumed") + _assistant("m2", write=900, split=(900, 0)))
    sessions.record_usage(conn, "s-old")
    u = json.loads(sessions.session_row(conn, "s-old")["usage"])
    assert u["api_calls"] == 2 and u["cache_write"] == 900
    assert (u["cache_write_5m"], u["cache_write_1h"], u["resume_cache_writes"]) == (
        None, None, None)


# -- 2. `cluster review --findings` and the `reviewed` event ----------------------------------


@pytest.fixture
def as_(conn, cli):
    w.world(conn)
    return w.caller(conn, cli)


def _assign(conn, reviewer=w.REVIEWER):
    with db.write(conn):
        conn.execute("INSERT OR REPLACE INTO prs (order_id, number, task_id, base, state,"
                     " review_state, reviewer_session_id, created_at, updated_at) VALUES"
                     " (?, 7, ?, ?, 'open', 'assigned', ?, 1, 1)",
                     (w.ORDER, w.T1, f"cluster/{w.CID}", reviewer))


def _reviewed(conn):
    return [json.loads(r["payload"]) | {"ts": r["ts"]} for r in conn.execute(
        "SELECT ts, payload FROM events WHERE type = 'reviewed' ORDER BY id")]


def test_review_records_findings_and_rounds(as_, conn):
    _assign(conn)
    code, out = as_(w.REVIEWER, "review", "7", "--fail", "--findings", "2", "--notes",
                    "a.py:3 drops rows; b.py:9 wrong sign")
    assert (code, out["round"]) == (0, 1)
    w.add_session(conn, "s-rev2", "reviewer", created_at=50.0)
    _assign(conn, "s-rev2")
    code, out = as_("s-rev2", "review", "7", "--pass", "--notes", "ok")
    assert (code, out["round"]) == (0, 2)
    first, second = _reviewed(conn)
    assert {k: first[k] for k in ("pr", "task_id", "round", "verdict", "findings",
                                  "reviewer_session_id", "started_at")} == {
        "pr": 7, "task_id": w.T1, "round": 1, "verdict": "fail", "findings": 2,
        "reviewer_session_id": w.REVIEWER, "started_at": 1.0}
    assert (second["round"], second["verdict"], second["findings"]) == (2, "pass", None)
    assert second["reviewer_session_id"] == "s-rev2" and second["started_at"] == 50.0
    assert "reviewed" in events.TYPES


@pytest.mark.parametrize("bad", ["-1", "two", "1.5"])
def test_findings_must_be_a_non_negative_integer(as_, conn, bad):
    _assign(conn)
    code, out = as_(w.REVIEWER, "review", "7", "--pass", "--findings", bad, "--notes", "ok")
    assert (code, out["error"]) == (2, "bad_args")
    assert _reviewed(conn) == []
    assert conn.execute("SELECT review_state FROM prs").fetchone()[0] == "assigned"


def test_the_reviewer_role_text_asks_for_findings():
    text = (Path(__file__).parent.parent / "src/cluster/bundles/default/agents/reviewer.md"
            ).read_text()
    assert "--findings" in text


# -- 3. status and report on a finished order, old data shown as null -------------------------


def _ev(conn, type_, ts, **fields):
    with db.write(conn):
        events.append_for_order(conn, type_, "o-1", ts=ts, **fields)


def _session(conn, sid, role, created, usage=None, task=None):
    with db.write(conn):
        conn.execute("INSERT INTO sessions (session_id, name, order_id, task_id, role, state,"
                     " usage, created_at) VALUES (?, ?, 'o-1', ?, ?, 'ended', ?, ?)",
                     (sid, f"n-{sid}", task, role,
                      None if usage is None else json.dumps(usage), created))


def _review_cmd(conn, cid, sid, pr, verdict, at, findings=None):
    args = {"pr": pr, "verdict": verdict, "notes": "n",
            **({} if findings is None else {"findings": findings})}
    with db.write(conn):
        conn.execute("INSERT INTO commands (command_id, verb, issuer, order_id, mode, args,"
                     " args_hash, state, created_at, applied_at) VALUES (?, 'review', ?, 'o-1',"
                     " 'S', ?, 'h', 'applied', ?, ?)", (cid, sid, json.dumps(args), at, at))


def _pr(conn, number, task, created, base="cluster/k-o-1", state="merged"):
    with db.write(conn):
        conn.execute("INSERT INTO prs (order_id, number, task_id, base, state, ci_state,"
                     " review_state, created_at, updated_at) VALUES ('o-1', ?, ?, ?, ?, 'green',"
                     " 'pass', ?, ?)", (number, task, base, state, created, created))


U = {"input": 1, "output": 10, "cache_read": 100, "cache_write": 0, "cache_write_5m": 0,
     "cache_write_1h": 0, "api_calls": 2}
#: U as reported: with its hit rate, 100 / (100 + 0 + 1)
UR = {**U, "cache_hit_rate": 0.9901}
#: A running total counted before the lifetime split existed
OLD_U = {"input": 1, "output": 10, "cache_read": 100, "cache_write": 0, "api_calls": 2}


@pytest.fixture
def finished(conn):
    """A merged, cleaned-up order: two rounds; PR 11 failed review once (round 1, an old
    verdict without findings, its reviewer never counted), PR 12 had a CI-red repair and
    passed first time; PR 13 opened in the feedback round"""
    rows.order(conn, "o-1", state="merged", main_pr=20)
    with db.write(conn):
        conn.execute("UPDATE orders SET released_at = 100, cleaned_at = 900")
    _ev(conn, "cluster_state", 100, **{"from": "held", "to": "starting", "reason": "release"})
    _session(conn, "s-lead", "lead", 101, usage={**U, "counted_path": "/x",
                                                  "resume_cache_writes": [500]})
    _session(conn, "s-w1", "worker", 110, usage=U, task="t-1")
    _session(conn, "s-w2", "worker", 111, usage=OLD_U, task="t-2")
    _session(conn, "s-r1", "reviewer", 130, usage=None, task="t-1")
    _session(conn, "s-r2", "reviewer", 160, usage=U, task="t-1")
    _session(conn, "s-r3", "reviewer", 170, usage=U, task="t-2")
    _ev(conn, "session", 115, session_id="s-lead", role="lead", state="working",
        reason="resumed")
    _pr(conn, 11, "t-1", 120)
    _pr(conn, 12, "t-2", 125)
    # an old usage event: no `counted` field
    _ev(conn, "session", 140, session_id="s-w1", role="worker", usage={"input": 1})
    _review_cmd(conn, "c1", "s-r1", 11, "fail", 150)
    _ev(conn, "task_state", 150, task_id="t-1", pr=11, **{"from": "in_queue", "to": "repair"},
        reason="review_fail")
    _review_cmd(conn, "c2", "s-r2", 11, "pass", 190, findings=0)
    _ev(conn, "task_state", 175, task_id="t-2", pr=12, **{"from": "in_queue", "to": "repair"},
        reason="ci_red")
    _review_cmd(conn, "c3", "s-r3", 12, "pass", 200, findings=1)
    _ev(conn, "integrated", 210, task_id="t-1", pr=11, merge_sha="a", method="squash")
    _ev(conn, "integrated", 220, task_id="t-2", pr=12, merge_sha="b", method="squash")
    _pr(conn, 20, None, 300, base="main")
    _ev(conn, "ready_for_main", 300, pr=20, url="u", head_sha="h")
    # round 2: client review feedback accepted on the PR to main
    _ev(conn, "cluster_state", 400, **{"from": "ready_for_main", "to": "running"},
        reason="feedback_review")
    _ev(conn, "client_feedback", 400, kind="review", command_id="f1", state="ready_for_main",
        text="fix", chars=3)
    _session(conn, "s-w3", "worker", 410, usage=U, task="t-3")
    _ev(conn, "session", 420, session_id="s-w3", role="worker", usage={"input": 1},
        counted=U)
    _session(conn, "s-r4", "reviewer", 440, usage=U, task="t-3")
    _pr(conn, 13, "t-3", 430)
    _review_cmd(conn, "c4", "s-r4", 13, "fail", 450, findings=3)
    _ev(conn, "ready_for_main", 500, pr=20, url="u", head_sha="h2")
    _ev(conn, "merged", 600, pr=20, merge_sha="m")
    return conn


def _status_cluster(cli):
    code, out = cli("status", "--order", "o-1")
    assert code == 0, out
    [c] = out["projects"]["p"]["clusters"]
    return c


def test_status_per_pr_fields_on_a_finished_order(finished, cli):
    c = _status_cluster(cli)
    prs = {p["number"]: p for p in c["prs"]}
    p11 = prs[11]
    assert (p11["review_rounds"], p11["ci_red_repairs"], p11["opened_at"],
            p11["first_review_at"], p11["merged_at"]) == (2, 0, 120, 150, 210)
    r1, r2 = p11["reviews"]
    assert r1 == {"round": 1, "verdict": "fail", "findings": None,
                  "reviewer_session_id": "s-r1", "started_at": 130, "verdict_at": 150,
                  "duration_s": 20, "reviewer_usage": None}
    assert (r2["round"], r2["verdict"], r2["findings"], r2["reviewer_usage"]) == (
        2, "pass", 0, UR)
    assert (prs[12]["review_rounds"], prs[12]["ci_red_repairs"]) == (1, 1)
    assert (prs[20]["review_rounds"], prs[20]["reviews"], prs[20]["merged_at"]) == (0, [], 600)
    # the existing fields are kept
    assert {"number", "task_id", "base", "head_sha", "ci_state", "review_state",
            "state"} <= set(p11)


def test_status_rounds_and_totals_on_a_finished_order(finished, cli):
    c = _status_cluster(cli)
    b, f = c["rounds"]
    assert (b["round"], b["kind"], b["started_at"], b["ready_at"]) == (1, "build", 100, 300)
    assert b["sessions"] == {"lead": 1, "worker": 2, "reviewer": 3}
    assert b["prs"] == [11, 12] and b["review_rounds"] == 3
    assert (b["reviewed_prs"], b["first_pass_prs"], b["first_pass_rate"]) == (2, 1, 0.5)
    assert b["usage"] == {"worker": None}  # its only usage event predates `counted`
    assert (f["round"], f["kind"], f["started_at"], f["ready_at"]) == (2, "feedback", 400, 500)
    assert f["sessions"] == {"worker": 1, "reviewer": 1} and f["prs"] == [13]
    assert (f["review_rounds"], f["first_pass_rate"]) == (1, 0.0)
    assert f["usage"] == {"worker": UR} and f["usage_total"] == UR
    t = c["totals"]
    assert (t["rounds"], t["prs"], t["review_rounds"], t["ci_red_repairs"]) == (2, 3, 4, 1)
    assert (t["reviewed_prs"], t["first_pass_prs"], t["first_pass_rate"]) == (3, 1, 0.3333)
    assert t["sessions"] == {"lead": 1, "worker": 3, "reviewer": 4}
    assert t["sessions_without_usage"] == {"reviewer": 1}
    assert b["usage_total"] is None  # a role's round usage is unknown
    assert t["usage"]["reviewer"] == {**{k: v * 3 for k, v in U.items()},
                                      "cache_hit_rate": 0.9901}
    assert t["usage"]["lead"] == UR  # bookkeeping keys are not reported
    # one worker was counted before the lifetime split: the role's split is unknown
    assert t["usage"]["worker"]["cache_write_5m"] is None
    assert t["usage"]["worker"]["cache_read"] == 300
    assert t["usage_total"]["api_calls"] == 2 * 7 and t["usage_total"]["cache_write_1h"] is None
    lead = c["sessions"][0]
    assert (lead["resumes"], lead["resume_cache_writes"], lead["cache_hit_rate"]) == (
        1, [500], 0.9901)
    w2 = next(s for s in cli("report", "--order", "o-1")[1]["sessions"]
              if s["session_id"] == "s-w2")
    assert (w2["resumes"], w2["resume_cache_writes"]) == (0, None)


def test_an_order_never_released_has_no_rounds(conn, cli):
    rows.order(conn, "o-1", state="held")
    c = _status_cluster(cli)
    assert c["rounds"] == [] and c["totals"]["first_pass_rate"] is None


def test_report_json_and_text(finished, cli, capsys):
    code, out = cli("report", "--order", "o-1")
    assert code == 0, out
    assert [p["number"] for p in out["prs"]] == [11, 12, 13, 20]
    assert out["totals"]["review_rounds"] == 4 and len(out["rounds"]) == 2
    assert next(p for p in out["prs"] if p["number"] == 20)["main"] is True
    capsys.readouterr()
    assert main(["report", "--order", "o-1"]) == 0
    text = capsys.readouterr().out
    assert "fail(-) pass(0)" in text  # an old verdict's findings are unknown, not 0
    assert "#20 main" in text and "Rounds" in text and "feedback" in text
    assert "first pass 1/3 33%" in text
    assert "sessions with no usage counted: reviewer=1" in text
    assert "cache read" in text and "write 1h" in text and "99%" in text
    assert "Usage by round and role" in text and "resume writes" in text
    lead = next(s for s in out["sessions"] if s["session_id"] == "s-lead")
    assert lead["usage"] == UR and lead["resumes"] == 1


def test_report_of_an_unknown_order_is_refused(conn, cli):
    code, out = cli("report", "--order", "nope")
    assert (code, out["error"]) == (1, "unknown_order")
    assert cli("report")[1]["error"] == "bad_args"


# -- 4. end to end on the fakes: a reviewer stopped after its verdict is counted ---------------


def test_a_reviewer_stopped_after_its_verdict_has_its_usage(conn, cli, fake_claude, fake_gh,
                                                            tmp_path):
    sw = make(conn, cli, fake_claude, fake_gh, tmp_path)
    sw.push()
    sw.tick()
    lead = sw.lead()["session_id"]
    code, t = sw.as_(lead, "task", "new", "--title", "One", "--brief", "Write a.txt")
    assert code == 0, t
    tid = t["task_id"]
    sw.end_turn(lead)
    sw.until(lambda: sw.sessions_of("worker", tid) != [])
    pr = sw.work(tid, {"a.txt": "a\n"})
    sw.until(lambda: conn.execute("SELECT reviewer_session_id FROM prs WHERE number = ?",
                                  (pr,)).fetchone()[0] is not None)
    rev = conn.execute("SELECT reviewer_session_id FROM prs WHERE number = ?",
                       (pr,)).fetchone()[0]
    short = sw.session(rev)["short_id"]
    sw.claude.usage(short, input=7, output=40, cache_read=900)
    code, out = sw.as_(rev, "review", str(pr), "--fail", "--findings", "1", "--notes",
                       "a.txt:1 wrong")
    assert code == 0, out
    # no end_turn: the supervisor stops the reviewer right after its verdict
    sw.until(lambda: sw.session(rev)["state"] == "ended")
    path = sw.session(rev)["transcript_path"]
    assert path
    calls = transcript.usage(path).api_calls
    assert calls >= 2
    sw.tick()
    sw.tick()
    usage = json.loads(sw.session(rev)["usage"])
    assert usage["api_calls"] == calls  # counted once, all of it

    # the worker repairs; a fresh reviewer passes it
    worker = sw.worker(tid)
    cwd = Path(worker["cwd"])
    (cwd / "a.txt").write_text("A\n")
    git("commit", "-q", "-am", "fix", cwd=cwd)
    git("push", "-q", "origin", f"HEAD:refs/heads/{sw.task(tid)['branch']}", cwd=cwd)
    code, out = sw.as_(worker["session_id"], "delivered", "--pr", str(pr))
    assert code == 0, out
    sw.end_turn(worker["session_id"])
    sw.until(lambda: conn.execute(
        "SELECT reviewer_session_id FROM prs WHERE number = ? AND review_state = 'assigned'",
        (pr,)).fetchone() not in (None, (None,)))
    rev2 = conn.execute("SELECT reviewer_session_id FROM prs WHERE number = ?",
                        (pr,)).fetchone()[0]
    assert rev2 != rev
    code, out = sw.as_(rev2, "review", str(pr), "--pass", "--findings", "0", "--notes", "ok")
    assert (code, out["round"]) == (0, 2)
    sw.until(lambda: sw.task(tid)["state"] == "integrated")
    assert json.loads(sw.session(rev2)["usage"])["api_calls"] >= 1

    c = _status_cluster(cli)
    p = next(x for x in c["prs"] if x["number"] == pr)
    assert [(r["round"], r["verdict"], r["findings"]) for r in p["reviews"]] == [
        (1, "fail", 1), (2, "pass", 0)]
    assert p["reviews"][0]["reviewer_usage"]["api_calls"] == calls
    assert p["merged_at"] is not None and p["first_review_at"] is not None
    [r1] = c["rounds"]
    assert r1["kind"] == "build" and r1["prs"] == [pr] and r1["review_rounds"] == 2
    assert r1["first_pass_rate"] == 0.0
    assert r1["usage"]["reviewer"]["api_calls"] >= calls
    p = subprocess.run(["gh", "pr", "view", str(pr), "--repo", REPO, "--json", "state"],
                       capture_output=True, text=True)
    assert json.loads(p.stdout)["state"] == "MERGED"


# -- review fixes ------------------------------------------------------------------------------


def test_every_resume_counts_whatever_its_cause(conn, tmp_path):
    """A resume of an idle session moves it; a reconcile resume of an interrupted `working`
    one does not, yet both are resumes: `resumes` and `resume_cache_writes` count the same"""
    from cluster import report

    rows.order(conn, "o-1", state="running")
    rows.session(conn, "s-l", "idle", role="lead")
    path = tmp_path / "t.jsonl"
    path.write_text(_user("start") + _assistant("m1", write=5000, split=(0, 5000)))
    _point(conn, "s-l", path)
    sessions.record_usage(conn, "s-l")
    assert sessions._resumed(conn, "s-l", "abc")["state"] == "working"  # idle: moved
    with path.open("a") as f:
        f.write(_user("new items") + _assistant("m2", write=700, split=(700, 0)))
    sessions.record_usage(conn, "s-l")
    assert sessions._resumed(conn, "s-l", "abc")["state"] == "working"  # interrupted: kept
    with path.open("a") as f:
        f.write(_user("You were interrupted; continue.") + _assistant("m3", write=40,
                                                                      split=(40, 0)))
    sessions.record_usage(conn, "s-l")
    [s] = report.report(conn, "o-1")["sessions"]
    assert s["resumes"] == 2 and s["resume_cache_writes"] == [700, 40]
    assert sessions.session_row(conn, "s-l")["state"] == "working"


def test_a_busy_final_count_is_retried_next_tick(conn, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from cluster import supervisor
    from cluster.errors import Busy

    rows.order(conn, "o-1", state="running")
    rows.session(conn, "s-rev", "ended", role="reviewer")
    calls = []

    def record(c, sid, *, home=None):
        calls.append(sid)
        if len(calls) == 1:
            raise Busy(1.0, "locked")
        return None

    monkeypatch.setattr(sessions, "record_usage", record)
    sup = SimpleNamespace(turns={}, rt=SimpleNamespace(home=tmp_path))
    out = supervisor.Supervisor.stage_turns(sup, conn, 0.0)  # type: ignore[arg-type]
    assert out == {"s-rev": {"usage_busy": True}} and sup.turns == {}
    supervisor.Supervisor.stage_turns(sup, conn, 0.0)  # type: ignore[arg-type]
    supervisor.Supervisor.stage_turns(sup, conn, 0.0)  # type: ignore[arg-type]
    assert calls == ["s-rev", "s-rev"]  # retried once, then marked


def test_final_counts_use_the_runtime_home(conn, tmp_path, monkeypatch):
    rows.order(conn, "o-1", state="running")
    for sid in ("s-a", "s-b", "s-c"):
        rows.session(conn, sid, "working")
    homes: list[tuple[str, object]] = []

    def record(c, sid, *, home=None):
        homes.append((sid, home))

    monkeypatch.setattr(sessions, "record_usage", record)
    monkeypatch.setattr(sessions.roster, "list_all", lambda env: [])
    rt_home = tmp_path / "rt-home"
    sessions._lose(conn, "s-a", "spawn_timeout", home=rt_home)
    sessions._abandon(conn, "s-b", "abandoned", home=rt_home)
    sessions.stop_sessions(conn, "o-1", env={}, home=rt_home)
    assert {sid for sid, _ in homes} == {"s-a", "s-b", "s-c"}
    assert all(h == rt_home for _, h in homes), homes  # never the default home
