"""The thin client's loop (design 4): events in, notices out, releases under the cap

Each tick, in order:
1. Drain `events --after <cursor>`; each event's reactions (questions recorded, notices and
   learnings queued, order states noted) and the new cursor are written in one atomic state
   write, so an event is handled again only if that write never happened (at-least-once), and
   every reaction is keyed so handling it twice changes nothing.
2. Put new client-owned questions to the `Judge` (v0: always the user).
3. Deliver recorded answers with `cluster answer` (command id derived from the answer).
4. Send queued notices, each channel once; a failing channel is retried next tick.
5. File queued learnings through `learn_cmd` (default: append to `client/learnings.md`).
6. Poll each ready PR to the default branch through `gh pr view`; relay merged, closed and
   review feedback with `cluster feedback`. The client never merges.
7. Remind about questions still unanswered after `remind_minutes`.
8. Per project, while `live_count < cap`, release the oldest `held` order (FIFO).
"""

import hashlib
import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import urlparse

from . import config as config_mod
from . import notify
from .judge import Judge, Question
from .state import StateFile, enqueue_learning, enqueue_notice
from .transport import Gh, Transport

EVENTS_PAGE = 500
REVIEW_STATES = ("CHANGES_REQUESTED", "COMMENTED")
#: The client's own order states after it relayed the user's action on the PR
REPORTED = {"merged": "merge_reported", "closed": "close_reported"}


def short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def answer_command_id(question_id: str, text: str) -> str:
    return f"client-answer-{question_id}-{short_hash(text)}"


def repo_from_url(url: str | None) -> str | None:
    if not url:
        return None
    parts = [p for p in urlparse(url).path.split("/") if p]
    return f"{parts[0]}/{parts[1]}" if len(parts) >= 4 and parts[2] == "pull" else None


class Client:
    def __init__(self, cfg: config_mod.Config, transport: Transport, gh: Gh,
                 notifier: notify.Notifier, judge: Judge, state: StateFile,
                 clock: Callable[[], float] = time.time, log: TextIO | None = None,
                 learn_runner: notify.CmdRunner = notify.run_cmd):
        self.cfg, self.transport, self.gh = cfg, transport, gh
        self.notifier, self.judge, self.state = notifier, judge, state
        self.clock, self._log = clock, log
        self.learn_runner = learn_runner

    def log(self, message: str) -> None:
        print(f"cluster client: {message}", file=self._log or sys.stderr, flush=True)

    # -- one tick

    def tick(self) -> None:
        self.drain_events()
        self.judge_questions()
        self.deliver_answers()
        self.flush_outbox()
        self.file_learnings()
        self.poll_prs()
        self.remind()
        self.release()

    # -- 1. events

    def drain_events(self) -> None:
        while True:
            with self.state.transaction() as data:
                code, out = self.transport.call("events", "--after", str(data["cursor"]),
                                                "--limit", str(EVENTS_PAGE))
                if not out.get("ok"):
                    self.log(f"events failed ({code}): {out.get('error')}")
                    return
                for event in out["events"]:
                    self.handle(data, event)
                data["cursor"] = max(data["cursor"], int(out["next_after"]))
                if len(out["events"]) < EVENTS_PAGE:
                    return

    def _order(self, data: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
        oid = event["order_id"]
        order = data["orders"].setdefault(oid, {
            "project": event.get("project"), "title": None, "seq": event["id"],
            "state": None, "repo": None, "pr": None, "url": None, "head_sha": None,
            "last_poll": 0.0, "reviews_relayed": [], "feedback": {}, "reason": None,
            "stalled": None})
        if order.get("project") is None:
            order["project"] = event.get("project")
        return order

    def _label(self, data: dict[str, Any], order_id: str | None) -> str:
        order = data["orders"].get(order_id or "", {})
        title = order.get("title")
        return f"{order_id} ({title})" if title else str(order_id)

    def _question_text(self, order_id: str | None, question_id: str) -> str:
        if not order_id:
            return ""
        code, out = self.transport.call("status", "--order", order_id)
        if not out.get("ok"):
            return ""
        for project in out["projects"].values():
            for cluster in project["clusters"]:
                for q in cluster["questions"]:
                    if q["question_id"] == question_id:
                        return str(q["text"])
        return ""

    def _intake(self, data: dict[str, Any], event: dict[str, Any], text: str) -> None:
        qid = event["question_id"]
        if qid in data["questions"]:
            return
        now = self.clock()
        data["questions"][qid] = {
            "order_id": event.get("order_id"), "project": event.get("project"), "text": text,
            "state": "awaiting", "asked_at": now, "notified_at": now, "reminders": 0,
            "judged": False, "answer": None, "by": None, "answered_at": None,
            "delivered_at": None, "error": None}
        enqueue_notice(data, f"question:{qid}", "question",
                       f"[question {qid}] {self._label(data, event.get('order_id'))}: {text}"
                       f" -- answer: cluster client answer {qid} \"<text>\"",
                       event.get("order_id"), event.get("project"))

    def handle(self, data: dict[str, Any], e: dict[str, Any]) -> None:
        """React to one event; keyed so a replay changes nothing"""
        t, oid, project = e["type"], e.get("order_id"), e.get("project")
        if t == "accepted" and oid:
            self._order(data, e)["state"] = "held"
        elif t == "question" and e.get("owner") == "client":
            self._intake(data, e, str(e.get("text", "")))
        elif t == "escalated" and e.get("to_owner") == "client":
            self._intake(data, e, self._question_text(oid, e["question_id"]))
        elif t in ("answered", "question_withdrawn"):
            q = data["questions"].get(e["question_id"])
            if q is not None and q["state"] in ("awaiting", "answered"):
                mine = t == "answered" and e.get("by") == "client" and q["state"] == "answered"
                q["state"] = "delivered" if mine else "closed"
                if mine:
                    q["delivered_at"] = self.clock()
        elif t == "ready_for_main" and oid:
            order = self._order(data, e)
            order.update(state="ready", pr=e.get("pr"), url=e.get("url"),
                         head_sha=e.get("head_sha"), last_poll=0.0)
            order["repo"] = order.get("repo") or repo_from_url(e.get("url"))
            enqueue_notice(data, f"ready:{oid}:{e.get('head_sha')}", "ready",
                           f"[ready {oid}] {self._label(data, oid)}: PR #{e.get('pr')} to the"
                           f" default branch is green and ready for your merge: {e.get('url')}",
                           oid, project)
        elif t == "cluster_state" and oid:
            order = self._order(data, e)
            to = e.get("to")
            if not (order["state"] in ("merge_reported", "close_reported")
                    and to not in ("merged", "cancelled")):
                order["state"] = to
            order["reason"] = e.get("reason")
            if to in ("failed", "merged", "cancelled"):
                enqueue_notice(data, f"{to}:{oid}", to,
                               f"[{to} {oid}] {self._label(data, oid)}"
                               + (f": {e.get('reason')}" if e.get("reason") else ""),
                               oid, project)
        elif t == "stalled" and oid:
            self._order(data, e)["stalled"] = {"session_id": e.get("session_id"),
                                               "minutes": e.get("minutes")}
            enqueue_notice(data, f"event:{e['id']}", "stalled",
                           f"[stalled {oid}] {self._label(data, oid)}: session"
                           f" {e.get('session_id')} silent {e.get('minutes')} min", oid, project)
        elif t == "command_failed":
            enqueue_notice(data, f"event:{e['id']}", "command_failed",
                           f"[command_failed {oid}] {e.get('verb')} {e.get('command_id')}:"
                           f" {e.get('error')}", oid, project)
        elif t == "rejected":
            enqueue_notice(data, f"event:{e['id']}", "rejected",
                           f"[rejected {oid}] push refused: {e.get('reason')}", oid, project)
        elif t == "learning" and self.cfg.files_learnings:
            enqueue_learning(data, f"learning:{e['id']}", project, oid, str(e.get("text", "")))

    # -- 2, 3. questions and answers

    def judge_questions(self) -> None:
        with self.state.transaction() as data:
            for qid, q in data["questions"].items():
                if q["state"] != "awaiting" or q["judged"]:
                    continue
                q["judged"] = True
                verdict = self.judge.decide(Question(qid, q["order_id"], q["project"],
                                                     q["text"]))
                if verdict is not None:
                    record_answer(q, verdict.text, verdict.by, self.clock())

    def deliver_answers(self) -> None:
        pending = [qid for qid, q in self.state.read()["questions"].items()
                   if q["state"] == "answered"]
        for qid in pending:
            deliver(self.state, self.transport, qid, self.clock, self.log)

    # -- 4, 5. notices and learnings

    def flush_outbox(self) -> None:
        for notice in list(self.state.read()["outbox"]):
            for channel in self.notifier.channels():
                if channel in notice["done"]:
                    continue
                try:
                    sent = self.notifier.send(channel, notice)
                except Exception as exc:  # noqa: BLE001 - a notifier crash is retried
                    self.log(f"notifier {channel} crashed: {exc!r}")
                    sent = False
                if not sent:
                    self.log(f"notice {notice['key']} not delivered on {channel}; will retry")
                    break
                with self.state.transaction() as data:
                    for n in data["outbox"]:
                        if n["key"] == notice["key"] and channel not in n["done"]:
                            n["done"].append(channel)
                    data["outbox"] = [n for n in data["outbox"]
                                      if set(self.notifier.channels()) - set(n["done"])]

    def _file_one(self, item: dict[str, Any]) -> bool:
        if self.cfg.learn_cmd is None:
            path = self.state.dir / "learnings.md"
            line = (f"- [{item.get('project')}] ({item.get('order_id')})"
                    f" {' '.join(str(item['text']).split())}\n")
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
            return True
        argv = config_mod.render(self.cfg.learn_cmd, {
            "text": item["text"], "project": item.get("project") or "",
            "order_id": item.get("order_id") or ""})
        return self.learn_runner(argv, str(item["text"]) + "\n") == 0

    def file_learnings(self) -> None:
        for item in list(self.state.read()["learnings"]):
            try:
                ok = self._file_one(item)
            except Exception as exc:  # noqa: BLE001 - retried next tick
                self.log(f"learn_cmd crashed: {exc!r}")
                ok = False
            if not ok:
                self.log(f"learning {item['key']} not filed; will retry")
                return
            with self.state.transaction() as data:
                data["learnings"] = [x for x in data["learnings"] if x["key"] != item["key"]]

    # -- 6. the PR to the default branch

    def _feedback(self, oid: str, kind: str, text: str | None, tag: str) -> str:
        """`cluster feedback`; returns 'sent', 'moot' (order already left) or 'retry'"""
        with self.state.transaction() as data:
            attempts = data["orders"][oid]["feedback"].setdefault(tag, 0)
        command_id = f"client-feedback-{oid}-{tag}-{attempts}"
        argv = ["feedback", oid, "--kind", kind, "--command-id", command_id]
        if text is not None:
            argv += ["--text", text]
        code, out = self.transport.call(*argv)
        if out.get("ok"):
            return "sent"
        if code == 1:
            with self.state.transaction() as data:  # a refusal replays under its id: next id
                data["orders"][oid]["feedback"][tag] = attempts + 1
            if out.get("error") == "invalid_state" and out.get("state") in (
                    "merged", "cancelled", "failed", "running", "finishing"):
                return "moot"
        self.log(f"feedback {kind} on {oid} not accepted: {out.get('error')}")
        return "retry"

    def poll_prs(self) -> None:
        now = self.clock()
        snapshot = self.state.read()["orders"]
        for oid, order in snapshot.items():
            if order["state"] != "ready" or order.get("pr") is None:
                continue
            if now - order.get("last_poll", 0.0) < self.cfg.poll_seconds:
                continue
            with self.state.transaction() as data:
                data["orders"][oid]["last_poll"] = now
            repo = order.get("repo") or repo_from_url(order.get("url"))
            argv = ["pr", "view", str(order["pr"]), "--json", "state,url,reviews"]
            if repo:
                argv += ["--repo", repo]
            code, out, err = self.gh.run(*argv)
            if code != 0:
                self.log(f"gh pr view {order['pr']} for {oid} failed: {err.strip()[:200]}")
                continue
            try:
                pr = json.loads(out)
            except ValueError:
                self.log(f"gh pr view {order['pr']}: not JSON")
                continue
            self._react_to_pr(oid, order, pr)

    def _react_to_pr(self, oid: str, order: dict[str, Any], pr: dict[str, Any]) -> None:
        state = pr.get("state")
        if state in ("MERGED", "CLOSED"):
            kind = "merged" if state == "MERGED" else "closed"
            outcome = self._feedback(oid, kind, None, kind)
            if outcome in ("sent", "moot"):
                with self.state.transaction() as data:
                    data["orders"][oid]["state"] = REPORTED[kind]
            return
        fresh = [r for r in pr.get("reviews") or []
                 if r.get("state") in REVIEW_STATES and str(r.get("body") or "").strip()
                 and _review_key(r) not in order["reviews_relayed"]]
        if not fresh:
            return
        text = "\n\n".join(f"{(r.get('author') or {}).get('login', 'reviewer')}"
                           f" ({r.get('state')}): {str(r.get('body')).strip()}" for r in fresh)
        keys = sorted(_review_key(r) for r in fresh)
        outcome = self._feedback(oid, "review", text, f"review-{short_hash(','.join(keys))}")
        if outcome in ("sent", "moot"):
            with self.state.transaction() as data:
                o = data["orders"][oid]
                o["reviews_relayed"] = sorted(set(o["reviews_relayed"]) | set(keys))
                if outcome == "sent":
                    o["state"] = "review_reported"
                enqueue_notice(data, f"review:{oid}:{','.join(keys)}", "review",
                               f"[review {oid}] {self._label(data, oid)}: review feedback sent"
                               " to the lead", oid, o.get("project"))

    # -- 7. reminders

    def remind(self) -> None:
        now = self.clock()
        every = self.cfg.remind_minutes * 60
        with self.state.transaction() as data:
            for qid, q in data["questions"].items():
                if q["state"] != "awaiting" or now - q["notified_at"] < every:
                    continue
                q["reminders"] += 1
                q["notified_at"] = now
                enqueue_notice(data, f"remind:{qid}:{q['reminders']}", "reminder",
                               f"[reminder {qid}] still waiting for your answer:"
                               f" {q['text']} -- cluster client answer {qid} \"<text>\"",
                               q["order_id"], q["project"])

    # -- 8. releases

    def release(self) -> None:
        code, out = self.transport.call("status")
        if not out.get("ok"):
            self.log(f"status failed ({code}): {out.get('error')}")
            return
        for project, p in out["projects"].items():
            live = int(p["live_count"])
            for oid in p["held"]:
                if live >= self.cfg.cap:
                    break
                code, res = self.transport.call("release", oid, "--command-id",
                                                f"client-release-{oid}")
                if res.get("ok"):
                    live += 1
                elif res.get("error") == "state_changed":
                    continue
                else:
                    self.log(f"release {oid} in {project} failed: {res.get('error')}")
                    break

    # -- the loop

    def run(self, should_stop: Callable[[], bool],
            sleep: Callable[[float], None] = time.sleep) -> None:
        while not should_stop():
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - one bad tick never ends the loop
                self.log(f"tick failed: {exc!r}")
            waited = 0.0
            while waited < self.cfg.tick_seconds and not should_stop():
                step = min(0.2, self.cfg.tick_seconds - waited)
                sleep(step)
                waited += step


def _review_key(review: dict[str, Any]) -> str:
    rid = review.get("id")
    if rid:
        return str(rid)
    return short_hash(json.dumps([review.get("submittedAt"), review.get("body")]))


def record_answer(q: dict[str, Any], text: str, by: str, now: float) -> None:
    q.update(state="answered", answer=text, by=by, answered_at=now, error=None)


def deliver(state: StateFile, transport: Transport, qid: str, clock: Callable[[], float],
            log: Callable[[str], None]) -> dict[str, Any]:
    """Send a recorded answer with `cluster answer`; the outcome is written back"""
    q = state.read()["questions"][qid]
    code, out = transport.call("answer", qid, q["answer"], "--command-id",
                               answer_command_id(qid, q["answer"]))
    with state.transaction() as data:
        rec = data["questions"][qid]
        if rec["state"] != "answered" or rec["answer"] != q["answer"]:
            return out
        if out.get("ok"):
            rec.update(state="delivered", delivered_at=clock(), error=None)
        elif code == 1:
            rec.update(state="refused", error=out.get("error"))
            enqueue_notice(data, f"refused:{qid}:{short_hash(q['answer'])}", "refused",
                           f"[answer refused {qid}] {out.get('error')}"
                           + (f" (now owned by {out['current_owner']})"
                              if out.get("current_owner") else ""),
                           rec.get("order_id"), rec.get("project"))
        else:
            rec["error"] = out.get("error")
            log(f"answer {qid} not delivered yet: {out.get('error')}")
    return out


def state_dir(base: Path) -> Path:
    return base / "client"
