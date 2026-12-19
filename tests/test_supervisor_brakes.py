"""The supervisor's brakes (PR 17 review): reviewer and integrator respawn caps, a pause in
every live state that keeps the order's flow, the safety fuse, the absolute `cluster` path and
the hook self-test, `stop-all`, a lead replacement's own questions and its predecessor stopped
first, and a task's model and effort reaching its worker"""

import json
import os
import stat
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from supfix import ORDER, REPO, make

from cluster import adapter, db, harness, machines, roster
from cluster import commands_apply as ca
from cluster import supervisor as sv
from cluster.adapter import Runtime
from cluster.errors import VerbError

LIVE = ("spawning", "working", "idle", "parked")


@pytest.fixture
def w(conn, cli, fake_claude, fake_gh, tmp_path):
    return make(conn, cli, fake_claude, fake_gh, tmp_path)


def _setup(w, *extra):
    w.push(ORDER, *extra)
    w.tick()
    lead = w.lead()["session_id"]
    code, t = w.as_(lead, "task", "new", "--title", "First", "--brief", "Write a.txt")
    assert code == 0, t
    w.end_turn(lead)
    w.tick()
    return lead, t["task_id"]


def _told(w, text):
    return [r["body"] for r in w.conn.execute("SELECT body FROM messages WHERE order_id = ?",
                                              (ORDER,)) if text in r["body"]]


def _vanish(w, sid):
    short = w.session(sid)["short_id"]
    w.claude.tool(short, "Read", {"file_path": "x"})
    w.claude.configure(removed_resume="fork")
    subprocess.run(["claude", "rm", short], capture_output=True, check=True)


# -- 1. reviewer and integrator respawns are capped


def test_a_reviewer_that_never_starts_is_tried_three_times_then_the_task_fails(w):
    lead, tid = _setup(w)
    w.claude.configure(start_error="Error: something broke")
    w.work(tid, {"a.txt": "a\n"})
    for _ in range(25):
        w.green_all()
        w.tick(errors_ok=True)
    rows = w.sessions_of("reviewer", tid)
    assert len(rows) == 1 + adapter.RESPAWN_CAP, [dict(r) for r in rows]
    assert {r["state"] for r in rows} == {"lost"}
    t = w.task(tid)
    assert (t["state"], t["reason"]) == ("failed", "reviewer_lost")
    assert len(_told(w, "its reviewer was lost")) == 1  # the lead is told once
    assert w.order()["state"] == "running"


def test_a_reviewer_lost_after_it_started_is_respawned_twice_then_the_task_fails(w):
    lead, tid = _setup(w)
    w.work(tid, {"a.txt": "a\n"})
    killed = set()
    for _ in range(40):
        w.green_all()
        w.tick(errors_ok=True)
        for r in w.sessions_of("reviewer", tid):
            if r["state"] in LIVE and r["short_id"] and r["session_id"] not in killed:
                live = [x for x in w.sessions_of("reviewer", tid) if x["state"] in LIVE]
                assert len(live) == 1  # never more than one live reviewer per PR
                _vanish(w, r["session_id"])
                killed.add(r["session_id"])
        if w.task(tid)["state"] == "failed":
            break
    rows = w.sessions_of("reviewer", tid)
    assert len(rows) == 1 + adapter.RESPAWN_CAP, [dict(r) for r in rows]
    assert (w.task(tid)["state"], w.task(tid)["reason"]) == ("failed", "reviewer_lost")
    assert len(_told(w, "its reviewer was lost")) == 1


def test_a_reviewer_that_hits_the_usage_limit_pauses_the_order_and_burns_nothing(w):
    lead, tid = _setup(w)
    w.claude.configure(start_error="Claude usage limit reached|" + str(int(w.now) + 3600))
    w.work(tid, {"a.txt": "a\n"})
    for _ in range(5):
        w.green_all()
        w.tick(errors_ok=True)
    o = w.order()
    assert ca.is_paused(w.conn, o) and ca.pause_reason(w.conn, o) == "usage_limit"
    assert adapter.losses_since(w.conn, tid, "reviewer", 0) == 0
    assert w.task(tid)["state"] == "in_queue"
    assert len(w.sessions_of("reviewer", tid)) == 1  # nothing started again before the reset


def test_an_integrator_that_never_starts_is_capped_too(w):
    lead, tid = _setup(w)
    pr = w.work(tid, {"a.txt": "a\n"})
    w.until(lambda: w.conn.execute("SELECT review_state FROM prs WHERE number = ?",
                                   (pr,)).fetchone()["review_state"] == "assigned")
    # the worker ends: a failed review goes to an integrator, which cannot start
    sid = w.worker(tid)["session_id"]
    w.sup.rt.stop(w.conn, sid, end=True, remove=True)
    w.claude.configure(start_error="Error: something broke")
    w.review_pending("--fail")
    for _ in range(25):
        w.green_all()
        w.tick(errors_ok=True)
        if w.task(tid)["state"] == "failed":
            break
    assert (w.task(tid)["state"], w.task(tid)["reason"]) == ("failed", "integrator_lost")
    assert len(w.sessions_of("integrator", tid)) == 1 + adapter.RESPAWN_CAP
    assert len(_told(w, "its integrator was lost")) == 1


# -- 3. pause in every live state keeps the flow


def _to_ready_for_main(w):
    lead, tid = _setup(w)
    w.work(tid, {"a.txt": "a\n"})
    w.until(lambda: w.review_pending() != [] or w.task(tid)["state"] == "integrated")
    w.until(lambda: w.task(tid)["state"] == "integrated")
    code, out = w.as_(lead, "complete", "--summary", "done")
    assert code == 0, out
    w.end_turn(lead)
    w.until(lambda: w.order()["state"] == "ready_for_main")
    return lead, tid


@pytest.mark.parametrize("how", ["guard_tampered", "usage_limit", "client"])
def test_a_pause_in_ready_for_main_holds_it_and_the_users_merge_still_lands(w, how):
    """The review's reproduction: paused from `ready_for_main`, resumed, the user merges"""
    _to_ready_for_main(w)
    if how == "client":
        w.client("pause", ORDER)
        w.tick()
    else:
        with db.write(w.conn):
            assert ca.pause_order(w.conn, w.order(), how, w.now) is not None
    o = w.order()
    assert o["state"] == "ready_for_main"
    assert (ca.hold(w.conn, ORDER) or {}).get("from") == "ready_for_main"
    held = w.events("cluster_state")[-1]
    assert held["held"] is True and held["from"] == held["to"] == "ready_for_main"
    if how == "usage_limit":
        ca.qs.store(w.conn, adapter.limit_key(ORDER), {"code": how, "at": w.now,
                                                       "until": w.now + 1})
        w.tick(advance=5)  # the limit stage lifts its own pause
    else:
        w.client("resume", ORDER)
        w.tick()
    assert ca.hold(w.conn, ORDER) is None and w.order()["state"] == "ready_for_main"
    for _ in range(5):
        w.tick(errors_ok=True)
    main_pr = w.order()["main_pr"]
    p = subprocess.run(["gh", "pr", "merge", str(main_pr), "--repo", REPO, "--merge"],
                       capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    code, out = w.cli("feedback", ORDER, "--kind", "merged", "--command-id", "c-merge1")
    assert code == 0, out
    w.until(lambda: w.order()["state"] == "merged")


def test_a_pause_while_starting_holds_it_until_resume(w):
    w.push()
    assert w.order()["state"] == "starting"
    w.client("pause", ORDER)
    for _ in range(3):
        w.tick()
    assert w.order()["state"] == "starting" and not w.sessions_of("lead")
    w.client("resume", ORDER)
    w.tick()
    w.tick()
    assert w.order()["state"] == "running" and w.lead()["state"] in LIVE


def test_a_held_order_has_its_sessions_stopped_and_nothing_resumed(w):
    lead, tid = _setup(w)
    with db.write(w.conn):
        machines.move_order(w.conn, ORDER, "running", "finishing", reason="test", now=w.now)
    w.client("pause", ORDER)
    w.tick()
    assert (ca.hold(w.conn, ORDER) or {}).get("from") == "finishing"
    assert all(s["stopped_at"] for s in w.sessions_of("lead") if s["state"] in LIVE)
    assert w.order()["state"] == "finishing"


def _resumed_mail(w) -> int:
    return w.conn.execute("SELECT count(*) FROM messages WHERE order_id = ? AND body = ?",
                          (ORDER, ca.RESUMED)).fetchone()[0]


def test_a_client_pause_over_a_usage_limit_pause_survives_the_reset(w):
    _setup(w)
    with db.write(w.conn):
        assert ca.pause_order(w.conn, w.order(), "usage_limit", w.now) is not None
    ca.qs.store(w.conn, adapter.limit_key(ORDER), {"code": "usage_limit", "at": w.now,
                                                   "until": w.now + 60})
    w.tick()
    stopped = {s["session_id"]: s["stopped_at"] for s in w.sessions_of("lead")}
    w.client("pause", ORDER)  # accepted on an order already paused for the limit
    w.tick()
    assert (w.order()["state"], w.order()["reason"]) == ("paused", "client_pause")
    for _ in range(3):
        w.tick(advance=120)  # the limit resets meanwhile
    assert (w.order()["state"], w.order()["reason"]) == ("paused", "client_pause")
    assert _resumed_mail(w) == 0
    assert {s["session_id"]: s["stopped_at"] for s in w.sessions_of("lead")} == stopped
    w.client("resume", ORDER)
    w.tick()
    assert w.order()["state"] == "running" and _resumed_mail(w) >= 1


def _wrapper(path: Path) -> str:
    real = adapter.resolve_cluster_bin(None)
    path.write_text(f"#!/bin/sh\nexec '{real}' \"$@\"\n")
    path.chmod(0o755)
    return str(path)


def test_a_client_pause_during_a_guard_outage_is_not_lifted_when_the_guard_returns(
        w, tmp_path):
    exe = _wrapper(tmp_path / "bin-cluster")
    w.sup = sv.Supervisor(replace(w.sup.config, rt=Runtime(cluster_bin=exe)))
    _setup(w)
    os.unlink(exe)
    w.tick(advance=400)
    assert w.order()["reason"] == "guard_unavailable"
    w.client("pause", ORDER)
    w.tick()
    assert w.order()["reason"] == "client_pause"
    _wrapper(tmp_path / "bin-cluster")
    w.tick()
    assert (w.order()["state"], w.order()["reason"]) == ("paused", "client_pause")
    assert _resumed_mail(w) == 0


# -- 2. the safety fuse


def test_the_fuse_pauses_past_the_session_total_and_resume_raises_it(conn, cli, fake_claude,
                                                                    fake_gh, tmp_path):
    w = make(conn, cli, fake_claude, fake_gh, tmp_path, max_sessions_per_order=2)
    _setup(w)  # a lead and a worker: two sessions
    w.tick()
    o = w.order()
    assert (o["state"], o["reason"]) == ("paused", "ceiling")
    ev = [e for e in w.events("cluster_state") if e.get("reason") == "ceiling"][-1]
    assert (ev["sessions"], ev["max_sessions"]) == (2, 2) and ev["max_hours"] == 24.0
    for _ in range(3):
        w.tick()
    assert w.order()["state"] == "paused"  # never lifted by the supervisor
    out = w.client("resume", ORDER)
    assert out["state"] == "pending"
    w.tick()
    assert w.order()["state"] == "running"
    assert w.meta(ca.fuse_key(ORDER))["sessions"] == 4  # raised by the same amount
    w.tick()
    assert w.order()["state"] == "running"


def test_the_fuse_pauses_past_the_wall_hours(conn, cli, fake_claude, fake_gh, tmp_path):
    w = make(conn, cli, fake_claude, fake_gh, tmp_path, max_hours=0.01)
    _setup(w)
    w.tick(advance=60)
    o = w.order()
    assert (o["state"], o["reason"]) == ("paused", "ceiling")
    ev = [e for e in w.events("cluster_state") if e.get("reason") == "ceiling"][-1]
    assert ev["hours"] >= 0.01 and ev["max_hours"] == 0.01


def test_a_zero_fuse_is_off(conn, cli, fake_claude, fake_gh, tmp_path):
    w = make(conn, cli, fake_claude, fake_gh, tmp_path, max_sessions_per_order=0, max_hours=0)
    _setup(w)
    w.tick(advance=100000)
    assert w.order()["state"] == "running"


# -- 4. the hook path never fails open


def _script(path: Path, body: str) -> str:
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def test_the_cluster_path_is_absolute_and_executable_or_nothing_runs(tmp_path):
    with pytest.raises(VerbError) as e:
        adapter.resolve_cluster_bin(None, argv0="python", path=str(tmp_path))
    assert e.value.error == "cluster_bin_missing"
    with pytest.raises(VerbError):
        sv.Supervisor(sv.Config(rt=Runtime(cluster_bin="no-such-cluster-binary")))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = _script(bin_dir / "cluster", "exit 0")
    assert adapter.resolve_cluster_bin(None, argv0=exe, path="") == exe
    assert adapter.resolve_cluster_bin(None, argv0="python", path=str(bin_dir)) == exe
    sup = sv.Supervisor(sv.Config(rt=Runtime()))
    assert os.path.isabs(sup.rt.cluster_bin)


def test_the_hook_selftest_passes_on_the_real_hook():
    exe = adapter.resolve_cluster_bin(None)
    out = adapter.hook_selftest(exe)
    assert (out["allow"], out["push_default"]) == (0, 2)
    assert "cluster hook" not in out["command"]
    assert "trap _r TERM INT HUP QUIT; _w=0; while [ -e /" in out["command"]  # trap + swap wait
    prefix = f'; done; exec 3<&0; {harness.ALLOW_ENV}={harness.ALLOW_EXIT} {exe} "$_v" --home /'
    assert prefix in out["command"]


@pytest.mark.parametrize("body", ["exit 0", "exit 2", "cat >/dev/null; exit 1"])
def test_a_hook_that_fails_open_or_closed_refuses_the_supervisor(tmp_path, cluster_home, body):
    exe = _script(tmp_path / "cluster", body)
    with pytest.raises(VerbError) as e:
        adapter.hook_selftest(exe)
    assert e.value.error == "hook_selftest_failed"
    loop = sv.Loop(sv.Config(rt=Runtime(cluster_bin=exe)))
    with pytest.raises(VerbError):
        loop.run(once=True)
    assert loop.ticks == 0
    # and the lock was let go
    sv.acquire_lock(None).close()


def test_the_unit_carries_the_absolute_cluster_and_path_and_nothing_else(cluster_home):
    text = sv.unit_text(path="/opt/x/bin:/usr/bin", env={})
    env_lines = [line for line in text.splitlines() if line.startswith("Environment=")]
    assert env_lines == [f'Environment="CLUSTER_HOME={cluster_home}"',
                         'Environment="PATH=/opt/x/bin:/usr/bin"']
    exec_line = next(line for line in text.splitlines() if line.startswith("ExecStart="))
    assert exec_line.split("=", 1)[1].startswith("/")

    with_id = sv.unit_text(
        path="/opt/x/bin:/usr/bin",
        env={
            "GH_CONFIG_DIR": "/home/u/.config/gh-alt",
            "CLAUDE_CONFIG_DIR": "/home/u/.claude-alt",
            "GH_HOST": "ghe.example",
            "GH_TOKEN": "ghp_secret",
            "GITHUB_TOKEN": "gho_secret",
            "ANTHROPIC_API_KEY": "sk-ant-secret",
        },
    )
    id_lines = [line for line in with_id.splitlines() if line.startswith("Environment=")]
    assert id_lines == [
        f'Environment="CLUSTER_HOME={cluster_home}"',
        'Environment="PATH=/opt/x/bin:/usr/bin"',
        'Environment="GH_CONFIG_DIR=/home/u/.config/gh-alt"',
        'Environment="CLAUDE_CONFIG_DIR=/home/u/.claude-alt"',
        'Environment="GH_HOST=ghe.example"',
    ]
    for secret in ("GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY", "ghp_secret", "gho_secret",
                   "sk-ant-secret"):
        assert secret not in with_id


# -- 5. stop-all


def test_stop_all_stops_every_live_session_without_the_loop(w, cli):
    lead, tid = _setup(w)
    worker = w.worker(tid)["session_id"]
    code, out = cli("supervisor", "stop-all", "--order", ORDER)
    assert code == 0, out
    assert set(out["stopped"]) == {lead, worker} and out["remaining"] == []
    shorts = {w.session(s)["short_id"] for s in (lead, worker)}
    assert not [r for r in roster.list_all() if r.short_id in shorts and r.alive]
    assert all(w.session(s)["stopped_at"] for s in (lead, worker))
    code, out = cli("supervisor", "stop-all", "--order", "o-nope")
    assert code != 0


# -- 6. a lead replacement


def test_a_replaced_leads_own_open_questions_move_to_the_new_lead(w):
    lead, tid = _setup(w)
    code, q = w.as_(lead, "ask", "Which licence?")
    assert code == 0, q
    w.end_turn(lead)
    assert w.conn.execute("SELECT owner FROM questions").fetchone()[0] == "client"
    with db.write(w.conn):  # the parked lead is lost (its process went)
        machines.move_session(w.conn, lead, w.session(lead)["state"], "lost",
                              fields={"reason": "gone"})
    w.tick()
    w.tick()
    new = w.lead()["session_id"]
    assert new != lead
    row = w.conn.execute("SELECT * FROM questions WHERE question_id = ?",
                         (q["question_id"],)).fetchone()
    assert (row["asker_session_id"], row["state"]) == (new, "open")  # moved, not withdrawn
    text = w.claude.transcript(w.session(new)["short_id"])[0]["message"]["content"]
    assert f"{q['question_id']} [open]: Which licence?" in text
    assert "still open: now asked by you" in text
    # the client's answer reaches the new lead
    code, out = w.cli("answer", q["question_id"], "MIT.", "--command-id", "c-ans")
    assert code == 0, out
    code, waited = w.as_(new, "wait", "--timeout", "1")
    assert "MIT." in json.dumps(waited)


def test_a_lead_marked_lost_while_still_running_is_stopped_before_its_replacement(w):
    lead, tid = _setup(w)
    short = w.session(lead)["short_id"]
    assert [r for r in roster.list_all() if r.short_id == short and r.alive]
    with db.write(w.conn):  # what `settings_not_carried` does: lost, with no stop
        machines.move_session(w.conn, lead, w.session(lead)["state"], "lost",
                              fields={"reason": "settings_not_carried"})
    w.tick()
    w.tick()
    new = w.lead()["session_id"]
    assert new != lead
    assert not [r for r in roster.list_all() if r.short_id == short and r.alive]


# -- 9. a task's model and effort


def test_a_tasks_model_and_effort_reach_its_worker(w):
    w.push()
    w.tick()
    lead = w.lead()["session_id"]
    code, t = w.as_(lead, "task", "new", "--title", "First", "--brief", "Write a.txt",
                    "--model", "claude-test-1", "--effort", "low")
    assert code == 0, t
    w.end_turn(lead)
    w.tick()
    row = w.worker(t["task_id"])
    assert (row["model"], row["effort"]) == ("claude-test-1", "low")
    settings = json.loads(Path(row["settings_path"]).read_text())
    assert (settings["model"], settings["effortLevel"]) == ("claude-test-1", "low")


def test_spawn_refuses_a_bad_effort_or_model(w):
    from cluster import sessions

    w.push()
    w.tick()
    with pytest.raises(VerbError):
        sessions.spawn(w.conn, ORDER, "lead", effort="turbo")
    with pytest.raises(VerbError):
        sessions.spawn(w.conn, ORDER, "lead", model="x; rm -rf /")
