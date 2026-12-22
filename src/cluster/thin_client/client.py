# cluster hook protocol 1
"""The thin client's loop (design 4): events in, notices out, releases under the cap

Each tick, in order:
1. Drain `events --after <cursor>`; each event's reactions (questions recorded, notices and
   learnings queued, order states noted) and the new cursor are written in one atomic state
   write, so an event is handled again only if that write never happened (at-least-once), and
   every reaction is keyed so handling it twice changes nothing. A reaction that cannot be
   completed now (a question's text unreadable) aborts the write: the event replays next tick.
2. Put new client-owned questions to the `Judge` (v0: always the user).
3. Deliver recorded answers with `cluster answer` (command id derived from the answer).
4. Send queued notices, each channel once; a failing channel is retried with backoff.
5. File queued learnings through `learn_cmd` (default: append to `client/learnings.md`); a
   failing one is retried with backoff and never blocks the others.
6. Poll each ready PR to the default branch through `gh pr view`; relay merged, closed and
   review feedback with `cluster feedback`. While a round that PR's feedback started is in
   progress (`running`, `paused`, `finishing`), keep polling it and relay new review feedback
   only: the cluster mails it to the lead as additional guidance. The client never merges.
7. Remind about questions still unanswered after `remind_minutes`.
8. Per project, while `live_count < cap` and fewer than `max_ready` PRs to the default branch
   await the user's merge, release the oldest `held` order (FIFO). From the same `status`:
   orders held at `finishing` by another order for `wait_minutes` or longer are kept for
   `client inbox` (`waiting`) and noticed once per wait (`[waiting ...]`).
9. At most every `poll_seconds`, read the client-side project lead's transcripts into usage
   per order (`leadcost`; off with `lead_cost = false`).

Every reply and event must carry this client's contract; a mismatch (or `schema_too_new`)
raises `ContractMismatch`, which stops the loop with a notice and a mark in the inbox.
"""

import hashlib
import json
import random
import re
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TextIO, TypeGuard
from urllib.parse import urlparse

from .. import CONTRACT
from . import config as config_mod
from . import leadcost, notify
from .judge import Judge, Question
from .state import MOVED_TO_TICK, StateFile, TickFile, enqueue_learning, enqueue_notice
from .transport import ContractMismatch, Gh, Options, Transport, check_contract

EVENTS_PAGE = 500
BACKOFF_BASE = 5.0
#: The client's own order states after it relayed the user's action on the PR
REPORTED = {"merged": "merge_reported", "closed": "close_reported"}
LIVE = ("starting", "running", "paused", "finishing")
#: Client order states whose PR to the default branch is polled: `ready`, and a round under
#: way once that PR exists (review feedback only; merged and closed wait for `ready`)
POLLED = ("ready", "review_reported", "running", "paused", "finishing")

Call = Callable[..., tuple[int, dict[str, Any]]]


class Retry(Exception):
    """A reaction that cannot complete now; its event is handled again next tick"""


class Backoff:
    """Bounded, jittered exponential backoff: base * 2^(n-1), capped, times 0.5..1"""

    def __init__(self, cap: float, rng: Callable[[], float] = random.random,
                 base: float = BACKOFF_BASE):
        self.cap, self.rng, self.base = cap, rng, base

    def delay(self, attempts: int) -> float:
        d = min(self.cap, self.base * 2 ** max(0, attempts - 1))
        return d * (0.5 + 0.5 * self.rng())


def short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def answer_command_id(question_id: str, text: str) -> str:
    return f"client-answer-{question_id}-{short_hash(text)}"


def repo_from_url(url: str | None) -> str | None:
    if not url:
        return None
    parts = [p for p in urlparse(url).path.split("/") if p]
    return f"{parts[0]}/{parts[1]}" if len(parts) >= 4 and parts[2] == "pull" else None


def checked(transport: Transport) -> Call:
    """`transport.call` that raises `ContractMismatch` on a reply of another contract"""

    def call(verb: str, positionals: Sequence[str] = (),
             options: Options = ()) -> tuple[int, dict[str, Any]]:
        code, out = transport.call(verb, positionals, options)
        check_contract(out)
        return code, out

    return call


#: One tick's steps, in order (`Client.tick`)
TICK_STEPS = ("drain_events", "judge_questions", "deliver_answers", "flush_outbox",
              "file_learnings", "poll_prs", "remind", "release", "read_lead_usage")


class Client:
    def __init__(self, cfg: config_mod.Config, transport: Transport, gh: Gh,
                 notifier: notify.Notifier, judge: Judge, state: StateFile,
                 clock: Callable[[], float] = time.time, log: TextIO | None = None,
                 learn_runner: notify.CmdRunner = notify.run_cmd,
                 rng: Callable[[], float] = random.random):
        self.cfg, self.transport, self.gh = cfg, transport, gh
        self.call = checked(transport)
        self.notifier, self.judge, self.state = notifier, judge, state
        self.clock, self._log = clock, log
        self.learn_runner = learn_runner
        self.backoff = Backoff(cfg.backoff_max_seconds, rng)
        #: When this client took `cfg` (it is loaded once, as the loop starts)
        self.started_at = clock()
        #: When `read_lead_usage` may read the lead's transcripts again
        self.next_lead_read = 0.0
        self.lead_seen = leadcost.Seen(state.dir / leadcost.SEEN_FILE)
        #: What changes every tick (`last_tick`, `status`'s snapshot, the PR poll schedule):
        #: kept out of `state.json`, so an idle tick does not rewrite it
        self.tick_file = TickFile(state.dir)

    def log(self, message: str) -> None:
        print(f"cluster client: {message}", file=self._log or sys.stderr, flush=True)

    # -- one tick

    def tick(self, should_stop: Callable[[], bool] = lambda: False) -> list[str]:
        """The tick's steps in order; once `should_stop` says so (SIGTERM, SIGINT) the step
        in flight finishes and no later one starts. Each step is resumable from the state
        file, so the next run picks up where this one stopped. Returns the steps skipped"""
        for i, name in enumerate(TICK_STEPS):
            if should_stop():
                return list(TICK_STEPS[i:])
            getattr(self, name)()
        return []

    def halt(self, reason: str) -> None:
        """Stop on a contract mismatch: mark it for the inbox and tell the user"""
        now = self.clock()
        with self.state.transaction() as data:
            data["halted"] = {"at": now, "reason": reason}
            enqueue_notice(data, f"halt:{now}", "halted",
                           f"[halted] the client stopped: {reason}")
        self.flush_outbox()

    # -- 1. events

    def drain_events(self) -> None:
        while True:
            caught_up = True
            try:
                with self.state.transaction() as data:
                    code, out = self.call("events", options=[("after", data["cursor"]),
                                                             ("limit", EVENTS_PAGE)])
                    if not out.get("ok"):
                        self.log(f"events failed ({code}): {out.get('error')}")
                        return
                    for event in out["events"]:
                        if event.get("contract") != CONTRACT:
                            raise ContractMismatch(
                                f"event {event.get('id')} has contract"
                                f" {event.get('contract')!r}, this client speaks {CONTRACT}")
                        self.handle(data, event)
                    data["cursor"] = max(data["cursor"], int(out["next_after"]))
                    caught_up = len(out["events"]) < EVENTS_PAGE
                    if caught_up and data["rebuilding"]:
                        self._finish_rebuild(data)
            except Retry as exc:
                self.log(f"event handling deferred to the next tick: {exc}")
                return
            if caught_up:
                return

    def _finish_rebuild(self, data: dict[str, Any]) -> None:
        """Caught up after a rebuild: re-send notices only for what is still open"""
        for n in data["suppressed"]:
            order = data["orders"].get(n.get("order_id") or "", {})
            q = data["questions"].get(n["key"].removeprefix("question:"), {})
            still_open = (
                (n["kind"] == "question" and q.get("state") == "awaiting")
                or (n["kind"] == "ready" and order.get("state") == "ready"
                    and n["key"] == f"ready:{n['order_id']}:{order.get('head_sha')}"))
            if still_open:
                data["outbox"].append(n)
        data["suppressed"] = []
        data["rebuilding"] = False
        rec = data.get("recovered") or {}
        if rec:
            enqueue_notice(data, f"recovered:{rec.get('at')}", "recovered",
                           f"[recovered] client state was corrupt, moved to"
                           f" {rec.get('moved_to')}; rebuilt from the event log (open"
                           " questions and ready PRs re-sent, older notices and learnings"
                           " not repeated)")

    def _order(self, data: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
        oid = event["order_id"]
        order = data["orders"].setdefault(oid, new_order(event.get("project")))
        if order.get("seq") is None:
            order["seq"] = event["id"]
        if order.get("project") is None:
            order["project"] = event.get("project")
        if event.get("cluster_id") and not order.get("cluster_id"):
            order["cluster_id"] = event["cluster_id"]  # an alias `leadcost` attributes by
        return order

    def _label(self, data: dict[str, Any], order_id: str | None) -> str:
        order = data["orders"].get(order_id or "", {})
        title = order.get("title")
        return f"{order_id} ({title})" if title else str(order_id)

    def _question_text(self, order_id: str | None, question_id: str) -> str | None:
        """The question's text through `status --order`; None if it is no longer open.
        Raises `Retry` when the cluster cannot say: never record a question without text"""
        if not order_id:
            return None
        code, out = self.call("status", options=[("order", order_id)])
        if not out.get("ok"):
            raise Retry(f"status --order {order_id}: {out.get('error')} ({code})")
        for project in out["projects"].values():
            for cluster in project["clusters"]:
                for q in cluster["questions"]:
                    if q["question_id"] == question_id:
                        return str(q["text"])
        return None

    def _intake(self, data: dict[str, Any], event: dict[str, Any], text: str | None) -> None:
        qid = event["question_id"]
        if qid in data["questions"] or text is None:
            return
        now = self.clock()
        data["questions"][qid] = new_question(event.get("order_id"), event.get("project"),
                                              text, now)
        enqueue_notice(data, f"question:{qid}", "question",
                       f"[question {qid}] {self._label(data, event.get('order_id'))}: {text}"
                       f" -- answer: cluster client answer {qid} \"<text>\"",
                       event.get("order_id"), event.get("project"))

    def handle(self, data: dict[str, Any], e: dict[str, Any]) -> None:
        """React to one event; keyed so a replay changes nothing"""
        t, oid, project = e["type"], e.get("order_id"), e.get("project")
        if t == "accepted" and oid:
            order = self._order(data, e)
            order["state"] = order["state"] or "held"
        elif t == "experiment_created":
            exp_id = e.get("exp_id")
            if exp_id:
                for arm_oid in e.get("orders") or ():
                    order = data["orders"].setdefault(arm_oid, new_order(project))
                    if order.get("project") is None:
                        order["project"] = project
                    order["experiment_id"] = str(exp_id)
        elif t == "question" and e.get("owner") == "client":
            self._intake(data, e, str(e.get("text", "")))
        elif t == "escalated" and e.get("to_owner") == "client":
            if e["question_id"] not in data["questions"]:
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
            # a fresh poll schedule (`poll_prs`): poll now, no failure counted yet
            order.update(state="ready", pr=e.get("pr"), url=e.get("url"),
                         head_sha=e.get("head_sha"), next_poll=0.0, gh_attempts=0,
                         poll_reset=e.get("id"))
            order["repo"] = order.get("repo") or repo_from_url(e.get("url"))
            enqueue_notice(data, f"ready:{oid}:{e.get('head_sha')}", "ready",
                           f"[ready {oid}] {self._label(data, oid)}: PR #{e.get('pr')} to the"
                           f" default branch is green and ready for your merge: {e.get('url')}",
                           oid, project)
        elif t == "cluster_state" and oid:
            order = self._order(data, e)
            to = e.get("to")
            if not (order["state"] in REPORTED.values() and to not in ("merged", "cancelled")):
                order["state"] = to
            order["reason"] = e.get("reason")
            if to in ("failed", "merged", "cancelled"):
                enqueue_notice(data, f"{to}:{oid}", to,
                               f"[{to} {oid}] {self._label(data, oid)}"
                               + (f": {e.get('reason')}" if e.get("reason") else "")
                               # a start refused for good names its rule, the vendor's
                               # message and what to do instead (a resume cannot clear it)
                               + (f" ({e.get('rule')}: {e.get('detail')}; {e.get('hint')})"
                                  if e.get("final") and e.get("rule") else ""),
                               oid, project)
        elif t == "stalled" and oid:
            self._order(data, e)["stalled"] = {"session_id": e.get("session_id"),
                                               "minutes": e.get("minutes"),
                                               **({"reason": e["reason"], "task_id":
                                                   e.get("task_id")}
                                                  if e.get("reason") in (
                                                      "reopen_idle", "worker_idle",
                                                      "review_stuck", "turn_error")
                                                  else {}),
                                               **({"pr": e.get("pr")}
                                                  if e.get("reason") == "review_stuck"
                                                  else {})}
            if e.get("reason") == "reopen_idle":
                line = (f"[stalled {oid}] {self._label(data, oid)}: reopen of task"
                        f" {e.get('task_id')}: its worker idle {e.get('minutes')} min with no new"
                        " commits; the lead was told to cancel the reopen or send the change")
            elif e.get("reason") == "worker_idle":
                line = (f"[stalled {oid}] {self._label(data, oid)}: task {e.get('task_id')}:"
                        f" its {e.get('role') or 'worker'} idle {e.get('minutes')} min with"
                        " nothing delivered or asked; the lead was told")
            elif e.get("reason") == "review_stuck":
                line = (f"[stalled {oid}] {self._label(data, oid)}: PR #{e.get('pr')} (task"
                        f" {e.get('task_id')}) has no review verdict after {e.get('redrives')}"
                        " re-drives of its reviewer; the lead was told (pause then resume the"
                        " order to try the review again)")
            elif e.get("reason") == "turn_error":
                line = (f"[stalled {oid}] {self._label(data, oid)}: {e.get('role')}"
                        f" {e.get('session_id')} keeps ending its turn on an API error"
                        f" ({e.get('error')})")
            else:
                line = (f"[stalled {oid}] {self._label(data, oid)}: session"
                        f" {e.get('session_id')} silent {e.get('minutes')} min")
            enqueue_notice(data, f"event:{e['id']}", "stalled", line, oid, project)
        elif t == "guard_unknown" and oid:
            enqueue_notice(data, f"event:{e['id']}", "guard_unknown",
                           f"[guard_unknown {oid}] {self._label(data, oid)}: the push guard"
                           f" could not check the clone {e.get('count')} ticks in a row (git"
                           " killed or timed out); nothing is held, it keeps retrying",
                           oid, project)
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
        now = self.clock()
        pending = [qid for qid, q in self.state.read()["questions"].items()
                   if q["state"] == "answered" and q.get("next_try", 0.0) <= now]
        for qid in pending:
            deliver(self.state, self.call, qid, self.clock, self.log, self.backoff)

    # -- 4, 5. notices and learnings

    def flush_outbox(self) -> None:
        now = self.clock()
        channels = self.notifier.channels()
        for notice in list(self.state.read()["outbox"]):
            if notice.get("next_try", 0.0) > now:
                continue
            for channel in channels:
                if channel in notice["done"]:
                    continue
                try:
                    sent = self.notifier.send(channel, notice)
                except Exception as exc:  # noqa: BLE001 - a notifier crash is retried
                    self.log(f"notifier {channel} crashed: {exc!r}")
                    sent = False
                with self.state.transaction() as data:
                    for n in data["outbox"]:
                        if n["key"] != notice["key"]:
                            continue
                        if sent and channel not in n["done"]:
                            n["done"].append(channel)
                        elif not sent:
                            n["attempts"] = n.get("attempts", 0) + 1
                            n["next_try"] = now + self.backoff.delay(n["attempts"])
                    data["outbox"] = [n for n in data["outbox"]
                                      if set(channels) - set(n["done"])]
                if not sent:
                    self.log(f"notice {notice['key']} not delivered on {channel}; will retry")
                    break

    def _file_one(self, item: dict[str, Any]) -> tuple[bool, str | None]:
        if self.cfg.learn_cmd is None:
            path = self.state.dir / "learnings.md"
            line = (f"- [{item.get('project')}] ({item.get('order_id')})"
                    f" {' '.join(str(item['text']).split())}\n")
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
            return True, None
        argv = config_mod.render(self.cfg.learn_cmd, {
            "text": item["text"], "project": item.get("project") or "",
            "order_id": item.get("order_id") or ""})
        code = self.learn_runner(argv, str(item["text"]) + "\n")
        return code == 0, None if code == 0 else f"learn_cmd exited {code}"

    def file_learnings(self) -> None:
        now = self.clock()
        for item in list(self.state.read()["learnings"]):
            if item.get("next_try", 0.0) > now:
                continue
            try:
                ok, error = self._file_one(item)
            except Exception as exc:  # noqa: BLE001 - recorded, retried with backoff
                ok, error = False, f"learn_cmd crashed: {exc!r}"
            with self.state.transaction() as data:
                if ok:
                    data["learnings"] = [x for x in data["learnings"]
                                         if x["key"] != item["key"]]
                    continue
                for x in data["learnings"]:
                    if x["key"] == item["key"]:
                        x["attempts"] = x.get("attempts", 0) + 1
                        x["error"] = error
                        x["next_try"] = now + self.backoff.delay(x["attempts"])
            self.log(f"learning {item['key']} not filed ({error}); will retry")

    # -- 6. the PR to the default branch

    def _feedback(self, oid: str, kind: str, text: str | None, tag: str) -> str:
        """`cluster feedback`; returns 'sent', 'moot' (order already left) or 'retry'"""
        with self.state.transaction() as data:
            attempts = data["orders"][oid]["feedback"].setdefault(tag, 0)
        command_id = f"client-feedback-{oid}-{tag}-{attempts}"
        code, out = self.call("feedback", [oid], [("kind", kind), ("command-id", command_id),
                                                  ("text", text)])
        if out.get("ok"):
            return "sent"
        if code in (1, 2):
            with self.state.transaction() as data:  # a refusal replays under its id: next id
                data["orders"][oid]["feedback"][tag] = attempts + 1
            if out.get("error") == "invalid_state" and out.get("state") in (
                    "merged", "cancelled", "failed", "running", "finishing"):
                return "moot"
        self.log(f"feedback {kind} on {oid} not accepted: {out.get('error')}")
        return "retry"

    def _poll_schedules(self, orders: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """`{order_id: {reset, next_poll, gh_attempts}}` of the orders polled now: `tick.json`'s
        entry while it counts from the order's last `ready_for_main` (`poll_reset`), else the
        schedule that event reset in `state.json` (poll now, no failure yet). Others dropped"""
        known = self.tick_file.read().get("polls")
        known = known if isinstance(known, dict) else {}
        out: dict[str, dict[str, Any]] = {}
        for oid, order in orders.items():
            if order["state"] not in POLLED or order.get("pr") is None:
                continue
            s = known.get(oid)
            if (isinstance(s, dict) and s.get("reset") == order.get("poll_reset")
                    and isinstance(s.get("next_poll"), int | float)
                    and isinstance(s.get("gh_attempts"), int)):
                out[oid] = dict(s)
            else:
                out[oid] = {"reset": order.get("poll_reset"),
                            "next_poll": float(order.get("next_poll") or 0.0),
                            "gh_attempts": int(order.get("gh_attempts") or 0)}
        return out

    def poll_prs(self) -> None:
        """Each polled PR when its schedule says; the schedule (`tick.json` `polls`, not
        `state.json`: a poll that changes nothing else rewrites no state) is written before
        reacting, as `gh` answered or failed"""
        now = self.clock()
        orders = self.state.read()["orders"]
        polls = self._poll_schedules(orders)
        perms: dict[tuple[str, str], bool] = {}
        for oid, order in orders.items():
            if oid not in polls:
                continue
            sched = polls[oid]
            if now < sched["next_poll"]:
                continue
            repo = order.get("repo") or repo_from_url(order.get("url"))
            argv = ["pr", "view", str(order["pr"]), "--json",
                    "state,url,reviews,comments,isCrossRepository,headRepositoryOwner"]
            if repo:
                argv += ["--repo", repo]
            code, out, err = self.gh.run(*argv)
            pr: Any = None
            if code == 0:
                try:
                    pr = json.loads(out)
                except ValueError:
                    err = "not JSON"
            if isinstance(pr, dict):
                sched["gh_attempts"] = 0
                sched["next_poll"] = now + self.cfg.poll_seconds
            else:
                sched["gh_attempts"] += 1
                sched["next_poll"] = now + max(self.cfg.poll_seconds,
                                               self.backoff.delay(sched["gh_attempts"]))
            self.tick_file.update(polls=polls)
            if not isinstance(pr, dict):
                self.log(f"gh pr view {order['pr']} for {oid} failed: {err.strip()[:200]}")
                continue
            self._react_to_pr(oid, order, repo, pr, perms)
        self.tick_file.update(polls=polls)  # orders no longer polled dropped

    def _member_has_write(self, repo: str | None, author: str,
                          perms: dict[tuple[str, str], bool] | None = None) -> bool:
        """Whether an org MEMBER has write (or admin/maintain) permission on `repo`. Fails
        closed on invalid repo/login, non-zero `gh api` exit, invalid JSON or missing/lower
        permission. Cached in `perms` per `(repo, author.casefold())` within a poll."""
        if not _valid_repo(repo) or not _valid_login(author):
            return False
        key = (repo, author.casefold())
        if perms is not None and key in perms:
            return perms[key]
        code, out, _ = self.gh.run("api", f"repos/{repo}/collaborators/{author}/permission")
        trusted = False
        if code == 0:
            try:
                payload = json.loads(out)
            except ValueError:
                payload = None
            if isinstance(payload, dict):
                perm = payload.get("permission")
                trusted = isinstance(perm, str) and perm in WRITE_PERMISSIONS
        if perms is not None:
            perms[key] = trusted
        return trusted

    def _trusted(self, repo: str | None, item: dict[str, Any],
                 perms: dict[tuple[str, str], bool] | None = None) -> bool:
        """Whether a review's or comment's author may send the cluster back to work: its
        login equals `review_login` (default: the repo's owner), compared without case as
        GitHub does, or GitHub reports its `authorAssociation` as OWNER or COLLABORATOR,
        or as MEMBER with verified write (or admin/maintain) permission on `repo`. A missing
        association trusts nobody but that login, so an app's review (association NONE) is
        not trusted; a `[bot]` login is also refused outright. No extra allowlist: an
        outside reviewer is made a collaborator on GitHub."""
        author = str((item.get("author") or {}).get("login") or "")
        if not author or author.endswith("[bot]"):
            return False
        login = self.cfg.review_login or (repo.split("/")[0] if _valid_repo(repo) else None)
        if login and author.casefold() == login.casefold():
            return True
        assoc = str(item.get("authorAssociation") or "").upper()
        if assoc in TRUSTED_ASSOCIATIONS:
            return True
        if assoc == "MEMBER":
            return self._member_has_write(repo, author, perms)
        return False

    def _relayable(self, repo: str | None, pr: dict[str, Any],
                   perms: dict[tuple[str, str], bool] | None = None
                   ) -> list[tuple[str, str, str]]:
        """(key, author, text) of feedback that sends the cluster back to work, from a
        trusted author only (`_trusted`): a CHANGES_REQUESTED review, or a COMMENTED review
        or PR comment that starts with `review_marker`. Approvals and plain comments are
        ignored."""
        if perms is None:
            perms = {}
        marker = self.cfg.review_marker
        out = []
        for kind, items in (("r", pr.get("reviews") or []), ("c", pr.get("comments") or [])):
            for item in items:
                body = str(item.get("body") or "").strip()
                if kind == "r" and item.get("state") == "CHANGES_REQUESTED":
                    text = body or "(changes requested)"
                elif (kind == "c" or item.get("state") == "COMMENTED") and body.startswith(marker):
                    text = body[len(marker):].strip()
                    if not text:
                        continue
                else:
                    continue
                if not self._trusted(repo, item, perms):
                    continue
                author = str((item.get("author") or {}).get("login") or "")
                out.append((f"{kind}:{_item_key(item)}", author, text))
        return out

    def _untrusted_changes(self, repo: str | None, pr: dict[str, Any],
                           perms: dict[tuple[str, str], bool] | None = None
                           ) -> list[tuple[str, str]]:
        """(key, login) of each CHANGES_REQUESTED review by an author `_trusted` refuses,
        `[bot]` logins aside: it is not relayed, only noted to the user, without its text"""
        if perms is None:
            perms = {}
        out = []
        for item in pr.get("reviews") or []:
            author = str((item.get("author") or {}).get("login") or "")
            if (item.get("state") != "CHANGES_REQUESTED" or author.endswith("[bot]")
                    or self._trusted(repo, item, perms)):
                continue
            out.append((f"r:{_item_key(item)}", _safe_login(author)))
        return out

    def _note_ignored(self, oid: str, ignored: list[tuple[str, str]]) -> None:
        """One notice per ignored review for the first `IGNORED_NOTICES` of an order, then
        one more saying how many were ignored past them; a review the client already relayed
        (before this rule) is not one. The order keeps at most `IGNORED_NOTICES` keys"""
        with self.state.transaction() as data:
            o = data["orders"][oid]
            noted = list(o.get("reviews_ignored") or [])
            new = [(k, a) for k, a in ignored
                   if k not in noted and k not in o["reviews_relayed"]]
            if not new:
                return
            label, project = self._label(data, oid), o.get("project")
            for key, author in new:
                if len(noted) < IGNORED_NOTICES:
                    noted.append(key)
                    enqueue_notice(data, f"review-ignored:{oid}:{key}", "review",
                                   f"[review {oid}] {label}: ignored a changes-requested"
                                   f" review by {author}, who is not a trusted reviewer"
                                   " (not relayed to the lead)", oid, project)
                elif not o.get("reviews_ignored_more"):
                    o["reviews_ignored_more"] = True
                    more = sum(1 for k, _ in new if k not in noted)
                    enqueue_notice(data, f"review-ignored-more:{oid}", "review",
                                   f"[review {oid}] {label}: {more} more changes-requested"
                                   " reviews by untrusted authors ignored; no further"
                                   " notice for this order", oid, project)
                    break
            o["reviews_ignored"] = noted

    def _foreign(self, repo: str | None, pr: dict[str, Any]) -> bool:
        """The PR's head is not a branch of `repo` (or GitHub did not say): never acted on"""
        owner = pr.get("headRepositoryOwner")
        login = owner.get("login") if isinstance(owner, dict) else None
        return not (repo and pr.get("isCrossRepository") is False and isinstance(login, str)
                    and login and login.casefold() == repo.split("/")[0].casefold())

    def _react_to_pr(self, oid: str, order: dict[str, Any], repo: str | None,
                     pr: dict[str, Any],
                     perms: dict[tuple[str, str], bool] | None = None) -> None:
        if self._foreign(repo, pr):
            with self.state.transaction() as data:
                enqueue_notice(data, f"pr-foreign:{oid}:{order['pr']}", "review",
                               f"[review {oid}] {self._label(data, oid)}: PR #{order['pr']}"
                               " is not from a branch of the repository; its state and"
                               " reviews are not acted on", oid, order.get("project"))
            return
        state = pr.get("state")
        if state in ("MERGED", "CLOSED") and order["state"] != "ready":
            return  # mid-round: the supervisor and the next `ready` settle it
        if state in ("MERGED", "CLOSED"):
            kind = "merged" if state == "MERGED" else "closed"
            outcome = self._feedback(oid, kind, None, kind)
            if outcome in ("sent", "moot"):
                with self.state.transaction() as data:
                    data["orders"][oid]["state"] = REPORTED[kind]
            return
        if perms is None:
            perms = {}
        ignored = self._untrusted_changes(repo, pr, perms)
        if ignored:
            self._note_ignored(oid, ignored)
        fresh = [r for r in self._relayable(repo, pr, perms)
                 if r[0] not in order["reviews_relayed"]]
        if not fresh:
            return
        text = "\n\n".join(f"{author}: {body}" for _, author, body in fresh)
        keys = sorted(key for key, _, _ in fresh)
        outcome = self._feedback(oid, "review", text, f"review-{short_hash(','.join(keys))}")
        if outcome in ("sent", "moot"):
            with self.state.transaction() as data:
                o = data["orders"][oid]
                o["reviews_relayed"] = sorted(set(o["reviews_relayed"]) | set(keys))
                if outcome == "sent" and o["state"] == "ready":
                    o["state"] = "review_reported"
                enqueue_notice(data, f"review:{oid}:{','.join(keys)}", "review",
                               f"[review {oid}] {self._label(data, oid)}: review feedback sent"
                               " to the lead", oid, o.get("project"))

    # -- 7. reminders

    def remind(self) -> None:
        now = self.clock()
        every = self.cfg.remind_minutes * 60
        # the loop is alive: `status` (read by `release` next) must not call it down
        self.tick_file.update(last_tick=now)
        with self.state.transaction() as data:
            # `status` follows the settings this loop runs with, not a client.toml edited
            # since (the same every tick of a run: written once)
            data["config"] = {"cap": self.cfg.cap, "max_ready": self.cfg.max_ready,
                              "tick_seconds": self.cfg.tick_seconds,
                              "wait_minutes": self.cfg.wait_minutes,
                              "stall_minutes": self.cfg.stall_minutes,
                              "loaded_at": self.started_at}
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
        """Release under the cap (standalone orders one by one; held arms sharing a non-null
        `experiment_id` atomically as one unit, with each experiment counting as 1 slot
        against `max_ready`); then record why each order still held waits (`held_why`, from
        `status` merged with client-side experiment holds) and this tick's time (`last_tick`,
        for `client inbox` and `cluster inbox` to tell a loop that is down) in `tick.json`;
        `state.json` only gets the `[waiting ...]` notices, once per wait"""
        code, out = self.call("status")
        if not out.get("ok"):
            self.log(f"status failed ({code}): {out.get('error')}")
            return
        holds: dict[str, str] = {}
        released: set[str] = set()
        raced = False
        exp_held_why: dict[str, dict[str, Any]] = {}
        for project, p in out["projects"].items():
            live = int(p["live_count"])
            ready = _ready_slots(p["clusters"])
            if p["held"] and self.cfg.max_ready and ready >= self.cfg.max_ready:
                holds[project] = (f"{ready} PRs to the default branch await your merge"
                                  f" (max_ready = {self.cfg.max_ready}); {len(p['held'])}"
                                  " held until you merge or close one")
                continue
            project_released = False
            impossible_holds: list[str] = []
            for exp_id, oids in _held_units(p["held"], p["clusters"]):
                if exp_id is None:
                    oid = oids[0]
                    if live >= self.cfg.cap:
                        break
                    code, res = self.call("release", [oid],
                                          [("command-id", f"client-release-{oid}")])
                    if res.get("ok"):
                        live += 1
                        released.add(oid)
                        project_released = True
                    elif res.get("error") == "state_changed":
                        continue
                    else:
                        self.log(f"release {oid} in {project} failed: {res.get('error')}")
                        break
                    continue
                k = len(oids)
                if k > self.cfg.cap:
                    detail = f"experiment {exp_id} needs {k} slots (cap = {self.cfg.cap})"
                    impossible_holds.append(detail)
                    for oid in oids:
                        exp_held_why[oid] = {
                            "project": project,
                            "reason": "cap",
                            "detail": detail,
                            "experiment_id": exp_id,
                            "slots_needed": k,
                            "cap": self.cfg.cap,
                            "ready_for_main": ready,
                            "max_ready": self.cfg.max_ready,
                        }
                    continue
                if live + k > self.cfg.cap:
                    detail = (f"experiment {exp_id} waits for {k} free slots"
                              f" ({live}/{self.cfg.cap} live)")
                    for oid in oids:
                        exp_held_why[oid] = {
                            "project": project,
                            "reason": "cap",
                            "detail": detail,
                            "experiment_id": exp_id,
                            "slots_needed": k,
                            "live_count": live,
                            "cap": self.cfg.cap,
                            "ready_for_main": ready,
                            "max_ready": self.cfg.max_ready,
                        }
                    break
                code, res = self.call("exp", ["release", exp_id],
                                      [("command-id", f"client-exp-release-{exp_id}")])
                if res.get("ok"):
                    live += k
                    released.update(oids)
                    project_released = True
                elif res.get("error") in ("state_changed", "invalid_state"):
                    raced = True
                    # Unless the experiment itself is proven to be in a non-live terminal
                    # state (cancelled/decided), assume up to all K arms may now be live so
                    # later units in this project never exceed `cap`.
                    if not (res.get("error") == "invalid_state" and not res.get("order_id")
                            and res.get("state") in NON_LIVE_REFUSAL_STATES):
                        live += k
                    continue
                else:
                    self.log(f"exp release {exp_id} in {project} failed: {res.get('error')}")
                    break
            if impossible_holds and not project_released and project not in holds:
                holds[project] = "; ".join(impossible_holds)
        if released or raced:  # status above predates these transitions: read the queue again
            code, again = self.call("status")
            if again.get("ok"):
                out = again
        held_why = {c["order_id"]: {"project": project, **c["held_why"]}
                    for project, p in out["projects"].items() for c in p["clusters"]
                    if c.get("state") == "held" and c.get("held_why")
                    and c["order_id"] not in released}
        still_held = {c["order_id"]
                      for p in out["projects"].values() for c in p["clusters"]
                      if c.get("state") == "held"}
        for oid, entry in exp_held_why.items():
            if oid in released or oid not in still_held:
                continue
            base = held_why.get(oid)
            if base is None:
                held_why[oid] = entry
            elif base.get("experiment_id") or base.get("reason") == "max_ready":
                # `status` already computed fresher experiment-aware (or `max_ready`) `held_why`,
                # including any `depends_on_unmet` detail: never overwrite it with pre-transition
                # client state.
                held_why[oid] = {**entry, **base}
            else:
                merged = {**base, **entry}
                deps = base.get("depends_on_unmet") or []
                if deps:
                    merged["detail"] = (
                        f"{merged['detail']}; depends_on not merged yet:"
                        f" {', '.join(deps)} (its PR to main waits for them)"
                    )
                held_why[oid] = merged
        now = self.clock()

        def waited(w: dict[str, Any]) -> float:  # paused time is not waiting on others
            return now - float(w["since"]) - float(w.get("paused_s") or 0.0)

        waits = {c["order_id"]: {"project": project, "title": c.get("title"), **c["waiting"]}
                 for project, p in out["projects"].items() for c in p["clusters"]
                 if isinstance(c.get("waiting"), dict) and c["waiting"].get("since") is not None
                 and waited(c["waiting"]) >= self.cfg.wait_minutes * 60}
        with self.state.transaction() as data:
            for key in MOVED_TO_TICK:  # an older loop's copies: `tick.json` has them now
                data.pop(key, None)
            for p in out["projects"].values():
                for c in p["clusters"]:
                    exp_id = c.get("experiment_id")
                    if exp_id and c["order_id"] in data["orders"]:
                        data["orders"][c["order_id"]]["experiment_id"] = str(exp_id)
            for oid, w in waits.items():  # once per wait: its key is the wait's start
                on = ", ".join(
                    f"{x.get('order_id')}"
                    + (f" (PR #{x['main_pr']})" if x.get("main_pr") is not None else "")
                    for x in w.get("on") or [])
                enqueue_notice(data, f"waiting:{oid}:{w['since']}", "waiting",
                               f"[waiting {oid}] {self._label(data, oid)}: its PR to the default"
                               f" branch has waited {int(waited(w) // 60)} min"
                               f" on {on}: {w.get('detail')}", oid, w["project"])
        self.tick_file.update(holds=holds, held_why=held_why, waiting=waits,
                              last_tick=self.clock())

    # -- 9. the client-side lead's usage

    def read_lead_usage(self) -> None:
        """Fold the lead sessions seen calling verbs into the state and read their transcripts
        into per-order usage (`leadcost`), at most every `poll_seconds`. The transcripts are
        read outside the state's lock, on a snapshot, within a per-tick budget (`client push`,
        `answer` and `inbox` never wait on it); the lock is taken again only to write
        `lead_usage` and `lead_calls` back, and only when something changed. Only this step
        writes those two keys. The state is the single source of truth: it records how much of
        the id store (`leadcost.Seen`) its counts cover (`seen_bytes`). Each read first cuts
        the store back to that length, then appends this tick's ids, then writes the state
        with the new length. A crash or a failed write anywhere leaves ids the state does not
        cover; they are cut at the next read and their calls read and counted again from the
        committed offsets: nothing lost, nothing counted twice. A failure is logged and the
        next read starts where the last saved one stopped"""
        if not self.cfg.lead_cost:
            return
        now = self.clock()
        if now < self.next_lead_read:
            return
        self.next_lead_read = now + self.cfg.poll_seconds
        committed: int | None = None
        try:
            files = leadcost.take_spool(self.state.dir)
            if files:
                with self.state.transaction() as data:
                    leadcost.fold(data, files)
                leadcost.drop_spool(files)
            snap = self.state.peek()
            committed = int((snap.get("lead_usage") or {}).get("seen_bytes") or 0)
            self.lead_seen.sync(committed)
            changed = leadcost.read(snap, now, self.cfg.lead_settle_minutes * 60,
                                    self.lead_seen, checkouts=self.cfg.lead_checkouts,
                                    keep_days=self.cfg.lead_keep_days)
            if changed:
                snap["lead_usage"]["seen_bytes"] = self.lead_seen.flush()
                with self.state.transaction() as data:
                    data["lead_usage"] = snap["lead_usage"]
                    data["lead_calls"] = snap["lead_calls"]
        except Exception as exc:  # noqa: BLE001 - lead usage is a report, never a stop
            if committed is not None:
                try:  # this tick's ids are not committed: cut them, so they count next read
                    self.lead_seen.sync(committed)
                except OSError:
                    pass  # cut at the next read's sync
            self.log(f"lead usage not read: {exc!r}")

    # -- the loop

    def run(self, should_stop: Callable[[], bool],
            sleep: Callable[[float], None] = time.sleep) -> str | None:
        """Tick until asked to stop; returns the reason if a contract mismatch stopped it"""
        with self.state.transaction() as data:
            data["halted"] = None
        while not should_stop():
            try:
                self.tick(should_stop)
            except ContractMismatch as exc:
                self.halt(str(exc))
                return str(exc)
            except Exception as exc:  # noqa: BLE001 - one bad tick never ends the loop
                self.log(f"tick failed: {exc!r}")
            waited = 0.0
            while waited < self.cfg.tick_seconds and not should_stop():
                step = min(0.2, self.cfg.tick_seconds - waited)
                sleep(step)
                waited += step
        return None


#: GitHub `authorAssociation` values unconditionally trusted without checking repo permission
TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "COLLABORATOR"})
#: GitHub collaborator `permission` values granting write access (covers write, maintain, admin)
WRITE_PERMISSIONS = frozenset({"admin", "write"})
#: Safe GitHub user/org login: ASCII alphanumerics, hyphens, underscores (EMU); max 39 chars;
#: no leading/trailing hyphen or underscore, no slashes, dots, query chars or whitespace
_GITHUB_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_-]{0,37}[A-Za-z0-9])?")
#: Safe GitHub repository name segment: ASCII alphanumerics, '.', '_', '-' (not '.' or '..')
_GITHUB_REPO_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")
#: Per order, ignored reviews noticed one by one; past them, one notice counts the rest
IGNORED_NOTICES = 3


def _valid_login(login: str) -> bool:
    return bool(_GITHUB_LOGIN.fullmatch(login))


def _valid_repo(repo: str | None) -> TypeGuard[str]:
    if not repo:
        return False
    parts = repo.split("/")
    if len(parts) != 2:
        return False
    owner, name = parts
    return (bool(_GITHUB_LOGIN.fullmatch(owner))
            and bool(_GITHUB_REPO_NAME.fullmatch(name))
            and name not in (".", ".."))


def _safe_login(login: str) -> str:
    """A login as a notice shows it: GitHub's login characters only, at most 39"""
    kept = "".join(ch for ch in login if ch.isascii() and (ch.isalnum() or ch == "-"))
    return kept[:39] or "(unknown)"


def _item_key(item: dict[str, Any]) -> str:
    iid = item.get("id")
    if iid:
        return str(iid)
    return short_hash(json.dumps([item.get("submittedAt") or item.get("createdAt"),
                                  item.get("body")]))


def new_order(project: str | None) -> dict[str, Any]:
    return {"project": project, "title": None, "seq": None, "state": None, "repo": None,
            "pr": None, "url": None, "head_sha": None, "next_poll": 0.0, "gh_attempts": 0,
            "reviews_relayed": [], "feedback": {}, "reason": None, "stalled": None,
            "cluster_id": None, "poll_reset": None}


def new_question(order_id: str | None, project: str | None, text: str | None,
                 now: float) -> dict[str, Any]:
    return {"order_id": order_id, "project": project, "text": text, "state": "awaiting",
            "asked_at": now, "notified_at": now, "reminders": 0, "judged": False,
            "answer": None, "by": None, "answered_at": None, "delivered_at": None,
            "error": None, "attempts": 0, "next_try": 0.0}


def record_answer(q: dict[str, Any], text: str, by: str, now: float) -> None:
    q.update(state="answered", answer=text, by=by, answered_at=now, error=None, attempts=0,
             next_try=0.0)


def deliver(state: StateFile, call: Call, qid: str, clock: Callable[[], float],
            log: Callable[[str], None], backoff: Backoff) -> dict[str, Any]:
    """Send a recorded answer with `cluster answer`; the outcome is written back. A refusal
    (exit 1) or bad arguments (exit 2) is final: the question is `failed` with the reason"""
    q = state.read()["questions"][qid]
    code, out = call("answer", [qid, q["answer"]],
                     [("command-id", answer_command_id(qid, q["answer"]))])
    with state.transaction() as data:
        rec = data["questions"][qid]
        if rec["state"] != "answered" or rec["answer"] != q["answer"]:
            return out
        if out.get("ok"):
            rec.update(state="delivered", delivered_at=clock(), error=None)
        elif code in (1, 2):
            reason = str(out.get("error")) + (f" (now owned by {out['current_owner']})"
                                              if out.get("current_owner") else "")
            rec.update(state="failed", error=reason)
            enqueue_notice(data, f"failed-answer:{qid}:{short_hash(q['answer'])}",
                           "answer_failed", f"[answer failed {qid}] {reason}",
                           rec.get("order_id"), rec.get("project"))
        else:
            rec["attempts"] = rec.get("attempts", 0) + 1
            rec["next_try"] = clock() + backoff.delay(rec["attempts"])
            rec["error"] = out.get("error")
            log(f"answer {qid} not delivered yet: {out.get('error')}")
    return out


#: Experiment states in an `exp release` `invalid_state` reply that cannot have added live
#: orders (when the refusal is at the experiment level, with no arm `order_id`)
NON_LIVE_REFUSAL_STATES = frozenset({"cancelled", "decided"})


def _ready_slots(clusters: Sequence[dict[str, Any]]) -> int:
    """Count `ready_for_main` slots against `max_ready`: each non-experiment `ready_for_main`
    order counts 1, and each distinct non-null `experiment_id` with at least one
    `ready_for_main` arm counts 1"""
    standalone = 0
    experiments: set[str] = set()
    for c in clusters:
        if c.get("state") != "ready_for_main":
            continue
        exp_id = c.get("experiment_id")
        if exp_id:
            experiments.add(str(exp_id))
        else:
            standalone += 1
    return standalone + len(experiments)


def _held_units(held: Sequence[str],
                clusters: Sequence[dict[str, Any]]) -> list[tuple[str | None, list[str]]]:
    """Group held order IDs by non-null `experiment_id`, preserving FIFO order by each
    unit's earliest position in `held`: `(None, [oid])` for a standalone order, or
    `(exp_id, [oid, ...])` for all held arms sharing one experiment"""
    exp_by_oid = {c["order_id"]: (str(c["experiment_id"]) if c.get("experiment_id") else None)
                  for c in clusters}
    units: list[tuple[str | None, list[str]]] = []
    groups: dict[str, list[str]] = {}
    for oid in held:
        exp_id = exp_by_oid.get(oid)
        if exp_id is None:
            units.append((None, [oid]))
        elif exp_id in groups:
            groups[exp_id].append(oid)
        else:
            arms = [oid]
            groups[exp_id] = arms
            units.append((exp_id, arms))
    return units


def state_dir(base: Path) -> Path:
    return base / "client"

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
