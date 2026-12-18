"""How often the supervisor reads the PR to the default branch from GitHub (`queue._final_due`)

The fake `gh` logs every call; simulated time is the queue tick's `now`. In `ready_for_main`
the PR is read when the default branch moves (a merge always moves it), when the order enters
the state, after a supervisor restart, on a client command, and otherwise once per
`ready_poll_s` (first hour) or `ready_poll_slow_s` (after). In `finishing` with CI pending: one
view per read, at most one per `finish_poll_s`, at once on a push of the integration branch.
"""

import json
import subprocess
import tempfile
from itertools import pairwise

import pytest
from gitfix import git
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
from supfix import make

from cluster import db, doctor, events, ghcmd, ghreads, graph, machines, queue, supervisor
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
            "failed": 0, "skipped": 0} in reasons["by"]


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
    # a 10 s tick (a third of `finish_poll_s`): a read on every tick would be 30 views. Every
    # simulated tick runs the queue's real git (fetches included), so 150 ticks of 2 s took
    # minutes and pushed CI's shard over its time limit
    times = _steady(w, number, 300, 10)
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


# -- review fixes: failures, merge lag, clock, entered, cleanup ------------------------------


def _seed_failing(w: World, fails: int) -> None:
    qs.store(w.conn, qs.key(OID, "final_read"),
             {**_record(w), "fails": fails, "retry_at": w.now - 1, "at": w.now - 3600})


def _break_reads(monkeypatch, number: int, exc: Exception) -> list[int]:
    real, seen = ghcmd.view, []

    def down(repo, n, fields=ghcmd.PR_FIELDS):
        if n == number:
            seen.append(1)
            raise exc
        return real(repo, n, fields)

    monkeypatch.setattr(ghcmd, "view", down)
    return seen


@pytest.mark.parametrize("fails", [1, 10, 1024, 10**6])
def test_a_failed_read_after_any_number_of_failures_is_recorded_and_bounded(w, monkeypatch,
                                                                             fails):
    """The back-off saturates: finite, never longer than the interval, the count capped; the
    failure is this order's `queue_error`, never an exception out of the tick"""
    number = _ready(w)
    _steady(w, number, 70, 2)
    _seed_failing(w, fails)
    seen = _break_reads(monkeypatch, number,
                        ghcmd.GhError(["pr", "view"], 1, "", "HTTP 502: bad gateway"))
    w.tick(advance=2)
    assert seen == [1]
    rec = _record(w)
    assert rec["fails"] == min(fails + 1, queue.FAILS_CAP)
    assert w.now < rec["retry_at"] <= w.now + queue.READY_POLL_S
    assert [e for e in w.events("queue_error") if "bad gateway" in e["error"]]
    for n in (1, 10, 1024, 10**6, 10**12):
        assert 0 < queue._backoff(n, 300.0) <= 300.0


def test_an_unexpected_error_in_the_read_is_the_orders_queue_error(w, monkeypatch):
    number = _ready(w)
    _steady(w, number, 70, 2)
    w.tick(advance=60)
    seen = _break_reads(monkeypatch, number, RuntimeError("socket gone"))
    r = w.tick(advance=60)  # returns: nothing escapes the tick
    assert seen == [1] and r.state == "ready_for_main"
    assert _record(w)["fails"] == 1
    assert [e for e in w.events("queue_error") if "socket gone" in e["error"]]


def test_an_hour_of_failed_reads_raises_one_event_and_a_doctor_problem(w, monkeypatch):
    number = _ready(w)
    _steady(w, number, 70, 2)
    real = ghcmd.view
    _break_reads(monkeypatch, number, ghcmd.GhError(["pr", "view"], 1, "", "HTTP 502"))
    start = w.now
    while w.now - start < queue.READ_FAIL_REPORT_S + 400:
        w.tick(advance=20)
    [ev] = w.events("final_read_failing")
    assert ev["pr"] == number and ev["state"] == "ready_for_main"
    report = doctor.doctor(now=w.now)
    assert [f["order_id"] for f in report["final_read_failing"]] == [OID]
    assert any(OID in p and f"PR #{number}" in p for p in report["problems"])
    monkeypatch.setattr(ghcmd, "view", real)
    w.tick(advance=queue.READY_POLL_SLOW_S)  # the back-off never exceeds the slow interval
    assert not _record(w).get("fails")
    assert doctor.doctor(now=w.now)["final_read_failing"] == []


class _Lagging:
    """GitHub answering OPEN for `lag` seconds after a merge"""

    def __init__(self, w: World, monkeypatch, number: int, lag: float):
        self.w, self.number, self.lag = w, number, lag
        self.merged_at: float | None = None
        self.real = ghcmd.view
        monkeypatch.setattr(ghcmd, "view", self.view)

    def view(self, repo, n, fields=ghcmd.PR_FIELDS):
        out = self.real(repo, n, fields)
        if (n == self.number and self.merged_at is not None
                and self.w.now < self.merged_at + self.lag and out.get("state") == "MERGED"):
            out = {**out, "state": "OPEN", "mergeCommit": None}
        return out


@pytest.mark.parametrize("slow", [False, True])
def test_a_merge_github_reports_late_is_seen_by_the_burst(w, monkeypatch, slow):
    """The move's read still says OPEN; the burst after it (5, 15, 30, 60 s) sees the merge"""
    if slow:
        w.polls = {"ready_slow_after_s": 300.0}
    number = _ready(w)
    # re-synced a moment ago: the move's OPEN read does not send it back to `finishing`
    queue.set_resync_interval(w.conn, OID, 10**6)
    qs.store(w.conn, qs.key(OID, "resync_at"), w.now)
    _steady(w, number, 400 if slow else 70, 2)
    lag = _Lagging(w, monkeypatch, number, 10.0)
    _user(w, "pr", "merge", str(number), "--merge")
    lag.merged_at = w.now
    while w.order()["state"] != "merged" and w.now - lag.merged_at < 400:
        w.tick(advance=2)
    assert w.order()["state"] == "merged"
    assert w.now - lag.merged_at <= 18


class _Trunk:
    """One clone pushing to the default branch: a move is one commit and one push"""

    def __init__(self, w: World):
        self.dir = tempfile.mkdtemp(dir=w.tmp)
        git("clone", "-q", "-b", DEFAULT, str(w.bare), self.dir)
        self.n = 0

    def move(self) -> None:
        self.n += 1
        git("commit", "-q", "--allow-empty", "-m", f"move {self.n}", cwd=self.dir)
        git("push", "-q", "origin", f"HEAD:refs/heads/{DEFAULT}", cwd=self.dir)


def test_a_default_branch_moving_every_20_s_for_an_hour_stays_within_the_bound(w):
    """The documented cost: move and burst reads at most `BURST_BUDGET` an hour, then the
    interval's; every move is seen, the skipped ones are counted; nothing re-syncs here (a
    long resync interval). At 10 s ticks no two reads fall within `MOVE_GAP_S`: the gap has
    its own test at 2 s ticks (`test_a_move_right_after_a_burst_read_waits_out_the_gap`)"""
    number = _ready(w)
    queue.set_resync_interval(w.conn, OID, 10**6)
    qs.store(w.conn, qs.key(OID, "resync_at"), w.now)
    _steady(w, number, 70, 10)
    trunk, before, start = _Trunk(w), _views(w, number), w.now
    times: list[float] = []
    # a 10 s tick (every tick fetches): each move is fetched on the tick after it, and a
    # burst read can fall between two moves; 360 ticks, where 2 s ticks (1800) took the CI
    # shard over its time limit
    while w.now - start < 3600:
        if int(w.now - start) % 20 == 0:
            trunk.move()
        b = _views(w, number)
        w.tick(advance=10)
        times += [w.now] * (_views(w, number) - b)
    assert w.order()["state"] == "ready_for_main"
    reads = _views(w, number) - before
    assert reads <= queue.BURST_BUDGET + 3600 / queue.READY_POLL_S, reads  # 120
    assert reads >= queue.BURST_BUDGET, reads
    assert all(b - a >= queue.MOVE_GAP_S for a, b in pairwise(times)), times
    by = {(b["state"], b["trigger"]): b for b in ghreads.summary(
        json.dumps(qs.get(w.conn, ghreads.KEY)), w.now)["by"]}
    spent = by[("ready_for_main", "default-branch-moved")]["reads"] + by.get(
        ("ready_for_main", "burst"), {"reads": 0})["reads"]
    assert spent <= queue.BURST_BUDGET
    moved = by[("ready_for_main", "default-branch-moved")]
    assert moved["skipped"] >= 60
    assert moved["reads"] + moved["skipped"] == trunk.n == 180  # every move seen


def test_a_move_right_after_a_burst_read_waits_out_the_gap(w):
    """`MOVE_GAP_S`: at 2 s ticks a move every 20 s is read on the tick after it, then the burst
    (5, 15 s); the next move comes 4 s after the 15 s burst read, so its read waits a tick, until
    the gap since that read passed"""
    number = _ready(w)
    queue.set_resync_interval(w.conn, OID, 10**6)
    qs.store(w.conn, qs.key(OID, "resync_at"), w.now)
    _steady(w, number, 70, 10)
    trunk, start = _Trunk(w), w.now
    times: list[float] = []
    while w.now - start < 60:
        if int(w.now - start) % 20 == 0:
            trunk.move()
        b = _views(w, number)
        w.tick(advance=2)
        times += [w.now - start] * (_views(w, number) - b)
    assert len(times) == len(set(times)), times
    assert all(b - a >= queue.MOVE_GAP_S for a, b in pairwise(times)), times
    # the second move (at 20 s, fetched at 22 s) follows the burst read at 18 s
    assert [t for t in times if t <= 20][:3] == [2, 8, 18], times
    assert min(t for t in times if t > 20) == 18 + 6, times  # not 22: the gap held it
    moved = {(b["state"], b["trigger"]): b for b in ghreads.summary(
        json.dumps(qs.get(w.conn, ghreads.KEY)), w.now)["by"]}[
        ("ready_for_main", "default-branch-moved")]
    assert moved["reads"] == trunk.n == 3 and moved["skipped"] == 0


def _spend_budget(w: World) -> None:
    rec = _record(w)
    qs.store(w.conn, qs.key(OID, "final_read"),
             {**rec, "burst_reads": [w.now - i for i in range(queue.BURST_BUDGET)]})


def test_a_merge_with_the_budget_spent_is_seen_within_the_interval(w, monkeypatch):
    number = _ready(w)
    queue.set_resync_interval(w.conn, OID, 10**6)
    qs.store(w.conn, qs.key(OID, "resync_at"), w.now)
    _steady(w, number, 70, 2)
    _spend_budget(w)
    lag = _Lagging(w, monkeypatch, number, 10.0)
    _user(w, "pr", "merge", str(number), "--merge")
    lag.merged_at = w.now
    while w.order()["state"] != "merged" and w.now - lag.merged_at < 400:
        w.tick(advance=2)
    assert w.order()["state"] == "merged"
    assert w.now - lag.merged_at <= queue.READY_POLL_S + 2
    skipped = ghreads.summary(json.dumps(qs.get(w.conn, ghreads.KEY)), w.now)["skipped"]
    assert skipped == 1  # the move, counted once


def test_a_merge_with_the_budget_spent_is_seen_at_once_on_the_client_signal(w):
    number = _ready(w)
    queue.set_resync_interval(w.conn, OID, 10**6)
    qs.store(w.conn, qs.key(OID, "resync_at"), w.now)
    _steady(w, number, 70, 2)
    _spend_budget(w)
    _user(w, "pr", "merge", str(number), "--merge")
    w.tick(advance=2)
    assert w.order()["state"] == "ready_for_main"  # the move's read was not made
    with db.write(w.conn):  # the client's `feedback merged`
        w.conn.execute(
            "INSERT INTO commands (command_id, verb, issuer, order_id, mode, args, args_hash,"
            " state, created_at, applied_at) VALUES ('c-fb', 'feedback', 'client', ?, 'A', ?,"
            " 'h', 'failed', ?, ?)", (OID, json.dumps({"kind": "merged"}), w.now, w.now))
    w.tick(advance=2)
    assert w.order()["state"] == "merged"


def test_the_clock_going_back_past_the_last_read_reads_instead_of_stalling(w):
    number = _ready(w)
    _steady(w, number, 70, 2)
    before = _views(w, number)
    w.tick(advance=-600)  # the wall clock stepped back ten minutes
    assert _views(w, number) == before + 1
    times = _steady(w, number, 130, 2)
    assert 2 <= len(times) <= 3, times  # the cadence resumes from the new clock


def test_a_retry_set_before_the_clock_went_back_is_not_waited_out(w):
    number = _ready(w)
    _steady(w, number, 70, 2)
    _seed_failing(w, 3)
    # the read failed with the interval's trigger pending; its retry is due in 5 s
    qs.store(w.conn, qs.key(OID, "final_read"),
             {**_record(w), "retry_at": w.now + 5, "at": w.now - 3700})
    w.now -= 3600  # back an hour: the stored retry is an hour and 5 s away
    before = _views(w, number)
    w.tick(advance=2)
    assert _views(w, number) == before + 1


def test_a_hold_in_place_does_not_restart_the_hour(w):
    w.polls = {"ready_slow_after_s": 300.0}
    number = _ready(w)
    _steady(w, number, 400, 20)
    since = _record(w)["since"]
    with db.write(w.conn):  # a hold and a resume in place: `to` equals `from`
        for reason in ("hold", "resume"):
            events.append_for_order(w.conn, "cluster_state", OID, ts=w.now,
                                    **{"from": "ready_for_main", "to": "ready_for_main",
                                       "reason": reason})
    times = _steady(w, number, 600, 20)
    assert _record(w)["since"] == since
    assert len(times) <= 3, times  # still the slow cadence


def test_the_read_record_goes_with_the_order(w):
    number = _ready(w)
    _steady(w, number, 70, 2)
    assert _record(w)
    _user(w, "pr", "merge", str(number), "--merge")
    w.tick(advance=2)
    assert w.order()["state"] == "merged" and _record(w) == {}


def test_a_ci_timeout_pause_in_finishing_reads_at_the_finishing_cadence(conn, tmp_path,
                                                                       fake_gh):
    w = world(conn, tmp_path, fake_gh, ci_timeout_min=1)
    w.polls = {}
    number, _head = _finishing_pending(w)
    for _ in range(60):
        if qs.get(w.conn, qs.key(OID, f"ci_timeout/{number}")):
            break
        w.tick(advance=10)
    assert qs.get(w.conn, qs.key(OID, f"ci_timeout/{number}")), w.results[-1]
    times = _steady(w, number, 300, 2)
    assert 9 <= len(times) <= 11, times
    assert w.order()["state"] == "finishing"


def test_the_default_cadence_end_to_end_on_the_supervisor(conn, cli, fake_claude, fake_gh,
                                                          tmp_path):
    """No fast-poll fixture: the supervisor's own defaults on simulated time, from push to
    `ready_for_main`, an hour waiting (about 60 reads), then the user's merge"""
    sw = make(conn, cli, fake_claude, fake_gh, tmp_path, finish_poll_s=queue.FINISH_POLL_S)
    assert sw.sup.config.finish_poll_s == queue.FINISH_POLL_S
    assert sw.sup.config.ready_poll_s == queue.READY_POLL_S
    sw.push()
    sw.tick()
    lead = sw.lead()["session_id"]
    code, t1 = sw.as_(lead, "task", "new", "--title", "One", "--brief", "Write a.txt")
    assert code == 0, t1
    tid = t1["task_id"]
    sw.end_turn(lead)
    sw.tick()
    sw.work(tid, {"a.txt": "a\n"})
    sw.until(lambda: sw.review_pending() != [] or sw.task(tid)["state"] == "integrated")
    sw.until(lambda: sw.task(tid)["state"] == "integrated", rounds=60)
    code, out = sw.as_(lead, "complete", "--summary", "Done.")
    assert code == 0, out
    sw.end_turn(lead)
    sw.until(lambda: sw.order()["state"] == "ready_for_main", rounds=60, advance=5)
    number = int(sw.order()["main_pr"])

    def views() -> int:
        return len([c for c in sw.gh.calls() if c["argv"][:2] == ["pr", "view"]
                    and pr_number(c["argv"]) == number])

    before, start = views(), sw.now
    while sw.now - start < 3600:
        sw.now += 10
        r = sw.sup.tick(sw.conn, sw.now)
        assert not r.errors, r.errors
    assert 55 <= views() - before <= 62, views() - before
    desk = tmp_path / USER_DESK
    desk.mkdir(exist_ok=True)
    subprocess.run(["gh", "pr", "merge", str(number), "--repo", REPO, "--merge"], check=True,
                   capture_output=True, cwd=desk)
    sw.until(lambda: sw.order()["state"] == "merged", green=False, rounds=3)


def test_one_orders_failure_does_not_stop_the_others_in_the_inline_queue(
        conn, cli, fake_claude, fake_gh, tmp_path, monkeypatch):
    sw = make(conn, cli, fake_claude, fake_gh, tmp_path)
    ticked: list[str] = []

    def fake_tick(conn, oid, **kw):
        ticked.append(oid)
        if oid == "o-a":
            raise RuntimeError("boom")
        return queue.TickResult(oid, "running")

    monkeypatch.setattr(supervisor, "_orders", lambda conn, states: [
        {"order_id": "o-a"}, {"order_id": "o-b"}])
    monkeypatch.setattr(supervisor.capply, "hold", lambda conn, oid: None)
    monkeypatch.setattr(queue, "tick", fake_tick)
    with pytest.raises(RuntimeError, match="boom"):
        sw.sup.stage_queue(conn, sw.now)
    assert sorted(ticked) == ["o-a", "o-b"]
