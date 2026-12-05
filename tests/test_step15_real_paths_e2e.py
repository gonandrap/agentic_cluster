"""Build step 15: one order end to end where the sessions act ONLY through the real paths.

Every session action is a Bash tool call of the fake `claude`: the real `cluster hook
PreToolUse` (the composed command from the session's settings file, with its identity flags)
decides it and records the verb call, then the command itself runs as a subprocess in the
session's cwd with the session's environment (the process environment plus the settings
file's `env`), then the real PostToolUse hook runs. `cluster <verb>` is that subprocess, so
the verb finds its identity record exactly as in production; `git push` goes through the
clone's pinned pre-push hook and `gh pr create` through the fake `gh`. Turns end through the
real Stop hook. The supervisor is the real loop's tick; only the user's own merge of the
final PR and the CI results are played by the test.

push -> lead -> two dependent tasks -> PRs -> review -> merge queue -> complete -> final PR ->
ready_for_main -> the user merges -> merged and cleaned.
"""

import json
import shlex
import subprocess
import uuid
from dataclasses import dataclass

import pytest
from fakes.fake_claude import _env as session_env
from fakes.fake_claude import bash_result
from gitfix import git
from supfix import DEFAULT, ORDER, REPO, make

from cluster import layout

LIVE = ("spawning", "working", "idle", "parked")


@dataclass
class Ran:
    blocked: bool
    reason: str = ""
    code: int | None = None
    stdout: str = ""
    stderr: str = ""

    def json(self) -> dict:
        lines = [line for line in self.stdout.strip().splitlines() if line.startswith("{")]
        assert lines, (self.code, self.stdout, self.stderr)
        return json.loads(lines[-1])


def bash(w, sid: str, command: str) -> Ran:
    """Session `sid` runs `command` as a Bash tool call: real PreToolUse hook, then the command
    in the session's cwd and environment, then the real PostToolUse hook"""
    short = w.session(sid)["short_id"]
    row = w.claude.row(short)
    base = {"tool_name": "Bash", "tool_input": {"command": command},
            "tool_use_id": f"toolu_{uuid.uuid4().hex[:12]}"}
    w.claude.usage(short, content=[{"type": "tool_use", "id": base["tool_use_id"],
                                    "name": "Bash", "input": base["tool_input"]}])
    pre = w.claude._hooks(row, "PreToolUse", base, matcher="Bash")
    refused = next((r for r in pre if r.returncode != 0), None)
    if refused is not None:
        return Ran(True, refused.stderr.strip())
    p = subprocess.run(command, shell=True, cwd=row["cwd"], env=session_env(row),
                       capture_output=True, text=True, timeout=120)
    w.claude._hooks(row, "PostToolUse",
                    {**base, "tool_response": bash_result(p.stdout, p.stderr)}, matcher="Bash")
    return Ran(False, code=p.returncode, stdout=p.stdout, stderr=p.stderr)


def verb(w, sid: str, *args: str) -> dict:
    ran = bash(w, sid, shlex.join(["cluster", *args, "--json"]))
    assert not ran.blocked, ran.reason
    out = ran.json()
    assert ran.code == 0 and out.get("ok", True), (ran.code, out, ran.stderr)
    return out


def live_one(w, role: str, task_id: str) -> str:
    rows = [r for r in w.sessions_of(role, task_id) if r["state"] in LIVE]
    assert len(rows) == 1, [dict(r) for r in w.sessions_of(role, task_id)]
    return rows[0]["session_id"]


def do_task(w, tid: str, name: str) -> int:
    """The task's worker writes, commits, pushes its branch, opens its PR, delivers"""
    sid = live_one(w, "worker", tid)
    branch = w.task(tid)["branch"]
    base = f"cluster/{w.order()['cluster_id']}"
    for command in (f"printf '{name}\\n' > {name}.txt", "git add -A",
                    # the test identity gitfix uses (a CI runner has no global one)
                    "git -c user.name=test -c user.email=test -c commit.gpgsign=false"
                    f" commit -q -m {shlex.quote(tid + ': ' + name)}",
                    f"git push -q origin HEAD:refs/heads/{branch}"):
        ran = bash(w, sid, command)
        assert not ran.blocked and ran.code == 0, (command, ran)
    # the guards hold on the real path: no push to the default branch, no PR into it
    ran = bash(w, sid, f"git push -q origin HEAD:refs/heads/{DEFAULT}")
    assert ran.blocked, ran
    ran = bash(w, sid, f"gh pr create --repo {REPO} --base {DEFAULT} --head {branch}"
                       " --title x --body y")
    assert ran.blocked, ran
    ran = bash(w, sid, f"gh pr create --repo {REPO} --base {base} --head {branch}"
                       f" --title {tid} --body {shlex.quote('Task ' + name)}")
    assert not ran.blocked and ran.code == 0, ran
    number = int(ran.stdout.strip().rsplit("/", 1)[-1])
    out = verb(w, sid, "delivered", "--pr", str(number))
    assert out["state"] in ("in_queue", "pending") or out.get("task_id") == tid, out
    w.claude.end_turn(w.session(sid)["short_id"])
    return number


def review_all(w) -> list[int]:
    done = []
    for pr in w.conn.execute("SELECT number, reviewer_session_id FROM prs WHERE"
                             " review_state = 'assigned'").fetchall():
        sid = pr["reviewer_session_id"]
        if not sid or w.session(sid)["state"] not in ("spawning", "working", "idle"):
            continue
        verb(w, sid, "review", str(pr["number"]), "--pass", "--notes", "Looks right.")
        w.claude.end_turn(w.session(sid)["short_id"])
        done.append(pr["number"])
    return done


@pytest.fixture
def w(conn, cli, fake_claude, fake_gh, tmp_path):
    return make(conn, cli, fake_claude, fake_gh, tmp_path)


def test_step15_an_order_end_to_end_through_the_real_hook_verb_and_push_paths(w):
    trunk0 = w.trunk()
    w.push()
    w.tick()
    assert w.order()["state"] == "running"
    lead = w.lead()["session_id"]
    a = verb(w, lead, "task", "new", "--title", "A", "--brief", "Write a.txt")["task_id"]
    b = verb(w, lead, "task", "new", "--title", "B", "--brief", "Write b.txt",
             "--depends-on", a)["task_id"]
    w.claude.end_turn(w.session(lead)["short_id"])
    w.tick()
    assert w.task(a)["state"] == "running" and w.task(b)["state"] == "pending"
    assert not w.sessions_of("worker", b)  # B waits for A

    pr_a = do_task(w, a, "a")
    w.until(lambda: review_all(w) != [] or w.task(a)["state"] == "integrated")
    w.until(lambda: w.task(a)["state"] == "integrated")
    w.until(lambda: w.task(b)["state"] == "running" and any(
        r["state"] in LIVE for r in w.sessions_of("worker", b)))
    pr_b = do_task(w, b, "b")
    w.until(lambda: review_all(w) != [] or w.task(b)["state"] == "integrated")
    w.until(lambda: w.task(b)["state"] == "integrated")

    verb(w, lead, "complete", "--summary", "A and B are in.")
    w.claude.end_turn(w.session(lead)["short_id"])
    w.until(lambda: w.order()["state"] == "ready_for_main", rounds=40)
    assert w.trunk() == trunk0  # nothing reached the default branch before the user
    main_pr = w.order()["main_pr"]

    # the user merges the final PR
    p = subprocess.run(["gh", "pr", "merge", str(main_pr), "--repo", REPO, "--merge"],
                       capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    w.client("feedback", ORDER, "--kind", "merged")
    w.until(lambda: w.order()["state"] == "merged")
    w.until(lambda: w.order()["cleaned_at"] is not None)

    # what landed, and how
    assert w.trunk() != trunk0
    tree = git("ls-tree", "--name-only", "-r", DEFAULT, cwd=w.bare).stdout
    assert {"a.txt", "b.txt"} <= set(tree.split())
    merges = w.gh.merge_calls()
    numbers = [next(int(x) for x in m if str(x).isdigit()) for m in merges]
    assert sorted(numbers) == sorted([pr_a, pr_b, main_pr])
    internal = [m for m, n in zip(merges, numbers, strict=True) if n != main_pr]
    assert all("--match-head-commit" in m for m in internal)
    # every verb a session ran went through a hook-recorded identity and was consumed
    calls = w.conn.execute("SELECT command, consumed_at FROM verb_calls").fetchall()
    assert calls and all(c["consumed_at"] is not None for c in calls), [dict(c) for c in calls]
    refused = [e for e in w.events("guard_refused") if e.get("session_id")]
    assert len(refused) >= 4  # the two pushes and the two PRs to the default branch
    assert not [r for r in w.conn.execute("SELECT * FROM sessions WHERE state IN"
                                          " ('spawning', 'working', 'idle', 'parked')")]
    assert not layout.cluster_dir(w.order()["cluster_id"]).exists()
