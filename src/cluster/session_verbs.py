"""The session verbs (design 2.2): what lead, worker, integrator and reviewer sessions call

Every call is authenticated from its hook record (`identity.authenticate`): never from an
argument or the environment. Then the caller's role must be one `ROLE_VERBS` allows; this is
the second layer behind the hook's own role table (`guards.ROLE_VERBS`). A state-changing verb
runs as one keyed command (`idempotency.run`, key: the tool call's `tool_use_id`, issuer: the
session) in one write transaction, so its effect and its `commands` row commit together and a
refusal is stored too. Reads (`wait`, `inbox`) store no command.

| Verb | Roles | Effect |
|---|---|---|
| `task new --title --brief [--depends-on t-..] [--model] [--effort]` | lead | task `pending` |
| `task send <task_id> <text>` | lead | message to that task's live session |
| `task cancel <task_id>` | lead | task `cancelled`, its questions withdrawn |
| `edge add <from_task> <to_task>` | lead | declared edge; a cycle is refused |
| `edge drop <edge_id> --reason` | lead | observed edge `dropped` (`lead_override`) |
| `complete --summary` | lead | order `running -> finishing` when every task is terminal |
| `claim` / `answer` / `escalate <qid>` | lead (`answer`: also the client) | question moves |
| `ask <text> [--blocking]` | lead, worker, integrator | question to the parent; caller parks |
| `send <lead or task/session id> <text>` | lead, worker, integrator (and the client) | message |
| `inbox` | lead, worker, integrator | own messages |
| `wait [--timeout N]` | lead, worker, integrator | blocks, prints a digest |
| `delivered --pr <n>` | worker, integrator | PR checked, task `in_queue` |
| `review <n> --pass/--fail --notes` | reviewer (the assigned one) | verdict on `prs` |
| `learning <text>` | all | `learning` event |
"""

import argparse
import contextlib
import io
import json
import os
import sqlite3
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any, NoReturn

from . import (
    CONTRACT,
    boundary,
    client_commands,
    db,
    delivery,
    events,
    idempotency,
    identity,
    lead_verbs,
    mailbox,
    questions,
    waitverb,
)
from .errors import VerbError
from .identity import Caller

SESSION_ROLES = ("lead", "worker", "integrator")
ROLE_VERBS: dict[str, tuple[str, ...]] = {
    "task": ("lead",), "edge": ("lead",), "complete": ("lead",), "claim": ("lead",),
    "answer": ("lead",), "escalate": ("lead",),
    "ask": SESSION_ROLES, "send": SESSION_ROLES, "inbox": SESSION_ROLES, "wait": SESSION_ROLES,
    "delivered": ("worker", "integrator"), "review": ("reviewer",),
    "learning": ("lead", "worker", "integrator", "reviewer"),
}
MAX_LEARNING = 2000


class ArgsError(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise ArgsError(message)


def authenticate(conn: sqlite3.Connection, verb: str, argv: Sequence[str],
                 env: Mapping[str, str], *, client_ok: bool = False,
                 now: float | None = None) -> Caller:
    caller = identity.authenticate(conn, verb, argv, env, client_ok=client_ok, now=now)
    if not caller.is_client:
        identity.require_role(conn, caller, verb, ROLE_VERBS[verb], now)
    return caller


def apply(conn: sqlite3.Connection, caller: Caller, verb: str, args: dict[str, Any],
          fn: Callable[[], dict[str, Any]], now: float) -> dict[str, Any]:
    """One state-changing session verb: `fn` inside one write, keyed by the tool call"""
    assert caller.tool_use_id and caller.session_id
    return idempotency.run(conn, command_id=caller.tool_use_id, verb=verb, mode="S", args=args,
                           order_id=caller.order_id, apply=fn, issuer=caller.session_id,
                           now=now)


def _ids(values: list[str] | None) -> list[str]:
    return [x.strip() for v in values or [] for x in v.split(",") if x.strip()]


def _positive(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from None
    if not 1 <= n <= 2**31 - 1:
        raise argparse.ArgumentTypeError(f"{value} is out of range")
    return n


def _seconds(value: str) -> float:
    try:
        n = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from None
    if not 0 < n <= 7 * 24 * 3600:
        raise argparse.ArgumentTypeError(f"{value} is outside 0..604800 seconds")
    return n


def _parser(verb: str) -> Parser:
    p = Parser(prog=f"cluster {verb}")
    p.add_argument("--json", action="store_true")
    if verb == "task":
        sub = p.add_subparsers(dest="sub", required=True, parser_class=Parser)
        new = sub.add_parser("new")
        new.add_argument("--json", action="store_true")
        new.add_argument("--title", required=True)
        new.add_argument("--brief", required=True)
        new.add_argument("--depends-on", action="append")
        new.add_argument("--model")
        new.add_argument("--effort")
        send = sub.add_parser("send")
        send.add_argument("--json", action="store_true")
        send.add_argument("task_id")
        send.add_argument("text")
        cancel = sub.add_parser("cancel")
        cancel.add_argument("--json", action="store_true")
        cancel.add_argument("task_id")
    elif verb == "edge":
        sub = p.add_subparsers(dest="sub", required=True, parser_class=Parser)
        add = sub.add_parser("add")
        add.add_argument("--json", action="store_true")
        add.add_argument("from_task")
        add.add_argument("to_task")
        drop = sub.add_parser("drop")
        drop.add_argument("--json", action="store_true")
        drop.add_argument("edge_id")
        drop.add_argument("--reason", required=True)
    elif verb == "complete":
        p.add_argument("--summary", required=True)
    elif verb in ("claim", "escalate"):
        p.add_argument("question_id")
    elif verb == "answer":
        p.add_argument("question_id")
        p.add_argument("text")
        p.add_argument("--command-id")
    elif verb == "ask":
        p.add_argument("text")
        p.add_argument("--blocking", action="store_true",
                       help="accepted for clarity: every ask parks the caller (2.2)")
    elif verb == "wait":
        p.add_argument("--timeout", type=_seconds)
    elif verb == "delivered":
        p.add_argument("--pr", type=_positive, required=True)
    elif verb == "review":
        p.add_argument("pr", type=_positive)
        g = p.add_mutually_exclusive_group(required=True)
        g.add_argument("--pass", dest="verdict", action="store_const", const="pass")
        g.add_argument("--fail", dest="verdict", action="store_const", const="fail")
        p.add_argument("--notes", required=True)
    elif verb == "learning":
        p.add_argument("text")
    return p


def _learning(conn: sqlite3.Connection, caller: Caller, text: str,
              now: float) -> dict[str, Any]:
    text = text.strip()
    if not text:
        raise VerbError("bad_args", detail="the learning is empty")
    assert caller.order_id
    events.append_for_order(conn, "learning", caller.order_id, ts=now,
                            session_id=caller.session_id, text=text[:MAX_LEARNING])
    return {"ok": True, "contract": CONTRACT}


def _effect(conn: sqlite3.Connection, caller: Caller, verb: str, ns: argparse.Namespace,
            now: float) -> tuple[str, dict[str, Any], Callable[[], dict[str, Any]]]:
    """The command name, its stored arguments and its effect"""
    c = caller
    if verb == "task":
        if ns.sub == "new":
            deps = _ids(ns.depends_on)
            args = {"title": ns.title, "brief": ns.brief, "depends_on": deps,
                    "model": ns.model, "effort": ns.effort}
            return "task new", args, lambda: lead_verbs.task_new(
                conn, c, title=ns.title, brief=ns.brief, depends_on=deps, model=ns.model,
                effort=ns.effort, now=now)
        if ns.sub == "send":
            return "task send", {"task_id": ns.task_id, "text": ns.text}, \
                lambda: lead_verbs.task_send(conn, c, ns.task_id, ns.text, now)
        return "task cancel", {"task_id": ns.task_id}, \
            lambda: lead_verbs.task_cancel(conn, c, ns.task_id, now)
    if verb == "edge":
        if ns.sub == "add":
            return "edge add", {"from": ns.from_task, "to": ns.to_task}, \
                lambda: lead_verbs.edge_add(conn, c, ns.from_task, ns.to_task, now)
        return "edge drop", {"edge_id": ns.edge_id, "reason": ns.reason}, \
            lambda: lead_verbs.edge_drop(conn, c, ns.edge_id, ns.reason, now)
    if verb == "complete":
        return "complete", {"summary": ns.summary}, \
            lambda: lead_verbs.complete(conn, c, ns.summary, now)
    if verb == "claim":
        return "claim", {"question_id": ns.question_id}, \
            lambda: questions.claim(conn, c, ns.question_id, now)
    if verb == "escalate":
        return "escalate", {"question_id": ns.question_id}, \
            lambda: questions.escalate(conn, c, ns.question_id, now)
    if verb == "answer":
        return "answer", {"question_id": ns.question_id, "text": ns.text}, \
            lambda: questions.apply_answer(conn, ns.question_id, ns.text, c.name, now)
    if verb == "ask":
        return "ask", {"text": ns.text}, lambda: questions.ask(conn, c, ns.text, now)
    if verb == "review":
        return "review", {"pr": ns.pr, "verdict": ns.verdict, "notes": ns.notes}, \
            lambda: delivery.review(conn, c, ns.pr, ns.verdict, ns.notes, now)
    if verb == "learning":
        return "learning", {"text": ns.text}, lambda: _learning(conn, c, ns.text, now)
    raise AssertionError(verb)


def execute(verb: str, argv: list[str], env: Mapping[str, str]) -> dict[str, Any]:
    """Authenticate, check the role, apply; returns the verb's one object (raises VerbError)"""
    try:
        ns = _parser(verb).parse_args(argv)
    except ArgsError as exc:
        raise VerbError("bad_args", detail=str(exc)) from None
    conn = db.connect()
    try:
        now = db.now()
        client_ok = verb == "answer"
        caller = authenticate(conn, verb, argv, env, client_ok=client_ok, now=now)
        if caller.is_client:
            if not ns.command_id:
                raise VerbError("bad_args", detail="the client's answer needs --command-id")
            return client_commands.answer(conn, ns.question_id, ns.text, ns.command_id, now)
        if verb == "wait":
            conn.close()
            assert caller.session_id
            return waitverb.wait(caller.session_id, ns.timeout)
        if verb == "inbox":
            with db.write(conn):
                return mailbox.inbox(conn, caller, now)
        if verb == "delivered":
            with db.read(conn):
                target = delivery.delivery_target(conn, caller)
            view = delivery.gh_pr_view(target["repo"], ns.pr)
            delivery.check_pr(view, ns.pr, target)
            return apply(conn, caller, "delivered", {"pr": ns.pr},
                         lambda: delivery.delivered(conn, caller, ns.pr, view, target, now),
                         now)
        name, args, fn = _effect(conn, caller, verb, ns, now)
        return apply(conn, caller, name, args, fn, now)
    finally:
        conn.close()


def run(verb: str, argv: list[str], env: Mapping[str, str] | None = None) -> int:
    """`cluster <session verb>`; exit codes as `boundary`. `wait` prints its digest as plain
    lines unless `--json`"""
    environ = os.environ if env is None else env
    as_json = "--json" in argv
    if verb == "wait" and not as_json:
        result = _outcome(lambda: execute(verb, argv, environ))
        if result.get("ok"):
            print(result["digest"])
        elif result.get("error") == "timed_out":
            print("timed out: nothing for you; start cluster wait again")
        else:
            boundary.emit(result, False)
        sys.stdout.flush()
        return boundary.code_for(result)
    return boundary.guarded(lambda: execute(verb, argv, environ), as_json)


def _outcome(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """`boundary.guarded` without the printing: the one object a verb body ends with"""
    captured: dict[str, Any] = {}

    def body() -> dict[str, Any]:
        captured.update(fn())
        return captured

    with contextlib.redirect_stdout(io.StringIO()) as out:
        boundary.guarded(body, True)
    if captured:
        return captured
    return json.loads(out.getvalue())


def answer_verb(verb: str, argv: list[str]) -> int:
    """`cluster answer`: a lead's (by its verb record) or the client's; one answer path"""
    return run(verb, argv)


def inbox_verb(verb: str, argv: list[str]) -> int:
    """`cluster inbox` from a session (by its verb record); without one, the client's inbox
    (step 13) when it exists"""
    if identity.in_session(os.environ):
        return run(verb, argv)
    from importlib import import_module
    from importlib.util import find_spec

    from .cli import Handler

    if find_spec("cluster.inbox") is not None:
        handler: Handler | None = getattr(import_module("cluster.inbox"), "inbox_verb", None)
        if handler is not None:
            return handler(verb, argv)
    print("cluster inbox: not implemented for the client (build step 13)", file=sys.stderr)
    return 1
