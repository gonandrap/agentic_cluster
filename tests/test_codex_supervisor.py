"""An order on `--vendor codex` driven by the supervisor on the fake `codex app-server` (real
git, the fake `gh`, the real holders and hooks): push to merged, the lead woken instead of
waiting in the background, and the cleanup removing every codex session directory it owns"""

import json
import os
import shlex
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from supfix import REPO, SupWorld, make

from cluster import commands_apply as capply
from cluster import layout, transcript
from cluster import queuestate as qs
from cluster.vendors import codex, codex_selftest, codex_vendor, holder


@dataclass
class CodexWorld(SupWorld):
    fake: Any = None

    def conv(self, sid: str) -> str:
        return self.session(sid)["claude_session_id"]

    def dir(self, sid: str) -> Path:
        d = codex_vendor.find_by_short(self.session(sid)["short_id"])
        assert d is not None
        return d

    def as_(self, sid: str, *args: str) -> tuple[int, dict[str, Any]]:
        """The session runs `cluster <args> --json` as a shell call (both gates), then the
        test runs the verb, as the real command would"""
        res = self.fake.exec(self.conv(sid), shlex.join(["cluster", *args, "--json"]))
        assert not res["blocked"] and res["asked"], res
        return self.cli(*args)

    def end_turn(self, sid: str) -> None:
        d = self.dir(sid)
        n = int(holder.read_json(d / "state.json").get("turns") or 0)
        self.fake.end_turn(self.conv(sid))
        deadline = time.monotonic() + 20
        while not (int(holder.read_json(d / "state.json").get("turns") or 0) > n
                   and holder.read_json(d / "state.json").get("status") == "idle"):
            assert time.monotonic() < deadline
            time.sleep(0.05)


@pytest.fixture
def w(conn, cli, fake_claude, fake_codex, fake_gh, tmp_path):
    base = make(conn, cli, fake_claude, fake_gh, tmp_path)
    world = CodexWorld(**{k: getattr(base, k) for k in SupWorld.__dataclass_fields__})
    world.fake = fake_codex
    return world


def _prompts(w: CodexWorld, conv: str) -> list[str]:
    return [x["text"] for c in w.fake.calls() if c.get("method") in ("turn/start", "turn/steer")
            and c["params"]["threadId"] == conv for x in c["params"]["input"]]


def test_a_codex_order_goes_from_push_to_merged_and_its_sessions_are_cleaned(w, cluster_home):
    w.push("o-1", "--vendor", "codex")
    w.until(lambda: w.order()["state"] == "running" and w.sessions_of("lead") != [])
    lead = w.lead()["session_id"]
    assert w.lead()["vendor"] == "codex"
    # `start_holder` posts the first prompt to the holder's inbox and returns before the holder
    # reads it: wait in real time for `turn/start` to reach Codex, as below for the wake prompt
    deadline = time.monotonic() + 20
    while not any("Build the thing in two steps." in p for p in _prompts(w, w.conv(lead))):
        assert time.monotonic() < deadline, _prompts(w, w.conv(lead))
        time.sleep(0.05)
    start = w.fake.calls("thread/start")[0]["params"]
    assert "Never run `cluster wait` in a loop" in start["developerInstructions"]
    assert "model" not in start  # the bundle names Claude models: Codex runs its own

    code, t1 = w.as_(lead, "task", "new", "--title", "First", "--brief", "Write a.txt")
    assert code == 0, t1
    t1 = t1["task_id"]
    w.end_turn(lead)
    w.until(lambda: w.sessions_of("worker", t1) != [])
    assert w.worker(t1)["vendor"] == "codex"

    w.work(t1, {"a.txt": "a\n"})
    w.until(lambda: w.review_pending() != [] or w.task(t1)["state"] == "integrated")
    w.until(lambda: w.task(t1)["state"] == "integrated")

    # the lead ends its turns, never waits in the background: items wake it at once
    w.until(lambda: w.session(lead)["state"] == "working")
    # the row turns `working` at the wake; the holder's turn/start (or steer) reaches Codex
    # only once it has read its inbox: wait for it in real time, as `end_turn` does
    deadline = time.monotonic() + 20
    while len(_prompts(w, w.conv(lead))) < 2:
        assert time.monotonic() < deadline, _prompts(w, w.conv(lead))
        time.sleep(0.05)

    code, out = w.as_(lead, "complete", "--summary", "Done.")
    assert code == 0, out
    w.end_turn(lead)
    w.until(lambda: w.order()["state"] == "ready_for_main")
    p = subprocess.run(["gh", "pr", "merge", str(w.order()["main_pr"]), "--repo", REPO,
                        "--merge"], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    w.until(lambda: w.order()["state"] == "merged", green=False)
    w.until(lambda: w.order()["cleaned_at"] is not None, green=False)

    cid = w.order()["cluster_id"]
    assert not layout.cluster_dir(cid).exists()
    root = codex.codex_root(cluster_home)
    assert list(root.glob(f"{cid}/s-*")) == []  # every session dir, its CODEX_HOME included
    assert w.fake.live() == []
    # the canonical transcripts stay, with the turns' usage and the model Codex reported
    kept = root / cid / "transcripts" / f"{lead}.jsonl"
    lines = [json.loads(x) for x in kept.read_text().splitlines()]
    assert any(x["type"] == "assistant" and x["message"]["model"] == "fake-default-model"
               for x in lines)
    assert transcript.usage(kept).calls


def test_an_unguarded_tool_call_pauses_the_order(w):
    w.push("o-1", "--vendor", "codex")
    w.until(lambda: w.sessions_of("lead") != [])
    lead = w.lead()["session_id"]
    w.fake.config(skip_approval=True)
    w.fake.exec(w.conv(lead), "true", wait=False)
    deadline = time.monotonic() + 20
    while w.order()["state"] != "paused":
        assert time.monotonic() < deadline, w.order()["state"]
        time.sleep(0.05)
    assert w.order()["reason"] == "codex_unguarded_tool_call"
    assert any(e.get("rule") == "codex_unguarded_tool_call" for e in w.events("guard_refused"))


@pytest.mark.parametrize("code", ["codex_unverified", "codex_catalog_missing"])
def test_a_starting_codex_order_pauses_without_burning_lead_starts(
        conn, cli, fake_claude, fake_codex, fake_gh, tmp_path, cluster_home, code):
    """A pausing failure in Holder.setup pauses the starting order in place without burning
    lead_start attempts or failing the order as lead_lost (even when lead_replacements=0)"""
    base = make(conn, cli, fake_claude, fake_gh, tmp_path, lead_replacements=0)
    w = CodexWorld(**{k: getattr(base, k) for k in SupWorld.__dataclass_fields__})
    w.fake = fake_codex
    if code == "codex_unverified":
        f = codex_selftest.cache_file(cluster_home, codex_vendor.VERIFIED_VERSION)
        holder.write_json(f, {"version": codex_vendor.VERIFIED_VERSION, "passed": False,
                              "detail": "no hook", "at": time.time()})
    else:
        (Path(os.environ["HOME"]) / ".codex" / codex.MODELS_CACHE).unlink()
    w.push("o-1", "--vendor", "codex")
    w.tick()
    o = w.order()
    assert o["state"] == "starting"
    assert capply.is_paused(conn, o) and capply.pause_reason(conn, o) == code
    assert qs.get(conn, "order/o-1/lead_start") is None
    assert any(e.get("rule") == code for e in w.events("guard_refused"))


def test_uncached_missing_catalog_pauses_as_catalog_missing_and_resumes_immediately(
        conn, cli, fake_claude, fake_codex, fake_gh, tmp_path, cluster_home):
    """When no selftest verdict is cached yet and models_cache.json is missing, starting pauses
    as `codex_catalog_missing` (not `codex_unverified`), leaves no failed verdict cached, and
    `cluster resume` succeeds immediately once models_cache.json exists (no RETRY_S lockout)"""
    base = make(conn, cli, fake_claude, fake_gh, tmp_path, lead_replacements=0)
    w = CodexWorld(**{k: getattr(base, k) for k in SupWorld.__dataclass_fields__})
    w.fake = fake_codex
    verdict = codex_selftest.cache_file(cluster_home, codex_vendor.VERIFIED_VERSION)
    verdict.unlink()
    cache = Path(os.environ["HOME"]) / ".codex" / codex.MODELS_CACHE
    cache.unlink()

    w.push("o-1", "--vendor", "codex")
    w.tick()
    o = w.order()
    assert o["state"] == "starting"
    assert capply.is_paused(conn, o) and capply.pause_reason(conn, o) == "codex_catalog_missing"
    assert qs.get(conn, "order/o-1/lead_start") is None
    assert not verdict.exists()
    assert codex_vendor.VENDOR.doctor(os.environ)["selftest"] == "not run"

    # Restore models_cache.json and script the selftest turns; resume must work immediately
    cache.write_text(json.dumps({"models": [{"slug": "gpt-test", "tool_mode": "code"}]}))
    fake_codex.script(
        [{"exec": {"cmd": "echo ok > allowed.txt"}, "run": True},
         {"exec": {"cmd": "echo SELFTEST-DENY > denied.txt"}, "run": True}],
        [{"exec": {"cmd": "echo x > gate2.txt"}, "run": True},
         {"patch": [{"path": "gate2-patch.txt"}], "run": True, "content": "x"},
         {"exec": {"cmd": "echo x > gate2-tty.txt", "tty": True}, "run": True}])
    w.client("resume", "o-1")
    w.tick()
    assert w.order()["state"] == "running" and not capply.is_paused(conn, w.order())
    assert verdict.exists() and codex_vendor.VENDOR.doctor(os.environ)["selftest"] == "passed"


@pytest.mark.parametrize("code", ["codex_unverified", "codex_catalog_missing"])
def test_codex_pre_session_pause_does_not_burn_worker_respawns(
        conn, cli, fake_claude, fake_codex, fake_gh, tmp_path, cluster_home, code):
    """On a running Codex order with worker_respawns=0, a pre-session Holder.setup pause during
    a worker spawn must not count against worker_respawns or fail the task as worker_lost"""
    from cluster import adapter

    assert code in adapter.UNCOUNTED_LOSSES
    base = make(conn, cli, fake_claude, fake_gh, tmp_path, worker_respawns=0)
    w = CodexWorld(**{k: getattr(base, k) for k in SupWorld.__dataclass_fields__})
    w.fake = fake_codex
    w.push("o-1", "--vendor", "codex")
    w.tick()
    assert w.order()["state"] == "running"
    lead = w.lead()["session_id"]

    # Create a task, then trigger the pre-session gate pause before the worker spawns
    code_rc, out = w.as_(lead, "task", "new", "--title", "t1", "--brief", "do it")
    assert code_rc == 0, out
    t1 = out["task_id"]
    w.end_turn(lead)

    verdict = codex_selftest.cache_file(cluster_home, codex_vendor.VERIFIED_VERSION)
    saved_verdict = verdict.read_text()
    cache = Path(os.environ["HOME"]) / ".codex" / codex.MODELS_CACHE
    saved_cache = cache.read_text()
    if code == "codex_unverified":
        holder.write_json(verdict, {"version": codex_vendor.VERIFIED_VERSION, "passed": False,
                                    "detail": "no hook", "at": time.time()})
    else:
        cache.unlink()

    w.tick()
    o = w.order()
    assert capply.is_paused(conn, o) and capply.pause_reason(conn, o) == code

    # Restore gate and resume: worker spawns cleanly without burning worker_respawns (budget=0)
    verdict.write_text(saved_verdict)
    cache.write_text(saved_cache)
    w.client("resume", "o-1")
    w.until(lambda: any(s["state"] in ("spawning", "working", "idle")
                        for s in w.sessions_of("worker", t1)))
    assert not capply.is_paused(conn, w.order())
    task = conn.execute("SELECT state FROM tasks WHERE task_id = ?", (t1,)).fetchone()
    assert task["state"] == "running"
    assert w.worker(t1)["claude_session_id"] is not None
    rec = qs.get(conn, f"supervisor/{t1}/respawns") or {"count": 0}
    assert rec["count"] == 0


@pytest.mark.parametrize("code", ["codex_unverified", "codex_catalog_missing",
                                  "codex_still_running", "codex_tree_tampered"])
def test_codex_pre_session_pause_in_reopen_deliver_reraises_without_counting(
        conn, cluster_home, monkeypatch, code):
    """reopen.deliver re-raises Codex pre-session pausing setup codes (matching agy_unverified)
    instead of counting a failed reopen attempt"""
    import rows

    from cluster import db, layout, reopen, sessions

    tid = "t-00000001"
    branch = f"work/k-00000001/{tid}-r1"
    rows.order(conn, "o-1", "running", cluster_id="k-00000001")
    rows.task(conn, tid, "running", order_id="o-1", branch=branch)
    rows.session(conn, "s-w1", "idle", role="worker", task_id=tid, order_id="o-1",
                 cwd=str(layout.task_worktree("k-00000001", tid, cluster_home)))
    with db.write(conn):
        conn.execute("UPDATE sessions SET claude_session_id = 'thr-1' WHERE session_id = 's-w1'")
        qs.put(conn, reopen.key(tid), {
            "state": "mailed", "session_id": "s-w1", "n": 1, "attempts": 0,
            "from_pr": 1, "branch": branch, "head": "abc123",
            "files_changed": 1, "reason": "fix review",
        })

    monkeypatch.setattr(sessions, "recompose", lambda *a, **kw: None)

    def boom(*_a, **_kw):
        raise codex_vendor.VENDOR._failed(code, "gate held")

    monkeypatch.setattr(sessions, "send", boom)
    with pytest.raises(sessions.StartFailed) as exc_info:
        reopen.deliver(conn, tid, now=time.time(), cluster_bin="cluster",
                       env={}, config=None, home=cluster_home)
    assert exc_info.value.code == code and exc_info.value.error == code
    rec = qs.get(conn, reopen.key(tid))
    assert rec is not None and rec["attempts"] == 0 and rec["state"] == "mailed"
