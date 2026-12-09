"""An order on `--vendor agy` driven by the supervisor on the fake ACP `agy` (real git, the fake
`gh`, the real holders and hooks): push to merged, the lead woken instead of waiting in the
background, and the cleanup removing every agy session directory it owns"""

import json
import shlex
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from supfix import REPO, SupWorld, make

from cluster import layout, transcript
from cluster.vendors import agy


@dataclass
class AgyWorld(SupWorld):
    fake: Any = None

    def conv(self, sid: str) -> str:
        return self.session(sid)["claude_session_id"]

    def dir(self, sid: str) -> Path:
        d = agy.find_by_short(self.session(sid)["short_id"])
        assert d is not None
        return d

    def as_(self, sid: str, *args: str) -> tuple[int, dict[str, Any]]:
        """The session runs `cluster <args> --json` as a shell tool call (both gates), then
        the test runs the verb, as the real command would"""
        res = self.fake.tool(self.conv(sid), "run_command",
                             {"CommandLine": shlex.join(["cluster", *args, "--json"])})
        assert not res["blocked"] and res["asked"], res
        return self.cli(*args)

    def end_turn(self, sid: str) -> None:
        d = self.dir(sid)
        n = int(agy._read(d / "state.json").get("turns") or 0)
        self.fake.end_turn(self.conv(sid))
        deadline = time.monotonic() + 20
        while not (int(agy._read(d / "state.json").get("turns") or 0) > n
                   and agy._read(d / "state.json").get("status") == "idle"):
            assert time.monotonic() < deadline
            time.sleep(0.05)


@pytest.fixture
def w(conn, cli, fake_claude, fake_agy, fake_gh, tmp_path):
    base = make(conn, cli, fake_claude, fake_gh, tmp_path)
    world = AgyWorld(**{k: getattr(base, k) for k in SupWorld.__dataclass_fields__})
    world.fake = fake_agy
    return world


def test_an_agy_order_goes_from_push_to_merged_and_its_sessions_are_cleaned(w, cluster_home):
    w.push("o-1", "--vendor", "agy")
    w.until(lambda: w.order()["state"] == "running" and w.sessions_of("lead") != [])
    lead = w.lead()["session_id"]
    assert w.lead()["vendor"] == "agy"
    first = w.fake.calls("session/prompt")[0]["params"]["prompt"][0]["text"]
    assert "Build the thing in two steps." in first
    meta = w.fake.calls("session/new")[0]["params"]["_meta"]["antigravity"]
    assert "Never run `cluster wait` in a loop" in meta["systemPrompt"]["append"]

    code, t1 = w.as_(lead, "task", "new", "--title", "First", "--brief", "Write a.txt")
    assert code == 0, t1
    t1 = t1["task_id"]
    w.end_turn(lead)
    w.until(lambda: w.sessions_of("worker", t1) != [])
    worker = w.worker(t1)
    assert worker["vendor"] == "agy" and worker["model"] == agy.DEFAULT_MODEL

    w.work(t1, {"a.txt": "a\n"})
    w.until(lambda: w.review_pending() != [] or w.task(t1)["state"] == "integrated")
    w.until(lambda: w.task(t1)["state"] == "integrated")

    # the lead ends its turns, never waits in the background: items wake it at once
    w.until(lambda: w.session(lead)["state"] == "working")
    prompts = [c["params"]["prompt"][0]["text"] for c in w.fake.calls("session/prompt")
               if c["params"]["sessionId"] == w.conv(lead)]
    assert len(prompts) >= 2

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
    root = agy.agy_root(cluster_home)
    assert list(root.glob(f"{cid}/s-*")) == []  # every session dir, gemini dir included
    assert w.fake.live() == []
    # the canonical transcripts stay, and count the turns' usage
    kept = list((root / cid / "transcripts").glob("*.jsonl"))
    assert len(kept) >= 3
    lines = [json.loads(x) for x in (root / cid / "transcripts" / f"{lead}.jsonl")
             .read_text().splitlines()]
    assert any(x["type"] == "assistant" for x in lines)
    assert transcript.usage(root / cid / "transcripts" / f"{lead}.jsonl").calls


def test_an_unguarded_tool_call_pauses_the_order(w):
    w.push("o-1", "--vendor", "agy")
    w.until(lambda: w.sessions_of("lead") != [])
    lead = w.lead()["session_id"]
    w.fake.config(skip_permission=True)
    w.fake.tool(w.conv(lead), "run_command", {"CommandLine": "true"})
    w.fake.end_turn(w.conv(lead))
    deadline = time.monotonic() + 20
    while w.order()["state"] != "paused":
        assert time.monotonic() < deadline, w.order()["state"]
        time.sleep(0.05)
    assert w.order()["reason"] == "agy_unguarded_tool_call"
    assert any(e.get("rule") == "agy_unguarded_tool_call" for e in w.events("guard_refused"))
