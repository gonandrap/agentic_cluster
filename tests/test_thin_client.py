"""The thin client end to end against a real store (design 4, build step 13)

The test plays the supervisor (moving orders, appending the events the supervisor will append);
the client sees the cluster only through `cluster <verb> --json` and GitHub only through the
fake `gh`.
"""

import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import rows
from fakes.fake_gh import init_remote, pr_create

from cluster import db, events, machines
from cluster.thin_client import answer, config, inbox, push, run_loop
from cluster.thin_client.client import Client
from cluster.thin_client.judge import AskUser
from cluster.thin_client.notify import DefaultNotifier
from cluster.thin_client.state import StateFile
from cluster.thin_client.transport import GhCli, InProcessTransport

REPO = "acme/app"
EXAMPLES = Path(__file__).parent.parent / "examples" / "orders"


class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class Supervisor:
    """What the supervisor will do, done by hand on the store"""

    def __init__(self, conn):
        self.conn = conn

    def state(self, oid: str) -> str:
        return self.conn.execute("SELECT state FROM orders WHERE order_id = ?",
                                 (oid,)).fetchone()[0]

    def move(self, oid: str, frm: str, to: str, reason: str | None = None, **sets: Any):
        with db.write(self.conn):
            machines.move_order(self.conn, oid, frm, to, reason=reason, sets=sets)

    def start(self, oid: str):
        self.move(oid, "starting", "running")

    def ready(self, oid: str, pr: int, url: str, head: str = "sha1", frm: str = "running"):
        if frm == "running":
            self.move(oid, "running", "finishing")
        self.move(oid, "finishing", "ready_for_main", main_pr=pr)
        with db.write(self.conn):
            self.conn.execute(
                "INSERT OR REPLACE INTO prs (order_id, number, base, head_sha, state, url,"
                " created_at, updated_at) VALUES (?, ?, 'main', ?, 'open', ?, 1, 1)",
                (oid, pr, head, url))
            events.append_for_order(self.conn, "ready_for_main", oid, pr=pr, url=url,
                                    head_sha=head)

    def apply_commands(self) -> list[tuple[str, dict]]:
        """Apply pending client commands as the supervisor will; returns (verb, args)"""
        done = []
        with db.write(self.conn):
            pending = self.conn.execute("SELECT * FROM commands WHERE state = 'pending'"
                                        " ORDER BY created_at, rowid").fetchall()
            for c in pending:
                args = json.loads(c["args"])
                if c["verb"] == "feedback":
                    to = {"merged": "merged", "closed": "cancelled",
                          "review": "running"}[args["kind"]]
                    state = self.state(c["order_id"])
                    machines.move_order(self.conn, c["order_id"], state, to,
                                        reason=f"feedback_{args['kind']}")
                machines.move_command(self.conn, c["command_id"], "pending", "applied")
                done.append((c["verb"], args))
        return done

    def question(self, oid: str, qid: str, text: str):
        with db.write(self.conn):
            self.conn.execute(
                "INSERT INTO questions (question_id, order_id, asker_session_id, owner, level,"
                " text, state, created_at) VALUES (?, ?, 's-lead', 'client', 5, ?, 'open', 1)",
                (qid, oid, text))
            events.append_for_order(self.conn, "question", oid, question_id=qid,
                                    asker_session_id="s-lead", owner="client", level=5,
                                    text=text, deadline=None)

    def escalate_to_client(self, oid: str, qid: str, text: str):
        with db.write(self.conn):
            self.conn.execute(
                "INSERT INTO questions (question_id, order_id, asker_session_id, owner, level,"
                " text, state, deadline, created_at)"
                " VALUES (?, ?, 's-w', 's-lead', 2, ?, 'open', 5, 1)", (qid, oid, text))
            machines.move_question(self.conn, qid, "open", "open", owner="s-lead",
                                   cause="explicit", sets={"owner": "client",
                                                           "deadline": None})

    def emit(self, type_: str, oid: str, **fields: Any):
        with db.write(self.conn):
            events.append_for_order(self.conn, type_, oid, **fields)


@pytest.fixture
def sup(conn) -> Supervisor:
    return Supervisor(conn)


@pytest.fixture
def remote(tmp_path, fake_gh):
    bare = init_remote(tmp_path / "remote.git")
    fake_gh.add_repo(REPO, bare)
    return bare


def open_main_pr(fake_gh, bare: Path, branch: str) -> tuple[int, str]:
    subprocess.run(["git", "--git-dir", str(bare), "branch", branch, "main"], check=True)
    with fake_gh.state.data() as data:
        url = pr_create(data, ["--repo", REPO, "--base", "main", "--head", branch,
                               "--title", "cluster", "--body", "the order"])
    return int(url.rsplit("/", 1)[1]), url


def set_pr(fake_gh, number: int, **fields: Any):
    with fake_gh.state.data() as data:
        for pr in data["prs"][REPO]:
            if pr["number"] == number:
                pr.update(fields)


class Harness:
    def __init__(self, home: Path, clock: Clock, **cfg: Any):
        self.home, self.clock = home, clock
        self.cfg = config.parse({"poll_seconds": 30, **cfg})
        self.out = io.StringIO()
        self.log = io.StringIO()
        self.state = StateFile(home / "client")
        self.transport = InProcessTransport()

    def client(self, **kw: Any) -> Client:
        """A fresh client process over the same state directory"""
        notifier = kw.pop("notifier", DefaultNotifier(self.cfg.notify_cmd, out=self.out))
        return Client(self.cfg, self.transport, GhCli(), notifier, AskUser(), self.state,
                      clock=self.clock, log=self.log, **kw)

    def lines(self) -> list[str]:
        return self.out.getvalue().splitlines()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def h(cluster_home, clock) -> Harness:
    return Harness(cluster_home, clock, cap=3)


def write_order(tmp_path: Path, oid: str, **extra: Any) -> Path:
    body = {"kind": "work_order", "order_id": oid, "project": "p", "repo": REPO,
            "default_branch": "main", "title": f"title {oid}", "brief": f"do {oid}",
            "ci_checks": ["ci"], **extra}
    path = tmp_path / f"{oid}.json"
    path.write_text(json.dumps(body))
    return path


def push_orders(h: Harness, tmp_path: Path, *oids: str):
    for oid in oids:
        out = push(write_order(tmp_path, oid), h.transport, h.state)
        assert out["ok"] and out["state"] == "held", out


def states(sup: Supervisor, *oids: str) -> list[str]:
    return [sup.state(o) for o in oids]


# -- cap and FIFO


def test_five_pushes_cap_three_release_fifo_as_clusters_leave_live(h, sup, tmp_path):
    oids = ["o-1", "o-2", "o-3", "o-4", "o-5"]
    push_orders(h, tmp_path, *oids)
    c = h.client()
    c.tick()
    assert states(sup, *oids) == ["starting"] * 3 + ["held"] * 2
    c.tick()  # nothing left live: no more releases
    assert states(sup, *oids)[3:] == ["held", "held"]
    for oid in oids[:3]:
        sup.start(oid)
    sup.move("o-2", "running", "failed", reason="lead_lost")
    c.tick()
    assert states(sup, *oids) == ["running", "failed", "running", "starting", "held"]
    sup.ready("o-1", 7, f"https://github.example/{REPO}/pull/7")  # ready_for_main is not live
    c.tick()
    assert states(sup, *oids)[4] == "starting"
    assert any(line.startswith("[failed o-2]") for line in h.lines())


def test_fourth_push_held_until_one_leaves_live(h, sup, tmp_path):
    """Design 7, step 13's acceptance: four pushes, three released, the fourth when one
    leaves live"""
    push_orders(h, tmp_path, "a", "b", "c", "d")
    c = h.client()
    c.tick()
    assert states(sup, "a", "b", "c", "d") == ["starting"] * 3 + ["held"]
    sup.start("b")
    sup.move("b", "running", "cancelled", reason="cancel")
    c.tick()
    assert sup.state("d") == "starting"


def test_cap_is_per_project_and_from_client_toml(cluster_home, clock, sup, tmp_path):
    (cluster_home / "client.toml").write_text("cap = 1\n")
    h = Harness(cluster_home, clock, **{"cap": config.load().cap})
    push(write_order(tmp_path, "x-1"), h.transport, h.state)
    push(write_order(tmp_path, "x-2"), h.transport, h.state)
    push(write_order(tmp_path, "y-1", project="q"), h.transport, h.state)
    h.client().tick()
    assert states(sup, "x-1", "x-2", "y-1") == ["starting", "held", "starting"]


# -- questions


def test_question_shown_once_answered_and_delivered(h, sup, tmp_path, conn):
    push_orders(h, tmp_path, "o-1")
    c = h.client()
    c.tick()
    sup.start("o-1")
    sup.question("o-1", "q-1", "Postgres or SQLite?")
    c.tick()
    c.tick()
    shown = [line for line in h.lines() if "q-1" in line]
    assert len(shown) == 1 and "Postgres or SQLite?" in shown[0]
    assert [q["question_id"] for q in inbox(h.state)["questions"]] == ["q-1"]

    out = answer("q-1", "SQLite", h.transport, h.state)
    assert out == {"ok": True, "question_id": "q-1", "state": "delivered"}
    row = conn.execute("SELECT state, answer, answered_by FROM questions").fetchone()
    assert tuple(row) == ("answered", "SQLite", "client")
    c.tick()
    rec = h.state.read()["questions"]["q-1"]
    assert (rec["state"], rec["answer"], rec["by"]) == ("delivered", "SQLite", "user")
    assert inbox(h.state)["questions"] == []
    assert len([line for line in h.lines() if "q-1" in line]) == 1


def test_escalated_question_text_comes_from_status(h, sup, tmp_path):
    push_orders(h, tmp_path, "o-1")
    c = h.client()
    c.tick()
    sup.start("o-1")
    sup.escalate_to_client("o-1", "q-9", "Keep the v1 API?")
    c.tick()
    assert [line for line in h.lines() if "q-9" in line] == [
        '[question q-9] o-1 (title o-1): Keep the v1 API? -- answer: cluster client answer'
        ' q-9 "<text>"']


def test_answer_recorded_when_cluster_unreachable_is_delivered_by_the_loop(h, sup, tmp_path,
                                                                           conn):
    push_orders(h, tmp_path, "o-1")
    c = h.client()
    c.tick()
    sup.start("o-1")
    sup.question("o-1", "q-1", "Which?")
    c.tick()

    class Down:
        def call(self, *argv):
            return 3, {"ok": False, "error": "busy"}

    out = answer("q-1", "This one", Down(), h.state)
    assert out["ok"] and out["delivered"] is False
    assert conn.execute("SELECT state FROM questions").fetchone()[0] == "open"
    c.tick()
    assert conn.execute("SELECT answer FROM questions").fetchone()[0] == "This one"
    assert h.state.read()["questions"]["q-1"]["state"] == "delivered"


def test_late_answer_to_a_question_no_longer_owned_is_refused_and_shown(h, sup, tmp_path):
    push_orders(h, tmp_path, "o-1")
    h.client().tick()
    sup.start("o-1")
    rows.question(sup.conn, "q-5", owner="s-lead")
    out = answer("q-5", "late", h.transport, h.state)
    assert out["ok"] is False and out["error"] == "answer_refused"
    assert inbox(h.state)["questions"][0]["state"] == "refused"


def test_unanswered_question_reminded_after_remind_minutes(h, sup, tmp_path, clock):
    push_orders(h, tmp_path, "o-1")
    c = h.client()
    c.tick()
    sup.start("o-1")
    sup.question("o-1", "q-1", "Which?")
    c.tick()
    clock.t += 29 * 60
    c.tick()
    assert not any(line.startswith("[reminder") for line in h.lines())
    clock.t += 2 * 60
    c.tick()
    c.tick()
    assert len([line for line in h.lines() if line.startswith("[reminder q-1]")]) == 1


# -- restart


def test_restart_mid_way_sends_no_duplicate(h, sup, tmp_path):
    push_orders(h, tmp_path, "o-1")
    h.client().tick()
    sup.start("o-1")
    sup.question("o-1", "q-1", "Which?")
    sup.emit("stalled", "o-1", session_id="s-w", minutes=30)
    first = h.client()
    first.drain_events()  # handled and queued, then the process dies before notifying
    assert h.lines() == []
    h.client().tick()  # restarted
    h.client().tick()  # and again
    assert len([line for line in h.lines() if "q-1" in line]) == 1
    assert len([line for line in h.lines() if line.startswith("[stalled o-1]")]) == 1
    assert inbox(h.state)["stalled"] == [{"order_id": "o-1", "session_id": "s-w",
                                          "minutes": 30}]


def test_replayed_events_change_nothing(h, sup, tmp_path):
    push_orders(h, tmp_path, "o-1")
    c = h.client()
    c.tick()
    sup.start("o-1")
    sup.question("o-1", "q-1", "Which?")
    sup.emit("learning", "o-1", session_id="s-w", text="tests need the db fixture")
    sup.emit("stalled", "o-1", session_id="s-w", minutes=30)
    sup.move("o-1", "running", "failed", reason="lead_lost")
    c.tick()
    with h.state.transaction() as data:  # a crash before the cursor was saved: replay all
        data["cursor"] = 0
    c.tick()
    assert len([line for line in h.lines() if "q-1" in line]) == 1
    assert len([line for line in h.lines() if line.startswith("[stalled o-1]")]) == 1
    assert len([line for line in h.lines() if line.startswith("[failed o-1]")]) == 1
    assert (h.home / "client" / "learnings.md").read_text().count("db fixture") == 1


def test_second_run_refused_while_one_holds_the_lock(cluster_home):
    import fcntl

    cluster_home.mkdir(parents=True, exist_ok=True)
    with open(cluster_home / "client.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        out = run_loop(config.Config(), once=True, transport=InProcessTransport())
    assert out["error"] == "client_running"


def test_run_stops_cleanly_when_asked(h):
    c = h.client()
    ticks = []
    c.tick = lambda: ticks.append(1)  # type: ignore[method-assign]
    c.run(lambda: len(ticks) >= 2, sleep=lambda s: None)
    assert len(ticks) == 2


# -- the PR to the default branch


def gh_argvs(fake_gh) -> list[list[str]]:
    return [c["argv"] for c in fake_gh.calls()]


def test_pr_ready_notified_once_merged_feedback_then_next_release(h, sup, tmp_path, fake_gh,
                                                                  remote, clock):
    h.cfg = config.parse({"cap": 1, "poll_seconds": 30})
    push_orders(h, tmp_path, "o-1", "o-2", "o-3")
    c = h.client()
    c.tick()
    sup.start("o-1")
    number, url = open_main_pr(fake_gh, remote, "cluster/k-o-1")
    sup.ready("o-1", number, url)
    c.tick()
    ready = [line for line in h.lines() if line.startswith("[ready o-1]")]
    assert len(ready) == 1 and url in ready[0]
    assert states(sup, "o-1", "o-2", "o-3") == ["ready_for_main", "starting", "held"]
    assert inbox(h.state)["ready"] == [{"order_id": "o-1", "title": "title o-1",
                                        "pr": number, "url": url}]
    clock.t += 31
    c.tick()  # still open: nothing to relay
    assert sup.apply_commands() == []

    set_pr(fake_gh, number, state="MERGED", mergeCommit={"oid": "m1"})  # the user clicks
    clock.t += 31
    c.tick()
    assert sup.apply_commands() == [("feedback", {"order_id": "o-1", "kind": "merged",
                                                  "text": None})]
    sup.start("o-2")
    sup.move("o-2", "running", "failed", reason="lead_lost")
    clock.t += 31
    c.tick()
    c.tick()
    assert states(sup, "o-1", "o-2", "o-3") == ["merged", "failed", "starting"]
    assert len([line for line in h.lines() if line.startswith("[ready o-1]")]) == 1
    assert len([line for line in h.lines() if line.startswith("[merged o-1]")]) == 1
    assert sup.apply_commands() == []  # merged once, never again
    assert all(argv[:2] == ["pr", "view"] for argv in gh_argvs(fake_gh))
    assert not any("merge" in argv[:2] for argv in gh_argvs(fake_gh))


def test_pr_closed_sends_closed_feedback(h, sup, tmp_path, fake_gh, remote, clock):
    push_orders(h, tmp_path, "o-1")
    c = h.client()
    c.tick()
    sup.start("o-1")
    number, url = open_main_pr(fake_gh, remote, "cluster/k-o-1")
    sup.ready("o-1", number, url)
    c.tick()
    set_pr(fake_gh, number, state="CLOSED")
    clock.t += 31
    c.tick()
    assert sup.apply_commands() == [("feedback", {"order_id": "o-1", "kind": "closed",
                                                  "text": None})]
    c.tick()
    assert sup.state("o-1") == "cancelled"
    assert [line for line in h.lines() if line.startswith("[cancelled o-1]")]
    clock.t += 31
    c.tick()
    assert sup.apply_commands() == []


def test_review_comments_relayed_once_then_ready_again_notifies_again(h, sup, tmp_path,
                                                                      fake_gh, remote, clock):
    push_orders(h, tmp_path, "o-1")
    c = h.client()
    c.tick()
    sup.start("o-1")
    number, url = open_main_pr(fake_gh, remote, "cluster/k-o-1")
    sup.ready("o-1", number, url, head="sha1")
    c.tick()
    set_pr(fake_gh, number, reviews=[
        {"id": "r1", "author": {"login": "owner"}, "state": "CHANGES_REQUESTED",
         "body": "Rename the table to saved_carts."},
        {"id": "r0", "author": {"login": "owner"}, "state": "APPROVED", "body": "ok"}])
    clock.t += 31
    c.tick()
    [(verb, args)] = sup.apply_commands()
    assert (verb, args["kind"]) == ("feedback", "review")
    assert args["text"] == "owner (CHANGES_REQUESTED): Rename the table to saved_carts."
    clock.t += 31
    c.tick()
    assert sup.apply_commands() == []
    assert sup.state("o-1") == "running"
    sup.ready("o-1", number, url, head="sha2")
    clock.t += 31
    c.tick()
    assert sup.apply_commands() == []  # the old review is not relayed twice
    assert len([line for line in h.lines() if line.startswith("[ready o-1]")]) == 2


def test_the_client_never_runs_gh_pr_merge():
    with pytest.raises(RuntimeError):
        GhCli().run("pr", "merge", "1", "--squash")


# -- learnings


def test_learnings_filed_once_to_the_default_file(h, sup, tmp_path):
    push_orders(h, tmp_path, "o-1")
    sup.emit("learning", "o-1", session_id="s-w", text="the CI needs\nNODE 22")
    h.client().tick()
    h.client().tick()
    text = (h.home / "client" / "learnings.md").read_text()
    assert text == "- [p] (o-1) the CI needs NODE 22\n"


def test_learnings_through_learn_cmd_retried_until_it_succeeds(cluster_home, clock, sup,
                                                               tmp_path):
    sink = tmp_path / "filed.jsonl"
    script = tmp_path / "learn.py"
    script.write_text(
        "import json, sys, pathlib\n"
        f"flag = pathlib.Path({str(tmp_path / 'learn-ok')!r})\n"
        "if not flag.exists():\n    flag.touch(); sys.exit(3)\n"
        f"open({str(sink)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n")
    h = Harness(cluster_home, clock,
                learn_cmd=f"{sys.executable} {script} add {{text}} --project {{project}}")
    push_orders(h, tmp_path, "o-1")
    sup.emit("learning", "o-1", session_id="s-w", text="use 'uv run'; never pip")
    h.client().tick()
    assert not sink.exists()
    h.client().tick()
    h.client().tick()
    assert [json.loads(x) for x in sink.read_text().splitlines()] == [
        ["add", "use 'uv run'; never pip", "--project", "p"]]


def test_learnings_not_filed_with_empty_learn_cmd_and_listed_by_inbox(h, sup, tmp_path, cli,
                                                                      cluster_home):
    (cluster_home / "client.toml").write_text('learn_cmd = ""\n')
    h.cfg = config.load()
    push_orders(h, tmp_path, "o-1")
    sup.emit("learning", "o-1", session_id="s-w", text="keep it")
    h.client().tick()
    assert not (h.home / "client" / "learnings.md").exists()
    code, out = cli("inbox")
    assert code == 0 and [x["text"] for x in out["learnings"]] == ["keep it"]
    (cluster_home / "client.toml").write_text('learn_cmd = "jarvis learn add {text}"\n')
    code, out = cli("inbox")
    assert out["learnings"] == []


# -- notifier


def test_notify_cmd_crash_loses_nothing_and_prints_once(cluster_home, clock, sup, tmp_path):
    sink = tmp_path / "notified.txt"
    script = tmp_path / "notify.py"
    script.write_text(
        "import sys, pathlib\n"
        f"flag = pathlib.Path({str(tmp_path / 'notify-ok')!r})\n"
        "if not flag.exists():\n    flag.touch(); raise SystemExit('crash')\n"
        f"open({str(sink)!r}, 'a').write(sys.argv[1] + '|' + sys.stdin.read())\n")
    h = Harness(cluster_home, clock, notify_cmd=f"{sys.executable} {script} {{kind}}")
    push_orders(h, tmp_path, "o-1")
    h.client().tick()
    sup.start("o-1")
    sup.question("o-1", "q-1", "Which?")
    h.client().tick()
    assert not sink.exists() and len(h.state.read()["outbox"]) == 1
    h.client().tick()
    h.client().tick()
    assert sink.read_text().count("question|[question q-1]") == 1
    assert len([line for line in h.lines() if "q-1" in line]) == 1
    assert h.state.read()["outbox"] == []


def test_a_raising_notifier_does_not_lose_the_notice(h, sup, tmp_path):
    class Flaky:
        def __init__(self):
            self.calls, self.got = 0, []

        def channels(self):
            return ["x"]

        def send(self, channel, notice):
            self.calls += 1
            if self.calls == 1:
                raise OSError("down")
            self.got.append(notice["key"])
            return True

    flaky = Flaky()
    push_orders(h, tmp_path, "o-1")
    c = h.client(notifier=flaky)
    c.tick()
    sup.start("o-1")
    sup.move("o-1", "running", "failed", reason="lead_lost")
    c.tick()
    c.tick()
    c.tick()
    assert flaky.got == ["failed:o-1"]


# -- the order file and `cluster client push`


def test_example_orders_validate():
    from cluster.thin_client import orderfile

    feature = orderfile.load(EXAMPLES / "feature.toml")
    work = orderfile.load(EXAMPLES / "work_order.toml")
    inv = orderfile.load(EXAMPLES / "investigation.toml")
    assert (feature.kind, feature.contract_kind) == ("feature", "work")
    assert work.depends_on == ["shop-saved-carts"] and work.model == "claude-sonnet-5"
    assert inv.order_id.startswith("shop-why-checkout-p95-doubled-last-week-")
    assert "Order kind: investigation" in inv.full_brief()
    assert f"docs/investigations/{inv.order_id}.md" in inv.full_brief()
    assert "Find the cause" in inv.brief


@pytest.mark.parametrize("change, error", [
    ({"kind": "chore"}, "kind must be"),
    ({"repo": "nope"}, "owner/name"),
    ({"ci_checks": []}, "ci_checks or test_cmd"),
    ({"surprise": 1}, "unknown keys"),
    ({"pr": 3}, "pr is required for a review"),
    ({"kind": "review"}, "pr is required for a review"),
    ({"depends_on": ["o-1"]}, "depend on itself"),
    ({"title": ""}, "title must be"),
    ({"bundle": "default"}, "name@version"),
    ({"brief_file": "x.md"}, "exactly one of brief"),
])
def test_bad_order_files_refused(tmp_path, change, error):
    from cluster.thin_client import orderfile

    path = write_order(tmp_path, "o-1", **change)
    with pytest.raises(orderfile.OrderFileError, match=error):
        orderfile.load(path)


def run_cli(*args: str) -> tuple[int, dict[str, Any]]:
    p = subprocess.run([sys.executable, "-m", "cluster", *args, "--json"], capture_output=True,
                       text=True)
    return p.returncode, json.loads(p.stdout.strip().splitlines()[-1])


def test_client_push_through_the_cli_subprocess(tmp_path, conn):
    code, out = run_cli("client", "push", str(EXAMPLES / "feature.toml"))
    assert code == 0 and out["ok"] and out["state"] == "held", out
    code, again = run_cli("client", "push", str(EXAMPLES / "feature.toml"))
    assert code == 0 and again["duplicate"] is True
    code, out = run_cli("client", "push", str(EXAMPLES / "work_order.toml"))
    assert code == 0, out
    row = conn.execute("SELECT kind, brief, depends_on, test_cmd FROM orders"
                       " WHERE order_id = 'shop-cart-badge'").fetchone()
    assert row["kind"] == "work" and row["brief"].startswith("Order kind: work order.")
    assert json.loads(row["depends_on"]) == ["shop-saved-carts"]
    bad = write_order(tmp_path, "o-x", repo="nope")
    code, out = run_cli("client", "push", str(bad))
    assert code == 2 and out["error"] == "bad_args"
    code, out = run_cli("client", "push", "--check", str(EXAMPLES / "investigation.toml"))
    assert code == 0 and out["checked"]
    code, out = run_cli("client", "run", "--once")
    assert code == 0 and out["ticks"] == 1
    assert conn.execute("SELECT state FROM orders WHERE order_id = 'shop-saved-carts'"
                        ).fetchone()[0] == "starting"
    code, out = run_cli("client", "inbox")
    assert code == 0 and out["questions"] == [] and out["ready"] == []


def test_bad_client_toml_is_bad_args(cluster_home):
    cluster_home.mkdir(parents=True, exist_ok=True)
    (cluster_home / "client.toml").write_text("cap = 0\n")
    code, out = run_cli("client", "inbox")
    assert code == 2 and "cap" in out["detail"]
    (cluster_home / "client.toml").write_text('judge = "model"\n')
    code, out = run_cli("client", "inbox")
    assert code == 2 and "v1" in out["detail"]


# -- `cluster inbox` (the verb)


def test_inbox_verb_lists_what_waits_on_the_client(h, sup, tmp_path, cli, conn):
    push_orders(h, tmp_path, "o-1", "o-2", "o-3")
    h.client().tick()
    for oid in ("o-1", "o-2", "o-3"):
        sup.start(oid)
    sup.question("o-1", "q-1", "Which?")
    rows.question(conn, "q-lead", owner="s-lead", order_id="o-1")  # not the client's
    sup.ready("o-2", 4, f"https://github.example/{REPO}/pull/4", head="abc")
    sup.move("o-3", "running", "failed", reason="lead_lost")
    rows.session(conn, "s-w", "working", order_id="o-1")
    with db.write(conn):
        conn.execute("UPDATE sessions SET stalled_at = 5 WHERE session_id = 's-w'")
    code, out = cli("inbox")
    assert code == 0 and out["contract"] == 1
    assert [q["question_id"] for q in out["questions"]] == ["q-1"]
    assert out["ready_for_main"] == [{"order_id": "o-2", "project": "p", "title": "title o-2",
                                      "pr": 4, "url": f"https://github.example/{REPO}/pull/4",
                                      "head_sha": "abc"}]
    assert [(f["order_id"], f["reason"]) for f in out["failed"]] == [("o-3", "lead_lost")]
    assert [s["session_id"] for s in out["stalled"]] == ["s-w"]
    code, out = cli("inbox", "--bogus")
    assert code == 2 and out["error"] == "bad_args"


def test_client_reads_the_cluster_only_through_verbs():
    """The client stands in for an external one: no module of it touches the store"""
    import ast

    allowed = {"boundary", "home", "client_verbs", "cli"}  # output, paths, argparse, verbs
    root = Path(__file__).parent.parent / "src" / "cluster" / "thin_client"
    for path in root.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                assert all(a.name.split(".")[0] != "sqlite3" for a in node.names), path.name
            elif isinstance(node, ast.ImportFrom) and node.level == 2:
                names = [node.module] if node.module else [a.name for a in node.names]
                assert set(names) <= allowed, (path.name, names)
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "sqlite3", path.name
