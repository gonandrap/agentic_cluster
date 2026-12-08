"""How often the supervisor reads the PR to the default branch from GitHub (`queue._final_due`)

The fake `gh` logs every call; simulated time is the queue tick's `now`. In `ready_for_main`
the PR is read when the default branch moves (a merge always moves it), when the order enters
the state, after a supervisor restart, on a client command, and otherwise once per
`ready_poll_s` (first hour) or `ready_poll_slow_s` (after). In `finishing` with CI pending: one
view per read, at most one per `finish_poll_s`, at once on a push of the integration branch.
"""

import json
import subprocess
from itertools import pairwise

import pytest
from queue_fix import (
    BRANCH,
    DEFAULT,
    OID,
    REPO,
    USER_DESK,
    World,
    complete,
    default_branch_violations,
    pr_number,
    qs,
    world,
)

from cluster import db, doctor, ghcmd, ghreads, graph, machines, queue, supervisor
from cluster.errors import VerbError


@pytest.fixture(autouse=True)
def _default_branch_untouched(fake_gh):
    yield
    assert default_branch_violations(fake_gh) == []


@pytest.fixture
def w(conn, tmp_path, fake_gh) -> World:
    made = world(conn, tmp_path, fake_gh)
    made.polls = {}  # the real cadence: the defaults
    return made


def _views(w: World, number: int) -> int:
    """`gh pr view <number>` calls, wherever `--repo` sits"""
    return len([c for c in w.gh.calls() if c["argv"][:2] == ["pr", "view"]
                and pr_number(c["argv"]) == number])



def _ready(w: World) -> int:
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    complete(w)
    # CI pending at the first read: the next is up to `finish_poll_s` (30 s) later
    w.drive(lambda: w.order()["state"] == "ready_for_main", approve=False, rounds=40,
            advance=2)
    return int(w.order()["main_pr"])


def _user(w: World, *argv: str) -> None:
    desk = w.tmp / USER_DESK
    desk.mkdir(exist_ok=True)
    subprocess.run(["gh", *argv, "--repo", REPO], check=True, capture_output=True, cwd=desk)


def _steady(w: World, number: int, seconds: float, step: float) -> list[float]:
    """Tick every `step` s for `seconds`; the times of the views made"""
    times: list[float] = []
    end = w.now + seconds
    while w.now < end:
        before = _views(w, number)
        w.tick(advance=step)
        times += [w.now] * (_views(w, number) - before)
    return times


def _record(w: World) -> dict:
    return qs.get(w.conn, qs.key(OID, "final_read")) or {}


# -- ready_for_main ---------------------------------------------------------------------------


def test_two_hours_waiting_with_nothing_changing_reads_about_60_plus_12_times(w):
    """At a 20 s tick the old loop read 360 times in two hours (3600 at the real 2 s tick):
    now once a minute during the first hour in the state, once per five minutes after"""
    number = _ready(w)
    entered = w.now
    times = _steady(w, number, 7200, 20)
    first_hour = [t for t in times if t - entered < 3600]
    second_hour = [t for t in times if t - entered >= 3600]
    assert 58 <= len(first_hour) <= 61, times
    assert 11 <= len(second_hour) <= 13, times
    gaps = [(a - entered, b - a) for a, b in pairwise(times)]
    assert all(g == 60 for at, g in gaps[1:] if at + g < 3600), gaps
    assert all(g == 300 for at, g in gaps if at >= 3600), gaps
    assert w.order()["state"] == "ready_for_main"


def test_the_backoff_boundary_follows_its_config_key(w):
    """The boundary (one hour by default), shortened through its key to keep the test fast"""
    w.polls = {"ready_slow_after_s": 600.0}
    number = _ready(w)
    entered = w.now
    times = _steady(w, number, 1800, 10)
    gaps = [(a - entered, b - a) for a, b in pairwise(times)]
    before = [g for at, g in gaps[1:] if at + g < 600]
    assert len(before) > 5 and set(before) == {60}, gaps
    assert {g for at, g in gaps if at >= 600} == {300}, gaps
    assert queue.READY_SLOW_AFTER_S == 3600.0


def test_a_merge_is_noticed_on_the_tick_after_the_default_branch_moves(w):
    number = _ready(w)
    _steady(w, number, 120, 2)  # settled into the cadence: the last read is fresh
    _user(w, "pr", "merge", str(number), "--merge")
    w.tick(advance=2)
    assert w.order()["state"] == "merged"
    [merged] = w.events("merged")
    assert merged["pr"] == number


def test_a_merge_in_the_slow_phase_is_still_noticed_at_once(w):
    w.polls = {"ready_slow_after_s": 300.0}  # the slow phase, sooner
    number = _ready(w)
    _steady(w, number, 400, 20)
    _user(w, "pr", "merge", str(number), "--squash")
    w.tick(advance=2)
    assert w.order()["state"] == "merged"


def test_a_close_without_merge_is_noticed_within_the_interval(w):
    number = _ready(w)
    _steady(w, number, 120, 2)
    _user(w, "pr", "close", str(number))
    closed_at = w.now
    while w.order()["state"] == "ready_for_main" and w.now - closed_at < 120:
        w.tick(advance=2)
    assert w.order()["state"] == "cancelled"
    assert w.now - closed_at <= 62


def test_a_close_in_the_slow_phase_is_noticed_within_the_slow_interval(w):
    w.polls = {"ready_slow_after_s": 300.0}  # the slow phase, sooner
    number = _ready(w)
    _steady(w, number, 400, 20)
    _user(w, "pr", "close", str(number))
    closed_at = w.now
    while w.order()["state"] == "ready_for_main" and w.now - closed_at < 600:
        w.tick(advance=10)
    assert w.order()["state"] == "cancelled"
    assert w.now - closed_at <= 310


def test_a_restart_reads_once_then_resumes_the_cadence(w, monkeypatch):
    w.polls = {"ready_slow_after_s": 300.0}  # the slow phase, sooner
    number = _ready(w)
    _steady(w, number, 400, 20)  # in the slow phase
    since = _record(w)["since"]
    monkeypatch.setattr(queue, "RUN", "another-process")
    times = _steady(w, number, 200, 10)
    assert len(times) == 1 and times[0] == w.now - 200 + 10  # the first tick after it
    assert _record(w)["run"] == "another-process" and _record(w)["since"] == since
    reasons = ghreads.summary(json.dumps(qs.get(w.conn, ghreads.KEY)), w.now)
    assert {"state": "ready_for_main", "trigger": "restart", "reads": 1,
            "failed": 0} in reasons["by"]


def test_entering_the_state_reads_on_the_next_tick(w):
    number = _ready(w)
    before = _views(w, number)
    w.tick(advance=2)
    assert _views(w, number) == before + 1
    assert _record(w)["state"] == "ready_for_main"


def test_a_client_command_reads_on_the_next_tick(w):
    number = _ready(w)
    _steady(w, number, 70, 2)
    before = _views(w, number)
    with db.write(w.conn):  # the client's `feedback merged` that GitHub refused (lag)
        w.conn.execute(
            "INSERT INTO commands (command_id, verb, issuer, order_id, mode, args, args_hash,"
            " state, created_at, applied_at) VALUES ('c-fb', 'feedback', 'client', ?, 'A', ?,"
            " 'h', 'failed', ?, ?)", (OID, json.dumps({"kind": "merged"}), w.now, w.now))
    w.tick(advance=2)
    assert _views(w, number) == before + 1
    w.tick(advance=2)
    assert _views(w, number) == before + 1


def test_a_failed_read_is_retried_with_backoff_and_not_swallowed(w, monkeypatch):
    number = _ready(w)
    _steady(w, number, 120, 2)
    real, failures = ghcmd.view, []

    def down(repo, n, fields=ghcmd.PR_FIELDS):
        if n == number:
            failures.append(w.now)
            raise ghcmd.GhError(["pr", "view", str(n)], 1, "", "HTTP 502: bad gateway")
        return real(repo, n, fields)

    monkeypatch.setattr(ghcmd, "view", down)
    _user(w, "pr", "merge", str(number), "--merge")
    main_before = _record(w)["main"]
    for _ in range(30):
        w.tick(advance=2)
    # retried, not every tick: the next tick, then 4, 8, 16, 32 s apart
    assert 4 <= len(failures) <= 7, failures
    gaps = [b - a for a, b in pairwise(failures)]
    assert gaps == sorted(gaps) and gaps[0] <= 2
    assert _record(w)["main"] == main_before  # a failed read never counts as one
    assert w.order()["state"] == "ready_for_main"
    assert [e for e in w.events("queue_error") if "bad gateway" in e["error"]]
    monkeypatch.setattr(ghcmd, "view", real)
    for _ in range(40):
        if w.order()["state"] == "merged":
            break
        w.tick(advance=2)
    assert w.order()["state"] == "merged"
    reads = ghreads.summary(json.dumps(qs.get(w.conn, ghreads.KEY)), w.now)
    assert reads["failed"] == len(failures)


def test_orders_released_by_a_merge_still_start(w, conn):
    """A dependant waiting at `finishing` on this order is released by the user's merge,
    noticed on the next tick, and asked to sync with the moved default branch"""
    from rows import order as row_order

    number = _ready(w)
    row_order(conn, "o-2", state="finishing", project="p")
    with db.write(conn):
        graph.add_edge(conn, kind="declared", from_type="order", from_id="o-2",
                       to_type="order", to_id=OID)
    assert not graph.order_ready_for_main(conn, "o-2")
    _steady(w, number, 120, 2)
    _user(w, "pr", "merge", str(number), "--merge")
    w.tick(advance=2)
    assert w.order()["state"] == "merged"
    assert graph.order_ready_for_main(conn, "o-2")
    assert qs.get(conn, qs.key("o-2", "sync")) is not None


# -- finishing --------------------------------------------------------------------------------


def _finishing_pending(w: World) -> tuple[int, str]:
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    complete(w)
    w.tick()
    number = int(w.order()["main_pr"])
    head = w.pr(number)["headRefOid"]
    w.gh.set_checks(head, {"ci": "PENDING"})
    w.tick()
    assert w.order()["state"] == "finishing"
    return number, head


def test_finishing_makes_one_view_per_read_and_at_most_one_per_30_s(w):
    number, _head = _finishing_pending(w)
    times = _steady(w, number, 300, 2)
    assert 9 <= len(times) <= 11, times
    assert all(b - a >= 30 for a, b in pairwise(times)), times
    assert len(times) == len(set(times))  # one view per read: never two in one tick
    assert w.order()["state"] == "finishing"


@pytest.mark.parametrize("result,state", [("SUCCESS", "ready_for_main"), ("FAILURE", "running")])
def test_finishing_notices_ci_turning_green_or_red_within_30_s(w, result, state):
    number, head = _finishing_pending(w)
    _steady(w, number, 45, 2)
    w.gh.set_checks(head, {"ci": result})
    changed = w.now
    while w.order()["state"] == "finishing" and w.now - changed < 60:
        w.tick(advance=2)
    assert w.order()["state"] == state
    assert w.now - changed <= 32


def test_finishing_reads_at_once_when_the_cluster_pushes_the_branch(w):
    number, _head = _finishing_pending(w)
    _steady(w, number, 10, 2)
    w.commit(DEFAULT, {"other.txt": "o\n"})  # the default branch moves: merged in, pushed
    before = _views(w, number)
    w.tick(advance=2)
    w.tick(advance=2)
    assert _views(w, number) >= before + 2  # the move, then the pushed head
    assert _record(w)["head"] == w.head(BRANCH)


# -- settings and observability ---------------------------------------------------------------


@pytest.mark.parametrize("key", supervisor.POLL_KEYS)
@pytest.mark.parametrize("bad", [0, -1, 0.0, float("nan"), float("inf"), True, "60"])
def test_a_zero_or_invalid_interval_is_refused(key, bad):
    with pytest.raises(VerbError) as exc:
        supervisor.Config(**{key: bad})
    assert exc.value.error == "bad_args"


def test_the_queue_refuses_a_zero_interval_too(w):
    with pytest.raises(VerbError):
        queue.tick(w.conn, OID, sessions=w.sessions, now=w.now, ready_poll_s=0)


def test_the_defaults_are_the_documented_cadence():
    c = supervisor.Config()
    assert (c.ready_poll_s, c.ready_poll_slow_s, c.ready_slow_after_s, c.finish_poll_s) == (
        60.0, 300.0, 3600.0, 30.0)


def test_doctor_reports_the_reads_of_the_last_hour_by_state_and_trigger(w):
    number = _ready(w)
    _steady(w, number, 200, 10)
    out = doctor.doctor(now=w.now)
    reads = out["gh_reads"]
    assert reads["window_s"] == 3600 and reads["total"] >= 4
    by = {(b["state"], b["trigger"]): b["reads"] for b in reads["by"]}
    assert by[("ready_for_main", "entered")] == 1
    assert by[("ready_for_main", "interval")] >= 3
    later = doctor.doctor(now=w.now + 7200)["gh_reads"]
    assert later["total"] == 0 and later["by"] == []


def test_the_read_log_drops_buckets_older_than_the_window(conn):
    for t in (0.0, 100.0, 5000.0):
        ghreads.note(conn, "ready_for_main", "interval", True, t)
    raw = qs.get(conn, ghreads.KEY)
    assert sorted(float(m) for m in raw["buckets"]) == [4980.0]
    assert ghreads.summary(json.dumps(raw), 5000.0)["total"] == 1


def test_a_red_watch_read_is_still_once_per_interval_and_counted(w):
    """An already-throttled path: unchanged, now counted as `running/interval`"""
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    complete(w)
    w.tick()
    number = int(w.order()["main_pr"])
    w.gh.set_checks(w.pr(number)["headRefOid"], {"ci": "FAILURE"})
    w.tick(advance=31)  # the read after the pending one
    assert w.order()["state"] == "running"
    times = _steady(w, number, 300, 2)
    assert 4 <= len(times) <= 6 and all(b - a >= 60 for a, b in pairwise(times))
    by = {(b["state"], b["trigger"]): b["reads"] for b in ghreads.summary(
        json.dumps(qs.get(w.conn, ghreads.KEY)), w.now)["by"]}
    assert by[("running", "interval")] == len(times)
    with db.write(w.conn):
        machines.move_order(w.conn, OID, "running", "cancelled", reason="cancelled")
