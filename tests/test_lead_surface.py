"""What a per-project lead reads and answers through: inbox and events filtered by project or
order, `answer --project`, and status saying why an order is paused or held"""

import json
import sqlite3
import time

import pytest
import rows
import verbworld as w

from cluster import adapter, db, schema, whyheld
from cluster import commands_apply as capply
from cluster import queuestate as qs
from cluster.orders import order_row


def ok_push(cli, order_id, project="p", *extra):
    code, out = cli("push", "--order-id", order_id, "--project", project, "--repo", "acme/app",
                    "--default-branch", "main", "--title", f"title {order_id}", "--brief", "b",
                    "--ci-check", "ci", *extra)
    assert code == 0, out
    return out


def set_state(conn, oid, state):
    with db.write(conn):
        conn.execute("UPDATE orders SET state = ? WHERE order_id = ?", (state, oid))


def client_ticked(cluster_home, at: float) -> None:
    (cluster_home / "client").mkdir(parents=True, exist_ok=True)
    (cluster_home / "client" / "state.json").write_text(json.dumps({"last_tick": at}))


# -- 1. inbox by project and order


def test_inbox_filters_by_project_and_order_and_every_row_carries_its_project(cli, conn):
    rows.order(conn, "o-1", "running", project="p")
    rows.order(conn, "o-2", "running", project="p")
    rows.order(conn, "x-1", "running", project="x")
    rows.order(conn, "f-1", "failed", project="x")
    rows.question(conn, "q-1", owner="client", order_id="o-1")
    rows.question(conn, "q-2", owner="client", order_id="o-2")
    rows.question(conn, "q-x", owner="client", order_id="x-1")
    rows.session(conn, "s-w", "working", order_id="x-1")
    with db.write(conn):
        conn.execute("UPDATE sessions SET stalled_at = 5")
    code, out = cli("inbox")
    assert code == 0
    assert [q["question_id"] for q in out["questions"]] == ["q-1", "q-2", "q-x"]
    for key in ("questions", "failed", "stalled"):
        assert out[key] and all(r["project"] for r in out[key]), key
    code, p = cli("inbox", "--project", "p")
    assert [q["question_id"] for q in p["questions"]] == ["q-1", "q-2"]
    assert (p["failed"], p["stalled"]) == ([], [])
    code, x = cli("inbox", "--project", "x")
    assert [q["question_id"] for q in x["questions"]] == ["q-x"]
    assert [f["order_id"] for f in x["failed"]] == ["f-1"]
    assert [(s["session_id"], s["project"]) for s in x["stalled"]] == [("s-w", "x")]
    code, one = cli("inbox", "--order", "o-2")
    assert [q["question_id"] for q in one["questions"]] == ["q-2"]
    assert cli("inbox", "--order", "nope")[1]["error"] == "unknown_order"
    code, out = cli("inbox", "--project", "x", "--order", "o-1")
    assert (code, out["error"]) == (2, "bad_args")


# -- 2. events by project and order, and from the end


def test_events_filter_by_project_and_order(cli):
    for oid, project in (("o-1", "p"), ("x-1", "x"), ("o-2", "p"), ("x-2", "x")):
        ok_push(cli, oid, project)
    code, page = cli("events", "--after", "0", "--project", "p")
    assert [e["order_id"] for e in page["events"]] == ["o-1", "o-2"]
    assert all(e["project"] == "p" for e in page["events"])
    # every id up to the newest was looked at: the cursor moves past the other project's
    assert page["next_after"] == 4
    code, page = cli("events", "--after", "0", "--project", "p", "--limit", "1")
    assert [e["order_id"] for e in page["events"]] == ["o-1"] and page["next_after"] == 1
    code, page = cli("events", "--after", "1", "--project", "p", "--limit", "1")
    assert [e["order_id"] for e in page["events"]] == ["o-2"] and page["next_after"] == 3
    code, page = cli("events", "--after", "0", "--order", "x-2")
    assert [e["id"] for e in page["events"]] == [4]
    code, none = cli("events", "--after", "0", "--project", "nobody")
    assert none["events"] == [] and none["next_after"] == 4
    # unfiltered: unchanged
    code, page = cli("events", "--after", "0", "--limit", "2")
    assert [e["id"] for e in page["events"]] == [1, 2] and page["next_after"] == 2


def test_events_tail_starts_near_the_end_and_continues(cli):
    for i in range(5):
        ok_push(cli, f"o-{i}", "p")
        ok_push(cli, f"x-{i}", "x")
    code, tail = cli("events", "--tail", "2", "--project", "p")
    assert code == 0
    assert [e["order_id"] for e in tail["events"]] == ["o-3", "o-4"]
    assert tail["next_after"] == 10
    ok_push(cli, "o-5", "p")
    ok_push(cli, "x-5", "x")
    code, more = cli("events", "--after", str(tail["next_after"]), "--project", "p")
    assert [e["order_id"] for e in more["events"]] == ["o-5"] and more["next_after"] == 12
    code, last = cli("events", "--tail", "1")
    assert [e["order_id"] for e in last["events"]] == ["x-5"] and last["next_after"] == 12
    code, one = cli("events", "--tail", "50", "--order", "x-0")
    assert [e["id"] for e in one["events"]] == [2]
    for bad in (["--tail", "0"], ["--tail", "1001"], ["--tail", "1", "--after", "0"], [],
                ["--tail", "5", "--limit", "2"]):
        code, out = cli("events", *bad)
        assert (code, out["error"]) == (2, "bad_args"), bad


def test_events_tail_on_an_empty_log(cli, conn):
    code, out = cli("events", "--tail", "5")
    assert (code, out["events"], out["next_after"]) == (0, [], 0)


# -- 3. answer --project


def test_client_answer_project_guard(cli, conn):
    rows.order(conn, "o-1", "running", project="p")
    rows.question(conn, "q-1", owner="client", order_id="o-1")
    code, out = cli("answer", "q-1", "yes", "--project", "x", "--command-id", "c-1")
    assert (code, out["error"], out["project"], out["expected"]) == (
        1, "wrong_project", "p", "x")
    assert "belongs to project 'p'" in out["detail"]
    # nothing recorded: the question is still open and the command id is still free
    assert conn.execute("SELECT state FROM questions").fetchone()[0] == "open"
    assert conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    code, out = cli("answer", "q-1", "yes", "--project", "p", "--command-id", "c-1")
    assert code == 0 and out["state"] == "answered"
    # without the flag: unchanged (an unknown question is still unknown_question)
    assert cli("answer", "q-9", "x", "--command-id", "c-2")[1]["error"] == "unknown_question"
    assert cli("answer", "q-9", "x", "--project", "p", "--command-id", "c-3")[1]["error"] == (
        "unknown_question")


def test_answer_project_guard_on_a_question_whose_order_is_gone(cli, conn):
    rows.order(conn, "o-1", "running")
    rows.question(conn, "q-1", owner="client", order_id="o-1")
    conn.execute("PRAGMA foreign_keys = OFF")
    with db.write(conn):
        conn.execute("DELETE FROM orders")
    code, out = cli("answer", "q-1", "yes", "--project", "p", "--command-id", "c-1")
    assert (code, out["error"], out["order_id"]) == (1, "order_missing", "o-1")
    assert "cannot be checked" in out["detail"]
    assert conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == 0


def test_lead_answer_project_guard(cli, conn):
    w.world(conn)
    as_ = w.caller(conn, cli)
    rows.question(conn, "q-1", owner=w.LEAD, order_id=w.ORDER)
    code, out = as_(w.LEAD, "answer", "q-1", "yes", "--project", "other")
    assert (code, out["error"]) == (1, "wrong_project")
    assert conn.execute("SELECT state FROM questions").fetchone()[0] == "open"
    code, out = as_(w.LEAD, "answer", "q-1", "yes", "--project", "p")
    assert code == 0, out
    assert conn.execute("SELECT state FROM questions").fetchone()[0] == "answered"


# -- 4. a pause: why, since when, who lifts it


def pause(conn, oid, reason, now):
    with db.write(conn):
        assert capply.pause_order(conn, order_row(conn, oid), reason, now) is not None


@pytest.mark.parametrize("state", ["finishing", "ready_for_main", "starting"])
def test_status_shows_a_ceiling_pause_held_in_place(cli, conn, state):
    rows.order(conn, "o-1", state)
    pause(conn, "o-1", "ceiling", 100.0)
    [c] = cli("status")[1]["projects"]["p"]["clusters"]
    assert c["state"] == state and c["reason"] is None     # state kept: it looked stuck
    p = c["pause"]
    assert (p["reason"], p["since"], p["held_in_place"], p["lifted_by"], p["until"]) == (
        "ceiling", 100.0, True, "resume", None)
    assert "cluster resume o-1" in p["detail"]
    # lifted: gone again
    with db.write(conn):
        capply.resume_order(conn, order_row(conn, "o-1"), "resume", 200.0)
    [c] = cli("status")[1]["projects"]["p"]["clusters"]
    assert "pause" not in c


@pytest.mark.parametrize("ended", ["cancelled", "merged", "failed"])
def test_an_ended_order_shows_no_pause_whatever_hold_key_it_left(cli, conn, ended):
    """Review of PR 33 (repro): only `resume_order` clears the hold key, so a cancelled or
    merged order showed "held in place; only `cluster resume` lifts it\""""
    rows.order(conn, "o-1", "finishing")
    pause(conn, "o-1", "ceiling", 100.0)
    set_state(conn, "o-1", ended)
    [c] = cli("status", "--order", "o-1")[1]["projects"]["p"]["clusters"]
    assert c["state"] == ended and "pause" not in c


@pytest.mark.parametrize("ended", ["cancelled", "merged", "failed"])
def test_an_order_that_ends_drops_its_hold_key(conn, ended):
    """The hold key goes with the order's end (cancel, merge, fail), not only at `resume`"""
    from cluster import machines

    rows.order(conn, "o-1", "finishing")
    rows.order(conn, "o-2", "finishing")
    pause(conn, "o-1", "ceiling", 100.0)
    pause(conn, "o-2", "ceiling", 100.0)
    with db.write(conn):
        machines.move_order(conn, "o-1", "finishing", ended, reason="test")
    assert capply.hold(conn, "o-1") is None
    assert capply.hold(conn, "o-2") is not None  # another order's hold stays


def test_a_cancel_command_drops_the_hold_key(cli, conn):
    rows.order(conn, "o-1", "ready_for_main")
    pause(conn, "o-1", "client_pause", 100.0)
    code, out = cli("cancel", "o-1", "--command-id", "c-1")
    assert code == 0, out
    capply.apply_pending(conn, 200.0)
    assert conn.execute("SELECT state FROM orders").fetchone()[0] == "cancelled"
    assert capply.hold(conn, "o-1") is None


def test_status_shows_a_moved_pause_and_a_usage_limit_the_cluster_lifts(cli, conn):
    rows.order(conn, "o-1", "running")
    rows.order(conn, "o-2", "finishing")
    pause(conn, "o-1", "client_pause", 50.0)
    with db.write(conn):
        qs.put(conn, adapter.limit_key("o-2"), {"code": "usage_limit", "at": 60.0,
                                                "until": 900.0, "attempts": 1})
    pause(conn, "o-2", "usage_limit", 60.0)
    out = cli("status")[1]["projects"]["p"]["clusters"]
    by = {c["order_id"]: c for c in out}
    assert by["o-1"]["state"] == "paused"
    assert {k: by["o-1"]["pause"][k] for k in ("reason", "since", "held_in_place",
                                               "lifted_by")} == {
        "reason": "client_pause", "since": 50.0, "held_in_place": False, "lifted_by": "resume"}
    p2 = by["o-2"]["pause"]
    assert (p2["reason"], p2["lifted_by"], p2["until"], p2["held_in_place"]) == (
        "usage_limit", "cluster", 900.0, True)
    assert "by itself" in p2["detail"]


def test_status_shows_a_pause_of_a_held_order(cli, conn):
    rows.order(conn, "o-1", "held")
    pause(conn, "o-1", "client_pause", 10.0)
    [c] = cli("status")[1]["projects"]["p"]["clusters"]
    assert c["pause"]["held_in_place"] and c["pause"]["lifted_by"] == "resume"
    assert c["held_why"]["reason"] == "release_pending"
    code, box = cli("inbox")
    [h] = box["held"]
    assert h["pause"]["reason"] == "client_pause"


def test_inbox_lists_paused_orders_with_who_lifts_them(cli, conn):
    rows.order(conn, "o-1", "finishing", project="p")
    rows.order(conn, "x-1", "running", project="x")
    pause(conn, "o-1", "ceiling", 10.0)
    pause(conn, "x-1", "guard_unavailable", 20.0)
    box = cli("inbox")[1]
    assert [(r["order_id"], r["project"], r["state"], r["reason"], r["lifted_by"])
            for r in box["paused"]] == [
        ("o-1", "p", "finishing", "ceiling", "resume"),
        ("x-1", "x", "paused", "guard_unavailable", "cluster")]
    assert [r["order_id"] for r in cli("inbox", "--project", "x")[1]["paused"]] == ["x-1"]


# -- 5. held orders: why, since when; the client loop


def test_status_says_why_each_held_order_waits(cli, conn, cluster_home):
    (cluster_home / "client.toml").write_text("cap = 2\nmax_ready = 0\n")
    client_ticked(cluster_home, time.time())
    for oid in ("o-1", "o-2", "o-3", "o-4"):
        ok_push(cli, oid)
    set_state(conn, "o-1", "running")
    out = cli("status")[1]["projects"]["p"]
    assert out["held"] == ["o-2", "o-3", "o-4"]
    why = {c["order_id"]: c.get("held_why") for c in out["clusters"]}
    assert why["o-1"] is None                                   # not held
    assert why["o-2"]["reason"] == "release_pending"
    assert "next tick" in why["o-2"]["detail"] and "down" not in why["o-2"]["detail"]
    assert (why["o-3"]["reason"], why["o-3"]["live_count"], why["o-3"]["cap"]) == ("cap", 1, 2)
    assert why["o-3"]["detail"] == "project cap reached: 1 live of cap 2, 1 held ahead of it"
    assert why["o-4"]["position"] == 3
    since = conn.execute("SELECT created_at FROM orders WHERE order_id = 'o-2'").fetchone()[0]
    assert why["o-2"]["since"] == since


def test_held_why_follows_the_running_loops_settings_not_an_edited_file(cli, conn,
                                                                        cluster_home):
    """Review of PR 33: the loop parses client.toml once; status must follow what it runs
    with, and say where the numbers came from when no loop published them"""
    ok_push(cli, "o-1")
    ok_push(cli, "o-2")
    set_state(conn, "o-1", "running")
    (cluster_home / "client.toml").write_text("cap = 5\n")      # edited, loop not restarted
    (cluster_home / "client").mkdir()
    (cluster_home / "client" / "state.json").write_text(json.dumps({
        "last_tick": time.time(),
        "config": {"cap": 1, "max_ready": 3, "tick_seconds": 2.0, "loaded_at": 7.0}}))
    why = held_of(cli, "o-2")
    assert (why["reason"], why["cap"], why["config_source"]) == ("cap", 1, "client_loop")
    assert "config_note" not in why
    box = cli("inbox")[1]
    assert box["client_loop"]["config"]["loaded_at"] == 7.0
    # no loop published its settings: the file, said so
    (cluster_home / "client" / "state.json").write_text(json.dumps({"last_tick": time.time()}))
    why = held_of(cli, "o-2")
    assert (why["reason"], why["cap"], why["config_source"]) == ("release_pending", 5,
                                                                 "client.toml")
    assert "running loop may not have loaded" in why["config_note"]
    # a file that does not parse: the defaults, said so
    (cluster_home / "client.toml").write_text("cap = 'x'\n")
    why = held_of(cli, "o-2")
    assert (why["cap"], why["config_source"]) == (3, "defaults")
    assert "does not parse" in why["config_note"]


def held_of(cli, oid):
    [c] = cli("status", "--order", oid)[1]["projects"]["p"]["clusters"]
    return c["held_why"]


def test_held_at_max_ready_and_with_unmet_dependencies(cli, conn, cluster_home):
    (cluster_home / "client.toml").write_text("cap = 5\nmax_ready = 1\n")
    client_ticked(cluster_home, time.time())
    ok_push(cli, "o-1")
    ok_push(cli, "o-2", "p", "--depends-on", "o-1")
    set_state(conn, "o-1", "ready_for_main")
    [held] = [c for c in cli("status")[1]["projects"]["p"]["clusters"] if c["state"] == "held"]
    why = held["held_why"]
    assert (why["reason"], why["ready_for_main"], why["max_ready"]) == ("max_ready", 1, 1)
    assert why["depends_on_unmet"] == ["o-1"]
    assert "await the owner's merge" in why["detail"] and "o-1" in why["detail"]


def test_inbox_says_the_client_loop_looks_down(cli, conn, cluster_home):
    ok_push(cli, "o-1")
    box = cli("inbox")[1]
    # no loop ever run on this home: a neutral fact, no warning
    assert (box["client_loop"]["loop"], box["client_loop"]["down"]) == ("never_run", False)
    assert "loop_down" not in box
    [h] = box["held"]
    assert (h["order_id"], h["project"], h["reason"]) == ("o-1", "p", "release_pending")
    assert h["detail"] == ("under the cap; no client loop has run on this home: release with"
                           " `cluster release o-1`")
    client_ticked(cluster_home, time.time() - 3600)
    box = cli("inbox")[1]
    assert box["client_loop"]["down"] and "looks down" in box["loop_down"]
    assert box["client_loop"]["loop"] == "down" and "looks down" in box["held"][0]["detail"]
    client_ticked(cluster_home, time.time())
    box = cli("inbox")[1]
    assert not box["client_loop"]["down"] and "loop_down" not in box
    assert "down" not in box["held"][0]["detail"]
    assert cli("inbox", "--project", "other")[1]["held"] == []


# -- 6. held experiment arms, explained by the rules the loop releases by


def in_experiment(conn, exp_id, *oids):
    with db.write(conn):
        for oid in oids:
            conn.execute("UPDATE orders SET experiment_id = ? WHERE order_id = ?", (exp_id, oid))


def why_held(cli):
    """Each held order's (reason, detail); `status` and `inbox` agree"""
    out = {c["order_id"]: c["held_why"] for c in cli("status")[1]["projects"]["p"]["clusters"]
           if c["state"] == "held"}
    for row in cli("inbox")[1]["held"]:
        assert {k: row[k] for k in out[row["order_id"]]} == out[row["order_id"]]
    return {oid: (w["reason"], w["detail"]) for oid, w in out.items()}


def test_ready_arms_count_once_against_max_ready(cli, conn, cluster_home):
    (cluster_home / "client.toml").write_text("cap = 3\nmax_ready = 2\n")
    client_ticked(cluster_home, time.time())
    for oid in ("a", "b", "c", "s-1", "s-2"):
        ok_push(cli, oid)
    in_experiment(conn, "exp-1", "a", "b", "c")
    for oid in ("a", "b", "c"):
        set_state(conn, oid, "ready_for_main")
    assert why_held(cli)["s-2"][0] == "release_pending"
    assert held_of(cli, "s-2")["ready_for_main"] == 1
    set_state(conn, "s-1", "ready_for_main")
    assert why_held(cli)["s-2"][0] == "max_ready"
    assert held_of(cli, "s-2")["ready_for_main"] == 2


def test_a_held_arm_explains_its_whole_experiment(cli, conn, cluster_home):
    (cluster_home / "client.toml").write_text("cap = 3\nmax_ready = 0\n")
    client_ticked(cluster_home, time.time())
    for oid in ("l-1", "l-2", "a", "b", "s-1"):
        ok_push(cli, oid)
    in_experiment(conn, "exp-1", "a", "b")
    set_state(conn, "l-1", "running")
    set_state(conn, "l-2", "running")
    waits = ("cap", "experiment exp-1 waits for 2 free slots (2/3 live)")
    assert why_held(cli) == {
        "a": waits, "b": waits,
        "s-1": ("cap", "project cap reached: 2 live of cap 3, 2 held ahead of it")}
    set_state(conn, "l-2", "merged")  # both fit: neither arm claims to wait
    why = why_held(cli)
    assert [why[o][0] for o in ("a", "b", "s-1")] == ["release_pending"] * 2 + ["cap"]
    set_state(conn, "l-2", "held")  # goes first and takes one of the two free slots
    ahead = ("cap", "experiment exp-1 waits for 2 free slots (1/3 live), 1 held ahead of it")
    why = why_held(cli)
    assert why["l-2"][0] == "release_pending" and why["a"] == why["b"] == ahead


def test_an_experiment_wider_than_the_cap_takes_no_slot_from_those_behind(cli, conn,
                                                                          cluster_home):
    (cluster_home / "client.toml").write_text("cap = 3\nmax_ready = 0\n")
    client_ticked(cluster_home, time.time())
    for oid in ("a", "b", "c", "d", "s-1"):
        ok_push(cli, oid)
    in_experiment(conn, "exp-1", "a", "b", "c", "d")
    why = why_held(cli)
    assert why.pop("s-1")[0] == "release_pending"
    assert why == {o: ("cap", "experiment exp-1 needs 4 slots (cap = 3)") for o in "abcd"}


def test_an_arm_names_exp_release_when_no_loop_has_run(cli, conn):
    ok_push(cli, "a")
    ok_push(cli, "b")
    in_experiment(conn, "exp-1", "a", "b")
    assert why_held(cli)["a"] == ("release_pending", "under the cap; no client loop has run on"
                                  " this home: release with `cluster exp release exp-1`")


@pytest.mark.parametrize("loop_ran", [True, False])
def test_an_arm_whose_experiment_can_never_be_released_says_so(cli, conn, cluster_home, tmp_path,
                                                               loop_ran):
    """Review of PR 216: `status` said "the loop releases it at its next tick" for ever"""
    (cluster_home / "client.toml").write_text("cap = 3\nmax_ready = 1\n")
    if loop_ran:
        client_ticked(cluster_home, time.time())
    spec = tmp_path / "exp.json"
    spec.write_text(json.dumps({
        "exp_id": "exp-1", "kind": "feature", "project": "p", "repo": "acme/app",
        "default_branch": "main", "title": "t", "brief": "b", "ci_checks": ["ci"],
        "arms": {n: {"harness_label": n} for n in ("one", "two", "three")}}))
    code, out = cli("exp", "push", str(spec), "--base-sha", "a" * 40)
    assert code == 0, out
    arms = cli("status")[1]["projects"]["p"]["held"]
    ok_push(cli, "s-1")
    assert "stranded" not in held_of(cli, arms[0]) and "stranded" not in held_of(cli, "s-1")
    set_state(conn, arms[1], "cancelled")
    why = why_held(cli)
    for oid in (arms[0], arms[2]):
        assert held_of(cli, oid)["stranded"] is True
        assert why[oid] == ("release_pending", (
            "experiment exp-1 can no longer start all its arms together (arm two is cancelled):"
            f" the client loop never releases it; `cluster release {oid}` starts this arm alone,"
            f" `cluster cancel {oid}` ends it"))
    assert cli("exp", "release", "exp-1", "--command-id", "c-1")[1]["error"] == "invalid_state"
    # they take no slot from the order behind them
    assert why["s-1"][0] == "release_pending" and "stranded" not in held_of(cli, "s-1")
    set_state(conn, "s-1", "ready_for_main")  # `max_ready` is not what holds them
    assert "can no longer start" in why_held(cli)[arms[0]][1]
    assert cli("release", arms[0], "--command-id", "c-2")[0] == 0  # what it says to run works


def test_project_held_on_a_store_from_before_experiments(conn, cluster_home):
    v4 = sqlite3.connect(":memory:", isolation_level=None)
    v4.row_factory = sqlite3.Row
    for ver in (1, 2, 3, 4):
        for stmt in schema.MIGRATIONS[ver]:
            v4.execute(stmt)
    (cluster_home / "client.toml").write_text("cap = 2\nmax_ready = 3\n")
    for store in (v4, conn):
        for oid, state in (("r-1", "ready_for_main"), ("r-2", "ready_for_main"),
                           ("l-1", "running"), ("o-1", "held"), ("o-2", "held")):
            rows.order(store, oid, state)
    old = whyheld.project_held(v4, "p")
    assert old == whyheld.project_held(conn, "p")  # as orders outside any experiment today
    assert [(w["reason"], w["ready_for_main"]) for w in old.values()] == [
        ("release_pending", 2), ("cap", 2)]
    assert old["o-2"]["detail"] == "project cap reached: 1 live of cap 2, 1 held ahead of it"
    v4.close()
