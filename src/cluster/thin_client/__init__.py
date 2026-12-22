# cluster hook protocol 1
"""`cluster client`: the thin client (design 4, build step 13)

    cluster client run [--once]          the loop: events, notices, PR polling, releases
    cluster client push <order file>     validate an order file and push it (it lands held)
    cluster client answer <qid> <text>   record your answer and deliver it to the cluster
                                         (or `--text-file <path>`, `-` for standard input;
                                         `--project <p>`: refused unless it is p's question)
    cluster client inbox                 what needs you: questions, ready PRs (FIFO), failures,
                                         held orders and why (`--project`, `--order` narrow)
    cluster client unit                  print a systemd user unit for the loop

`client run` stops gracefully on SIGTERM/SIGINT: the step in flight (and its `cluster` or
`gh` child) finishes, no later step starts, and it exits 0. Its unit (`client unit`) sets
`KillMode=mixed` so systemd signals the loop only, not its children (`units`).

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
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import boundary, home, procs, registry, units
from ..client_verbs import ArgsError, Parser, read_text_arg
from . import config as config_mod
from . import judge as judge_mod
from . import leadcost, orderfile
from . import state as state_mod
from .client import (
    Backoff,
    Client,
    checked,
    deliver,
    new_order,
    new_question,
    record_answer,
    state_dir,
)
from .notify import DefaultNotifier
from .state import StateFile
from .transport import ContractMismatch, GhCli, InProcessTransport, SubprocessTransport, Transport

LOCK = "client.lock"


def _transport(cfg: config_mod.Config) -> Transport:
    return SubprocessTransport(cfg.cluster_cmd) if cfg.cluster_cmd else SubprocessTransport()


def build(cfg: config_mod.Config, transport: Transport | None = None, **kw: Any) -> Client:
    base = home.cluster_home()
    return Client(cfg, transport or _transport(cfg), kw.pop("gh", GhCli(cfg.gh)),
                  kw.pop("notifier", DefaultNotifier(cfg.notify_cmd)),
                  kw.pop("judge", judge_mod.make(cfg.judge)), StateFile(state_dir(base)),
                  **kw)


def _mismatch(exc: ContractMismatch) -> dict[str, Any]:
    return {"ok": False, "error": "contract_mismatch", "detail": str(exc)}


def push(path: Path, transport: Transport, state: StateFile) -> dict[str, Any]:
    """Validate an order file, push it, and remember its title and repo for notices"""
    order = orderfile.load(path)
    with tempfile.TemporaryDirectory() as tmp:
        brief = Path(tmp) / "brief.md"
        brief.write_text(order.full_brief(), encoding="utf-8")
        try:
            code, out = checked(transport)("push", options=order.push_options(brief))
        except ContractMismatch as exc:
            return _mismatch(exc)
    if out.get("ok"):
        with state.transaction() as data:
            rec = data["orders"].setdefault(order.order_id, new_order(order.project))
            rec["state"] = rec["state"] or "held"
            rec.update(title=order.title, repo=order.repo, kind=order.kind)
    return {**out, "order_id": order.order_id, "kind": order.kind}


def _question_project(qid: str, transport: Transport,
                      state: StateFile) -> tuple[str | None, str | None]:
    """(project, order_id) of a question: from the client's own record, else from the open
    questions `status` lists; (None, None) when neither knows it"""
    q = state.read()["questions"].get(qid)
    if q and q.get("project"):
        return q["project"], q.get("order_id")
    code, out = checked(transport)("status")
    if not out.get("ok"):
        raise RuntimeError(f"status: {out.get('error')} ({code})")
    for project, p in out["projects"].items():
        for cluster in p["clusters"]:
            if any(x["question_id"] == qid for x in cluster["questions"]):
                return project, cluster["order_id"]
    return None, None


def project_refusal(qid: str, expected: str, transport: Transport,
                    state: StateFile) -> dict[str, Any] | None:
    """`client answer --project <p>`: a refusal when the question belongs to another project
    (`wrong_project`) or its project cannot be confirmed (`unknown_question`); None when it
    is that project's. Checked before anything is recorded"""
    try:
        project, order_id = _question_project(qid, transport, state)
    except ContractMismatch as exc:
        return _mismatch(exc)
    except RuntimeError as exc:
        return {"ok": False, "error": "unavailable", "question_id": qid, "detail": str(exc)}
    if project == expected:
        return None
    if project is None:
        return {"ok": False, "error": "unknown_question", "question_id": qid,
                "detail": f"cannot confirm question {qid} belongs to project {expected!r}:"
                " this client has no record of it and it is not open in the cluster; nothing"
                " was recorded"}
    return {"ok": False, "error": "wrong_project", "question_id": qid, "order_id": order_id,
            "project": project, "expected": expected,
            "detail": f"question {qid} belongs to project {project!r} (order {order_id}), not"
            f" {expected!r}; nothing was recorded"}


def answer(qid: str, text: str, transport: Transport, state: StateFile,
           cfg: config_mod.Config | None = None,
           clock: Callable[[], float] = time.time, project: str | None = None
           ) -> dict[str, Any]:
    """Record the user's answer first, then deliver it; the loop retries an undelivered one.
    A question the user already answered (`delivered`, e.g. an interim `wait`) takes another
    answer: the cluster mails it to the asker as a follow-up and the question stays answered.
    `project`: refused, nothing recorded, unless the question is that project's
    (`project_refusal`)"""
    if not text.strip():
        return {"ok": False, "error": "bad_args", "detail": "answer text is empty"}
    if project is not None:
        refusal = project_refusal(qid, project, transport, state)
        if refusal is not None:
            return refusal
    with state.transaction() as data:
        q = data["questions"].setdefault(qid, {**new_question(None, None, None, clock()),
                                               "judged": True})
        if q["state"] == "closed":
            return {"ok": False, "error": "invalid_state", "question_id": qid,
                    "state": q["state"]}
        record_answer(q, text, "user", clock())
    backoff = Backoff((cfg or config_mod.Config()).backoff_max_seconds)
    try:
        out = deliver(state, checked(transport), qid, clock,
                      lambda m: print(m, file=sys.stderr), backoff)
    except ContractMismatch as exc:
        return _mismatch(exc)
    rec = state.read()["questions"][qid]
    if out.get("ok"):
        return {"ok": True, "question_id": qid, "state": rec["state"]}
    if rec["state"] == "failed":
        return {**out, "question_id": qid, "state": "failed", "reason": rec["error"]}
    return {"ok": True, "question_id": qid, "state": "answered", "delivered": False,
            "detail": f"recorded; `client run` will deliver it ({out.get('error')})"}


def inbox(state: StateFile, cfg: config_mod.Config | None = None, project: str | None = None,
          order_id: str | None = None, now: float | None = None) -> dict[str, Any]:
    """The client's view of what needs the user, ready PRs oldest-pushed first. Every row
    carries its `project`; `project` / `order_id` narrow every list (and count) to it.
    `held`: why each held order waited at the loop's last tick; `waiting`: orders held at
    `finishing` by another order for `wait_minutes` or longer then; `client_loop`: that tick, and
    `loop_down` in words when it is too old"""
    cfg = cfg or config_mod.Config()
    data = state.read()
    orders = data["orders"]
    snap = state_mod.tick_view(data, state_mod.read_tick(state.dir))  # as of the last tick

    def keep(p: str | None, oid: str | None) -> bool:
        return ((project is None or p == project)
                and (order_id is None or oid == order_id))

    def proj(oid: str | None) -> str | None:
        return orders.get(oid or "", {}).get("project")

    questions = [{"question_id": qid, "order_id": q["order_id"],
                  "project": q.get("project") or proj(q["order_id"]), "text": q["text"],
                  "state": q["state"], **({"error": q["error"]} if q.get("error") else {})}
                 for qid, q in data["questions"].items()
                 if q["state"] in ("awaiting", "answered", "failed")]
    questions = [q for q in questions if keep(q["project"], q["order_id"])]
    mine = {oid: o for oid, o in orders.items() if keep(o.get("project"), oid)}
    ready = sorted(((o.get("seq") or 0, oid, o) for oid, o in mine.items()
                    if o.get("state") == "ready"), key=lambda x: (x[0], x[1]))
    held = [{"order_id": oid, **why, "title": orders.get(oid, {}).get("title")}
            for oid, why in snap["held_why"].items()
            if keep(why.get("project"), oid)
            and orders.get(oid, {}).get("state") in (None, "held")]
    held.sort(key=lambda x: (str(x.get("project")), x.get("position") or 0))
    loop = state_mod.loop_view(snap["last_tick"], cfg.tick_seconds, now)
    out: dict[str, Any] = {
        "ok": True,
        "questions": questions,
        "ready": [{"order_id": oid, "project": o.get("project"), "title": o.get("title"),
                   "pr": o.get("pr"), "url": o.get("url")} for _, oid, o in ready],
        "ready_waiting": len(ready),
        "failed": [{"order_id": oid, "project": o.get("project"), "title": o.get("title"),
                    "reason": o.get("reason")}
                   for oid, o in mine.items() if o.get("state") == "failed"],
        "stalled": [{"order_id": oid, "project": o.get("project"), **o["stalled"]}
                    for oid, o in mine.items()
                    if o.get("stalled") and o.get("state") in (
                        "starting", "running", "paused", "finishing")],
        "releases_held": {p: r for p, r in snap["holds"].items()
                          if project is None or p == project},
        "held": held,
        "waiting": sorted(({"order_id": oid, **w}
                           for oid, w in snap["waiting"].items()
                           if keep(w.get("project"), oid)
                           and orders.get(oid, {}).get("state") in (None, "finishing")),
                          key=lambda x: (float(x.get("since") or 0), x["order_id"])),
        "client_loop": loop,
        "unsent_notices": sum(1 for n in data["outbox"]
                              if keep(n.get("project"), n.get("order_id"))),
        "unfiled_learnings": sum(1 for x in data["learnings"]
                                 if keep(x.get("project"), x.get("order_id"))),
        "failing_learnings": [{"key": x["key"], "project": x.get("project"),
                               "order_id": x.get("order_id"), "error": x.get("error"),
                               "attempts": x.get("attempts")}
                              for x in data["learnings"] if x.get("attempts")
                              and keep(x.get("project"), x.get("order_id"))]}
    if loop["down"]:
        out["loop_down"] = loop["detail"]
    ready_exp_ids = {(o.get("project"), str(o["experiment_id"]))
                     for _, _, o in ready if o.get("experiment_id")}
    ready_slots = sum(1 for _, _, o in ready if not o.get("experiment_id")) + len(ready_exp_ids)
    if cfg.max_ready and ready_slots >= cfg.max_ready:
        out["warning"] = (f"{ready_slots} PRs await your merge (max_ready = {cfg.max_ready});"
                          " further held orders are not released until you merge or close one")
    if data.get("halted"):
        out["halted"] = data["halted"]
    if data.get("recovered"):
        out["recovered"] = data["recovered"]
    return out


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
            try:
                client.tick()
            except ContractMismatch as exc:
                client.halt(str(exc))
                return _mismatch(exc)
            return {"ok": True, "ticks": 1}
        registry.register_service("client", base)
        stop = {"now": False}

        def on_signal(signum: int, frame: object) -> None:
            stop["now"] = True

        previous = {s: signal.signal(s, on_signal) for s in (signal.SIGINT, signal.SIGTERM)}
        try:
            with procs.running("client", base):
                halted = client.run(lambda: stop["now"])
        finally:
            for s, h in previous.items():
                signal.signal(s, h)
        if halted:
            return {"ok": False, "error": "contract_mismatch", "detail": halted}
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
    a.add_argument("text", nargs="?")
    a.add_argument("--text-file", help="read the answer from this file (`-`: standard input)")
    a.add_argument("--project", help="refuse, recording nothing, unless the question belongs"
                   " to this project (wrong_project)")
    i = sub.add_parser("inbox", help="questions, ready PRs (FIFO), failures, stalls, held"
                       " orders and why, the loop's last tick")
    i.add_argument("--project", help="only this project's rows")
    i.add_argument("--order", help="only this order's rows")
    u = sub.add_parser("unit", help="print a service unit (systemd or macOS LaunchAgent plist)"
                       " for the loop (`client run`)")
    u.add_argument("--format", choices=units.UNIT_FORMATS, default=None,
                   help="unit format: systemd or launchd (default: launchd on macOS, systemd"
                        " otherwise)")
    u.add_argument("--launchd", action="store_true",
                   help="alias for --format launchd")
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
    if ns.sub == "unit" and not ns.json:
        try:
            fmt = units.resolve_unit_format(ns.format, launchd=ns.launchd)
        except ValueError as exc:
            boundary.emit({"ok": False, "error": "bad_args", "detail": str(exc)}, False)
            return boundary.BAD_ARGS
        text = (units.launchd_plist(units.CLIENT) if fmt == "launchd"
                else units.unit_text(units.CLIENT))
        print(text, end="")
        return 0
    return boundary.guarded(lambda: dispatch(ns), ns.json)


def dispatch(ns: argparse.Namespace, transport: Transport | None = None) -> dict[str, Any]:
    if ns.sub == "unit":
        from .. import CONTRACT

        try:
            fmt = units.resolve_unit_format(getattr(ns, "format", None),
                                            launchd=getattr(ns, "launchd", False))
        except ValueError as exc:
            return {"ok": False, "error": "bad_args", "detail": str(exc)}
        text = (units.launchd_plist(units.CLIENT) if fmt == "launchd"
                else units.unit_text(units.CLIENT))
        return {"ok": True, "contract": CONTRACT, "unit": text}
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
        leadcost.note("client push", [order.order_id], order.project)
        return push(Path(ns.file), t, state)
    if ns.sub == "answer":
        text = read_text_arg(ns.text, ns.text_file)
        if text is None:
            return {"ok": False, "error": "bad_args",
                    "detail": "answer needs <text> or --text-file"}
        try:  # a read-only look (no write back); a sighting never fails the verb
            q = state.peek()["questions"].get(ns.question_id) or {}
        except Exception:  # noqa: BLE001
            q = {}
        leadcost.note("client answer", [q.get("order_id")], ns.project or q.get("project"))
        return answer(ns.question_id, text, t, state, cfg, project=ns.project)
    if ns.sub == "inbox":
        leadcost.note("client inbox", [ns.order], ns.project)
        return inbox(state, cfg, project=ns.project, order_id=ns.order)
    return run_loop(cfg, ns.once, transport)


__all__ = ["InProcessTransport", "main"]

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
