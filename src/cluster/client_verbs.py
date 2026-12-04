"""Argument parsing and output for the client verbs this step implements (design 2.1)

Each verb prints one object, `{ok, ...}` or `{ok: false, error, ...}`, carrying `"contract": 1`;
with `--json` on one line, otherwise indented.
"""

import argparse
import json
import sqlite3
from collections.abc import Callable
from typing import Any, NoReturn

from . import CONTRACT, client_commands, db, events, orders, status
from .errors import VerbError

Handler = Callable[[sqlite3.Connection, argparse.Namespace], dict[str, Any]]


class ArgsError(Exception):
    pass


class Parser(argparse.ArgumentParser):
    """argparse that reports bad arguments as `bad_args` instead of exiting"""

    def error(self, message: str) -> NoReturn:
        raise ArgsError(message)


def _parser(verb: str, help_: str) -> Parser:
    p = Parser(prog=f"cluster {verb}", description=help_)
    p.add_argument("--json", action="store_true", help="print one JSON object on one line")
    return p


def _with_command_id(p: Parser) -> Parser:
    p.add_argument("--command-id", required=True, help="idempotency key for this command")
    return p


def _int(value: str) -> int:
    try:
        return int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from None


def _push(conn: sqlite3.Connection, a: argparse.Namespace) -> dict[str, Any]:
    args = orders.normalise(
        order_id=a.order_id, project=a.project, repo=a.repo, title=a.title,
        brief=orders.read_brief(a.brief), kind=a.kind, pr=a.pr, depends_on=a.depends_on,
        model=a.model, effort=a.effort, ci_checks=a.ci_check, test_cmd=a.test_cmd,
        ci_timeout_min=a.ci_timeout, bundle=a.bundle)
    return orders.push(conn, args)


def _push_parser() -> Parser:
    p = _parser("push", "push an order; it lands held")
    p.add_argument("--order-id", required=True, help="the client's id; push's idempotency key")
    p.add_argument("--project", required=True)
    p.add_argument("--repo", required=True, help="owner/name")
    p.add_argument("--title", required=True)
    p.add_argument("--brief", required=True, help="text, or @file (read now, <= 64 KiB)")
    p.add_argument("--kind", default="work", choices=orders.KINDS)
    p.add_argument("--pr", type=_int)
    p.add_argument("--depends-on", action="append", help="order_id[,order_id...]")
    p.add_argument("--model")
    p.add_argument("--effort")
    p.add_argument("--ci-check", action="append", help="a required check name; repeatable")
    p.add_argument("--test-cmd")
    p.add_argument("--ci-timeout", type=_int, help="minutes, default 45")
    p.add_argument("--bundle", help="name@version")
    return p


def _order_verb(verb: str, help_: str) -> tuple[Parser, Handler]:
    p = _with_command_id(_parser(verb, help_))
    p.add_argument("order_id")

    def run(conn: sqlite3.Connection, a: argparse.Namespace) -> dict[str, Any]:
        return client_commands.record(conn, verb, a.command_id, {"order_id": a.order_id})

    return p, run


def _release() -> tuple[Parser, Handler]:
    p = _with_command_id(_parser("release", "held to starting"))
    p.add_argument("order_id")
    return p, lambda conn, a: orders.release(conn, a.order_id, a.command_id)


def _answer() -> tuple[Parser, Handler]:
    p = _with_command_id(_parser("answer", "answer a question owned by client"))
    p.add_argument("question_id")
    p.add_argument("text")
    return p, lambda conn, a: client_commands.answer(conn, a.question_id, a.text, a.command_id)


def _feedback() -> tuple[Parser, Handler]:
    p = _with_command_id(_parser("feedback", "relay review, merged or closed on the main PR"))
    p.add_argument("order_id")
    p.add_argument("--kind", required=True, choices=client_commands.FEEDBACK_KINDS)
    p.add_argument("--text")
    return p, lambda conn, a: client_commands.feedback(conn, a.order_id, a.kind, a.text,
                                                       a.command_id)


def _sync() -> tuple[Parser, Handler]:
    p = _with_command_id(_parser("sync", "merge current main into the cluster branch"))
    p.add_argument("order_id", nargs="?")
    p.add_argument("--project")
    return p, lambda conn, a: client_commands.sync(conn, a.order_id, a.project, a.command_id)


def _status() -> tuple[Parser, Handler]:
    p = _parser("status", "projects, live counts, clusters, edges")
    p.add_argument("--project")
    p.add_argument("--order")
    return p, lambda conn, a: status.status(conn, a.project, a.order)


def _events() -> tuple[Parser, Handler]:
    p = _parser("events", "events after a cursor, in id order")
    p.add_argument("--after", required=True, type=int, help="the last event id you handled")
    p.add_argument("--limit", type=int, default=100, help=f"at most {events.MAX_LIMIT}")

    def run(conn: sqlite3.Connection, a: argparse.Namespace) -> dict[str, Any]:
        if a.after < 0 or a.limit < 1:
            raise VerbError("bad_args", detail="--after >= 0 and --limit >= 1")
        return {"ok": True, "contract": CONTRACT, **events.read_after(conn, a.after, a.limit)}

    return p, run


VERBS: dict[str, Callable[[], tuple[Parser, Handler]]] = {
    "push": lambda: (_push_parser(), _push),
    "release": _release,
    "answer": _answer,
    "feedback": _feedback,
    "cancel": lambda: _order_verb("cancel", "cancel an order"),
    "pause": lambda: _order_verb("pause", "pause a running order"),
    "resume": lambda: _order_verb("resume", "resume a paused order"),
    "sync": _sync,
    "status": _status,
    "events": _events,
}


def emit(result: dict[str, Any], as_json: bool) -> None:
    result = {**result, "contract": CONTRACT}
    print(json.dumps(result, sort_keys=True) if as_json else json.dumps(result, indent=2,
                                                                        sort_keys=True))


def run(verb: str, argv: list[str]) -> int:
    """Parse, run and print one client verb; exit 0 when ok, 1 when refused, 2 on bad args"""
    parser, handler = VERBS[verb]()
    as_json = "--json" in argv
    try:
        ns = parser.parse_args(argv)
    except ArgsError as exc:
        emit({"ok": False, "error": "bad_args", "detail": str(exc)}, as_json)
        return 2
    except SystemExit as exc:  # --help
        return int(exc.code or 0)
    try:
        conn = db.connect()
        try:
            result = handler(conn, ns)
        finally:
            conn.close()
    except VerbError as exc:
        emit(exc.payload(), ns.json)
        return 1
    except sqlite3.OperationalError as exc:
        if "locked" not in str(exc) and "busy" not in str(exc):
            raise
        emit({"ok": False, "error": "busy", "detail": str(exc)}, ns.json)
        return 1
    emit(result, ns.json)
    return 0 if result.get("ok") else 1
