"""`cluster client`: the thin client (design 4, build step 13)

    cluster client run [--once]          the loop: events, notices, PR polling, releases
    cluster client push <order file>     validate an order file and push it (it lands held)
    cluster client answer <qid> <text>   record your answer and deliver it to the cluster
    cluster client inbox                 what needs you: questions, ready PRs (FIFO), failures

It talks to the cluster only through public verbs (`cluster <verb> --json`) and to GitHub only
through `gh pr view`; it never merges. Configuration: `$CLUSTER_HOME/client.toml`
(`config`); its own state: `$CLUSTER_HOME/client/` (`state`).
"""

import argparse
import fcntl
import signal
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from .. import boundary, home
from ..client_verbs import ArgsError, Parser
from . import config as config_mod
from . import judge as judge_mod
from . import orderfile
from .client import Client, deliver, record_answer, state_dir
from .notify import DefaultNotifier
from .state import StateFile
from .transport import GhCli, InProcessTransport, SubprocessTransport, Transport

LOCK = "client.lock"


def _transport(cfg: config_mod.Config) -> Transport:
    return SubprocessTransport(cfg.cluster_cmd) if cfg.cluster_cmd else SubprocessTransport()


def build(cfg: config_mod.Config, transport: Transport | None = None, **kw: Any) -> Client:
    base = home.cluster_home()
    return Client(cfg, transport or _transport(cfg), kw.pop("gh", GhCli(cfg.gh)),
                  kw.pop("notifier", DefaultNotifier(cfg.notify_cmd)),
                  kw.pop("judge", judge_mod.make(cfg.judge)), StateFile(state_dir(base)),
                  **kw)


def push(path: Path, transport: Transport, state: StateFile) -> dict[str, Any]:
    """Validate an order file, push it, and remember its title and repo for notices"""
    order = orderfile.load(path)
    with tempfile.TemporaryDirectory() as tmp:
        brief = Path(tmp) / "brief.md"
        brief.write_text(order.full_brief(), encoding="utf-8")
        code, out = transport.call(*order.push_argv(brief))
    if out.get("ok"):
        with state.transaction() as data:
            rec = data["orders"].setdefault(order.order_id, {
                "project": order.project, "seq": None, "state": "held", "pr": None,
                "url": None, "head_sha": None, "last_poll": 0.0, "reviews_relayed": [],
                "feedback": {}, "reason": None, "stalled": None})
            rec.update(title=order.title, repo=order.repo, kind=order.kind)
    return {**out, "order_id": order.order_id, "kind": order.kind}


def answer(qid: str, text: str, transport: Transport, state: StateFile) -> dict[str, Any]:
    """Record the user's answer first, then deliver it; the loop retries an undelivered one"""
    if not text.strip():
        return {"ok": False, "error": "bad_args", "detail": "answer text is empty"}
    clock = time.time
    with state.transaction() as data:
        q = data["questions"].setdefault(qid, {
            "order_id": None, "project": None, "text": None, "state": "awaiting",
            "asked_at": clock(), "notified_at": clock(), "reminders": 0, "judged": True,
            "answer": None, "by": None, "answered_at": None, "delivered_at": None,
            "error": None})
        if q["state"] in ("delivered", "closed"):
            return {"ok": False, "error": "invalid_state", "question_id": qid,
                    "state": q["state"]}
        record_answer(q, text, "user", clock())
    out = deliver(state, transport, qid, clock, lambda m: print(m, file=sys.stderr))
    rec = state.read()["questions"][qid]
    if out.get("ok"):
        return {"ok": True, "question_id": qid, "state": rec["state"]}
    if rec["state"] == "refused":
        return {**out, "question_id": qid, "state": "refused"}
    return {"ok": True, "question_id": qid, "state": "answered", "delivered": False,
            "detail": f"recorded; `client run` will deliver it ({out.get('error')})"}


def inbox(state: StateFile) -> dict[str, Any]:
    """The client's view of what needs the user, ready PRs oldest-pushed first"""
    data = state.read()
    orders = data["orders"]
    questions = [{"question_id": qid, "order_id": q["order_id"], "text": q["text"],
                  "state": q["state"], **({"error": q["error"]} if q.get("error") else {})}
                 for qid, q in data["questions"].items()
                 if q["state"] in ("awaiting", "answered", "refused")]
    ready = sorted(((o.get("seq") or 0, oid, o) for oid, o in orders.items()
                    if o.get("state") == "ready"), key=lambda x: (x[0], x[1]))
    return {"ok": True,
            "questions": questions,
            "ready": [{"order_id": oid, "title": o.get("title"), "pr": o.get("pr"),
                       "url": o.get("url")} for _, oid, o in ready],
            "failed": [{"order_id": oid, "title": o.get("title"), "reason": o.get("reason")}
                       for oid, o in orders.items() if o.get("state") == "failed"],
            "stalled": [{"order_id": oid, **o["stalled"]} for oid, o in orders.items()
                        if o.get("stalled") and o.get("state") in (
                            "starting", "running", "paused", "finishing")],
            "unsent_notices": len(data["outbox"]), "unfiled_learnings": len(data["learnings"])}


def run_loop(cfg: config_mod.Config, once: bool, transport: Transport | None = None
             ) -> dict[str, Any]:
    base = home.cluster_home()
    base.mkdir(parents=True, exist_ok=True)
    with open(base / LOCK, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ok": False, "error": "client_running",
                    "detail": f"another `cluster client run` holds {LOCK}"}
        client = build(cfg, transport)
        if once:
            client.tick()
            return {"ok": True, "ticks": 1}
        stop = {"now": False}

        def on_signal(signum: int, frame: object) -> None:
            stop["now"] = True

        previous = {s: signal.signal(s, on_signal) for s in (signal.SIGINT, signal.SIGTERM)}
        try:
            client.run(lambda: stop["now"])
        finally:
            for s, h in previous.items():
                signal.signal(s, h)
        return {"ok": True, "stopped": True}


def _parser() -> Parser:
    p = Parser(prog="cluster client", description="the thin client (design 4)")
    sub = p.add_subparsers(dest="sub", required=True, parser_class=Parser)
    r = sub.add_parser("run", help="the loop: events, notices, PR polling, releases")
    r.add_argument("--once", action="store_true", help="one tick, then exit")
    pu = sub.add_parser("push", help="push an order file (TOML or JSON; docs/orders.md)")
    pu.add_argument("file")
    pu.add_argument("--check", action="store_true", help="validate only; push nothing")
    a = sub.add_parser("answer", help="answer a question put to you")
    a.add_argument("question_id")
    a.add_argument("text")
    sub.add_parser("inbox", help="questions, ready PRs (FIFO), failures, stalls")
    for s in sub.choices.values():
        s.add_argument("--json", action="store_true", help="one JSON object on one line")
    return p


def main(verb: str, argv: list[str]) -> int:
    as_json = "--json" in argv
    try:
        ns = _parser().parse_args(argv)
    except ArgsError as exc:
        boundary.emit({"ok": False, "error": "bad_args", "detail": str(exc)}, as_json)
        return boundary.BAD_ARGS
    except SystemExit as exc:  # --help
        return int(exc.code or 0)
    return boundary.guarded(lambda: dispatch(ns), ns.json)


def dispatch(ns: argparse.Namespace, transport: Transport | None = None) -> dict[str, Any]:
    try:
        cfg = config_mod.load()
    except config_mod.ConfigError as exc:
        return {"ok": False, "error": "bad_args", "detail": f"client.toml: {exc}"}
    state = StateFile(state_dir(home.cluster_home()))
    t = transport or _transport(cfg)
    if ns.sub == "push":
        try:
            order = orderfile.load(Path(ns.file))
        except orderfile.OrderFileError as exc:
            return {"ok": False, "error": "bad_args", "detail": str(exc)}
        if ns.check:
            return {"ok": True, "order_id": order.order_id, "kind": order.kind, "checked": True}
        return push(Path(ns.file), t, state)
    if ns.sub == "answer":
        return answer(ns.question_id, ns.text, t, state)
    if ns.sub == "inbox":
        return inbox(state)
    return run_loop(cfg, ns.once, transport)


__all__ = ["InProcessTransport", "main"]
