"""Regression tests for delivering answers to parked/idle lead sessions in `stage_answers`:
a lead that calls `cluster ask` and ends its turn without a fresh background `cluster wait`
heartbeat (including every `agy` lead) must be resumed with the full answer instead of
deadlocking."""

import json
import shlex
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from supfix import ORDER, SupWorld, cluster_bin_for_test, hermetic_path, make

from cluster import db, vendors, waitverb
from cluster import supervisor as sv
from cluster.adapter import Runtime
from cluster.vendors import agy


@dataclass
class _AgyWorld(SupWorld):
    fake: Any = None

    def conv(self, sid: str) -> str:
        return self.session(sid)["claude_session_id"]

    def dir(self, sid: str) -> Path:
        d = agy.find_by_short(self.session(sid)["short_id"])
        assert d is not None
        return d

    def as_(self, sid: str, *args: str) -> tuple[int, dict[str, Any]]:
        res = self.fake.tool(self.conv(sid), "run_command",
                             {"CommandLine": shlex.join(["cluster", *args, "--json"])})
        assert not res["blocked"] and res["asked"], res
        return self.cli(*args)

    def end_turn(self, sid: str) -> None:
        d = self.dir(sid)
        n = int(agy._read(d / "state.json").get("turns") or 0)
        hook_at = self.session(sid)["last_hook_at"]
        self.fake.end_turn(self.conv(sid))
        deadline = time.monotonic() + 20
        while not (int(agy._read(d / "state.json").get("turns") or 0) > n
                   and agy._read(d / "state.json").get("status") == "idle"
                   and self.session(sid)["last_hook_at"] != hook_at
                   and self.session(sid)["state"] in ("idle", "parked")):
            assert time.monotonic() < deadline
            time.sleep(0.05)


@pytest.fixture
def w(conn, cli, fake_claude, fake_gh, tmp_path):
    return make(conn, cli, fake_claude, fake_gh, tmp_path)


@pytest.fixture
def aw(conn, cli, fake_claude, fake_agy, fake_gh, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", hermetic_path())
    base = make(conn, cli, fake_claude, fake_gh, tmp_path,
                rt=Runtime(cluster_bin=cluster_bin_for_test(tmp_path)))
    world = _AgyWorld(**{k: getattr(base, k) for k in SupWorld.__dataclass_fields__})
    world.fake = fake_agy
    return world


def _running_lead(w: SupWorld) -> str:
    w.push(ORDER)
    w.tick()
    assert w.order()["state"] == "running"
    return w.lead()["session_id"]


def _question_row(w: SupWorld, qid: str) -> Any:
    return w.conn.execute("SELECT * FROM questions WHERE question_id = ?", (qid,)).fetchone()


def _seen_in_transcript(w: SupWorld, sid: str, needle: str) -> int:
    count = 0
    for entry in w.claude.transcript(w.session(sid)["short_id"]):
        content = (entry.get("message") or {}).get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
        else:
            text = json.dumps(entry)
        if needle in text:
            count += 1
    return count


def test_parked_lead_without_wait_receives_answer_by_resume_once(w):
    """A parked lead with `waiting_since is None` receives the full answer via `stage_answers`,
    unparks `parked -> working`, and subsequent ticks past `lead_unread_s` emit neither a
    duplicate answer nor a spurious `LEAD_ITEMS` wake."""
    lead = _running_lead(w)
    # Drain the initial startup `starting -> running` event so only answer records can wake
    waitverb.collect(w.conn, lead, w.now)
    code, asked = w.as_(lead, "ask", "Which database engine should we target?")
    assert code == 0, asked
    qid = asked["question_id"]
    w.end_turn(lead)
    assert w.session(lead)["state"] == "parked"
    assert w.session(lead)["waiting_since"] is None

    answer_text = "Use PostgreSQL 16.\n" + ("details " * 40).strip()
    w.client("answer", qid, answer_text)

    r = w.tick()
    assert r.stages["answers"] == {qid: lead}
    assert w.session(lead)["state"] == "working"
    q = _question_row(w, qid)
    assert q["answer_delivered_at"] is not None
    delivered = [e for e in w.events("answer_delivered") if e["question_id"] == qid]
    assert len(delivered) == 1
    assert (delivered[0]["session_id"], delivered[0]["answered_by"], delivered[0]["via"]) == (
        lead, "client", "resume")

    expected = f"Answer to your question {qid} from the client:\n{answer_text}"
    assert _seen_in_transcript(w, lead, expected) == 1

    # End the resumed turn and tick past `lead_unread_s`: no duplicate answer or LEAD_ITEMS wake
    w.end_turn(lead)
    assert w.session(lead)["state"] == "idle"
    for _ in range(3):
        tick = w.tick(advance=w.sup.config.lead_unread_s + 60)
        assert tick.stages["answers"] == {}
    assert _seen_in_transcript(w, lead, expected) == 1
    assert _seen_in_transcript(w, lead, sv.LEAD_ITEMS) == 0


def test_parked_agy_lead_receives_answer_by_resume_end_to_end(aw):
    """An `agy` lead (`background_wait=False`) calls `cluster ask`, ends its turn, and receives
    the client's full answer via `stage_answers` through `FakeAgy`."""
    aw.push(ORDER, "--vendor", "agy")
    aw.until(lambda: aw.order()["state"] == "running" and aw.sessions_of("lead") != [])
    lead = aw.lead()["session_id"]
    assert aw.lead()["vendor"] == "agy"
    assert vendors.of(aw.lead()).background_wait is False
    # Drain the initial startup `starting -> running` event so only answer records can wake
    waitverb.collect(aw.conn, lead, aw.now)

    code, asked = aw.as_(lead, "ask", "Squash or rebase the final PR?")
    assert code == 0, asked
    qid = asked["question_id"]
    aw.end_turn(lead)
    assert aw.session(lead)["state"] == "parked"
    assert aw.session(lead)["waiting_since"] is None

    aw.client("answer", qid, "Squash and merge.")
    r = aw.tick()
    assert r.stages["answers"] == {qid: lead}
    assert aw.session(lead)["state"] == "working"
    assert _question_row(aw, qid)["answer_delivered_at"] is not None
    delivered = [e for e in aw.events("answer_delivered") if e["question_id"] == qid]
    assert len(delivered) == 1 and delivered[0]["via"] == "resume"

    conv = aw.conv(lead)
    expected = f"Answer to your question {qid} from the client:\nSquash and merge."

    def prompts() -> list[str]:
        return [c["params"]["prompt"][0]["text"] for c in aw.fake.calls("session/prompt")
                if c["params"]["sessionId"] == conv]

    deadline = time.monotonic() + 20
    while not any(expected in p for p in prompts()):
        assert time.monotonic() < deadline, prompts()
        time.sleep(0.05)

    assert sum(expected in p for p in prompts()) == 1
    aw.end_turn(lead)
    for _ in range(2):
        aw.tick(advance=aw.sup.config.lead_unread_s + 60)
    assert sum(expected in p for p in prompts()) == 1
    assert sum(sv.LEAD_ITEMS in p for p in prompts()) == 0


def test_lead_with_fresh_waiting_since_is_not_resumed_by_stage_answers(w):
    """A lead with a fresh `cluster wait` heartbeat (`now - waiting_since < STALE_WAIT_S`) is
    left alone by `stage_answers` so `cluster wait` delivers the answer (`via='wait'`)."""
    lead = _running_lead(w)
    waitverb.collect(w.conn, lead, w.now)
    code, asked = w.as_(lead, "ask", "Use feature flag?")
    assert code == 0, asked
    qid = asked["question_id"]
    w.end_turn(lead)
    assert w.session(lead)["state"] == "parked"

    with db.write(w.conn):
        w.conn.execute("UPDATE sessions SET waiting_since = ? WHERE session_id = ?",
                       (w.now - 10.0, lead))
    w.client("answer", qid, "Yes, gate behind a flag.")

    r = w.tick(advance=1.0)
    assert r.stages["answers"] == {}
    assert w.session(lead)["state"] == "parked"
    assert _question_row(w, qid)["answer_delivered_at"] is None
    assert _seen_in_transcript(w, lead, "Yes, gate behind a flag.") == 0

    # `cluster wait` delivers it cleanly
    d = waitverb.collect(w.conn, lead, w.now)
    assert [i["kind"] for i in d.items] == ["answer"]
    assert f"answer to {qid} from the client: Yes, gate behind a flag." in d.lines[0]
    assert _question_row(w, qid)["answer_delivered_at"] is not None
    assert w.session(lead)["state"] == "working"
    delivered = [e for e in w.events("answer_delivered") if e["question_id"] == qid]
    assert len(delivered) == 1 and delivered[0]["via"] == "wait"


def test_lead_with_stale_waiting_since_is_resumed_by_stage_answers(w):
    """A lead whose `waiting_since` is stale (`now - waiting_since >= STALE_WAIT_S`, e.g. a
    dead wait) is resumed by `stage_answers` (`via='resume'`)."""
    lead = _running_lead(w)
    code, asked = w.as_(lead, "ask", "Keep legacy endpoint?")
    assert code == 0, asked
    qid = asked["question_id"]
    w.end_turn(lead)
    assert w.session(lead)["state"] == "parked"

    # Set heartbeat so that at the tick's `now`, `now - waiting_since >= STALE_WAIT_S`
    stale_at = w.now - waitverb.STALE_WAIT_S
    with db.write(w.conn):
        w.conn.execute("UPDATE sessions SET waiting_since = ? WHERE session_id = ?",
                       (stale_at, lead))
    w.client("answer", qid, "Yes, keep it for one release.")

    r = w.tick(advance=0.0)
    assert r.stages["answers"] == {qid: lead}
    assert w.session(lead)["state"] == "working"
    assert _question_row(w, qid)["answer_delivered_at"] is not None
    delivered = [e for e in w.events("answer_delivered") if e["question_id"] == qid]
    assert len(delivered) == 1 and delivered[0]["via"] == "resume"
    expected = f"Answer to your question {qid} from the client:\nYes, keep it for one release."
    assert _seen_in_transcript(w, lead, expected) == 1


def test_stopped_parked_lead_gets_answer_after_order_resume(w):
    """A parked lead stopped by `pause` and answered while paused receives its answer on the
    next tick after `resume`, clearing `stopped_at` with no duplicate `UNPAUSED` wake."""
    lead = _running_lead(w)
    code, asked = w.as_(lead, "ask", "Which region?")
    assert code == 0, asked
    qid = asked["question_id"]
    w.end_turn(lead)
    assert w.session(lead)["state"] == "parked"

    w.client("pause", ORDER)
    w.tick()
    assert w.order()["state"] == "paused"
    assert w.session(lead)["state"] == "parked"
    assert w.session(lead)["stopped_at"] is not None

    w.client("answer", qid, "us-central1")
    paused_tick = w.tick()
    assert paused_tick.stages["answers"] == {}
    assert _question_row(w, qid)["answer_delivered_at"] is None
    assert _seen_in_transcript(w, lead, "us-central1") == 0

    w.client("resume", ORDER)
    resumed_tick = w.tick()
    assert resumed_tick.stages["answers"] == {qid: lead}
    assert resumed_tick.stages["unpause"] == {}
    assert w.order()["state"] == "running"
    assert w.session(lead)["state"] == "working"
    assert w.session(lead)["stopped_at"] is None
    assert _question_row(w, qid)["answer_delivered_at"] is not None
    delivered = [e for e in w.events("answer_delivered") if e["question_id"] == qid]
    assert len(delivered) == 1 and delivered[0]["via"] == "resume"
    expected = f"Answer to your question {qid} from the client:\nus-central1"
    assert _seen_in_transcript(w, lead, expected) == 1
    assert _seen_in_transcript(w, lead, sv.UNPAUSED) == 0
