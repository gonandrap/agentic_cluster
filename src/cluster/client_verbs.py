# cluster hook protocol 1
"""Argument parsing and output for the client verbs this step implements (design 2.1)

Each verb prints one object, `{ok, ...}` or `{ok: false, error, ...}`, carrying `"contract": 1`;
with `--json` on one line, otherwise indented. Exit codes: `boundary`.
"""

import argparse
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

from . import CONTRACT, boundary, client_commands, db, events, ordercost, orders, report, status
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


INT64_MAX = 2**63 - 1
#: Bytes a `--text-file` may hold (as a brief file)
MAX_TEXT_FILE = orders.MAX_BRIEF_BYTES


def read_text_arg(text: str | None, text_file: str | None) -> str | None:
    """The text of `--text` or `--text-file <path>` (`-`: standard input), not both; read now,
    UTF-8, at most 64 KiB. None when neither is given"""
    if text is not None and text_file is not None:
        raise VerbError("bad_args", detail="give --text or --text-file, not both")
    if text_file is None:
        return text
    try:  # at most one byte past the limit is read, whatever the source holds
        if text_file == "-":
            data = sys.stdin.buffer.read(MAX_TEXT_FILE + 1)
        else:
            with Path(text_file).expanduser().open("rb") as f:
                data = f.read(MAX_TEXT_FILE + 1)
    except OSError as exc:
        raise VerbError("bad_args", detail=f"text file: {exc.strerror}") from exc
    if len(data) > MAX_TEXT_FILE:
        raise VerbError("bad_args", detail="text file exceeds 64 KiB")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VerbError("bad_args", detail="text file is not UTF-8") from exc


def _int(lo: int, hi: int) -> Callable[[str], int]:
    """An integer argument in [lo, hi]; anything else is `bad_args`, never an overflow"""

    def parse(value: str) -> int:
        try:
            n = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError(f"not a number: {value!r}") from None
        if not lo <= n <= hi:
            raise argparse.ArgumentTypeError(f"{value} is outside {lo}..{hi}")
        return n

    return parse


def _push(conn: sqlite3.Connection, a: argparse.Namespace) -> dict[str, Any]:
    args = orders.normalise(
        order_id=a.order_id, project=a.project, repo=a.repo,
        default_branch=a.default_branch, title=a.title,
        brief=orders.read_brief(a.brief), kind=a.kind, pr=a.pr, depends_on=a.depends_on,
        model=a.model, effort=a.effort, ci_checks=a.ci_check, test_cmd=a.test_cmd,
        ci_timeout_min=a.ci_timeout, bundle=a.bundle, vendor=a.vendor,
        role_models=_per_role("--role-model", a.role_model),
        role_efforts=_per_role("--role-effort", a.role_effort),
        role_subclusters=_per_role_bool("--role-subcluster", a.role_subcluster),
        validation_contract=a.validation_contract, local_tests=a.local_tests)
    return orders.push(conn, args)


def _role_value(value: str) -> tuple[str, str]:
    """`--role-model` / `--role-effort`: `<role>=<value>`, both sides non-empty"""
    role, sep, item = value.partition("=")
    if not sep or not role.strip() or not item.strip():
        raise argparse.ArgumentTypeError(f"not <role>=<value>: {value!r}")
    return role.strip(), item.strip()


def _role_bool(value: str) -> tuple[str, bool]:
    """`--role-subcluster`: `<role>=true|false` (lowercase true/false only)"""
    role, sep, item = value.partition("=")
    role, item = role.strip(), item.strip()
    if not sep or not role or item not in ("true", "false"):
        raise argparse.ArgumentTypeError(f"not <role>=true|false: {value!r}")
    return role, item == "true"


def _per_role(flag: str, pairs: list[tuple[str, str]] | None) -> dict[str, str]:
    """The repeated `<role>=<value>` of `flag` as a mapping; a role given twice is `bad_args`
    (the role names themselves are checked at push, `orders._invalid`)"""
    out: dict[str, str] = {}
    for role, value in pairs or []:
        if role in out:
            raise VerbError("bad_args", detail=f"{flag}: role {role!r} given twice")
        out[role] = value
    return out


def _per_role_bool(flag: str, pairs: list[tuple[str, bool]] | None) -> dict[str, bool]:
    """The repeated `<role>=true|false` of `flag` as a mapping; a role given twice is `bad_args`"""
    out: dict[str, bool] = {}
    for role, value in pairs or []:
        if role in out:
            raise VerbError("bad_args", detail=f"{flag}: role {role!r} given twice")
        out[role] = value
    return out


def _push_parser() -> Parser:
    p = _parser("push", "push an order; it lands held")
    p.add_argument("--order-id", required=True, help="the client's id; push's idempotency key")
    p.add_argument("--project", required=True)
    p.add_argument("--repo", required=True, help="owner/name")
    p.add_argument("--default-branch", required=True,
                   help="the repository's default branch; no cluster branch may contain it")
    p.add_argument("--title", required=True)
    p.add_argument("--brief", required=True, help="text, or @file (read now, <= 64 KiB)")
    p.add_argument("--kind", default="work", choices=orders.KINDS)
    p.add_argument("--pr", type=_int(1, 2**31 - 1))
    p.add_argument("--depends-on", action="append", help="order_id[,order_id...]")
    p.add_argument("--model")
    p.add_argument("--effort")
    p.add_argument("--role-model", action="append", type=_role_value,
                   help="<role>=<model>: this role's model, over --model; repeatable")
    p.add_argument("--role-effort", action="append", type=_role_value,
                   help="<role>=<effort>: this role's effort, over --effort; repeatable")
    p.add_argument("--role-subcluster", action="append", type=_role_bool,
                   help="<role>=true|false: allow subclusters for this role; repeatable")
    p.add_argument("--validation-contract",
                   help="validation contract (default outer_owns_review)")
    p.add_argument("--ci-check", action="append", help="a required check name; repeatable")
    p.add_argument("--test-cmd")
    p.add_argument("--local-tests", action="store_true",
                   help="run --test-cmd on the supervisor's machine (needs --test-cmd)")
    p.add_argument("--ci-timeout", type=_int(1, 7 * 24 * 60), help="minutes, default 45")
    p.add_argument("--bundle", help="name@version")
    p.add_argument("--vendor", help="the CLI every session runs on (default claude)")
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
    p.add_argument("--project", help="refuse (wrong_project) a question of another project")
    return p, lambda conn, a: client_commands.answer(conn, a.question_id, a.text, a.command_id,
                                                     project=a.project)


def _feedback() -> tuple[Parser, Handler]:
    p = _with_command_id(_parser(
        "feedback", "relay review, merged or closed on the main PR; review feedback while a"
        " round runs (or is paused) is mailed to the lead as additional guidance"))
    p.add_argument("order_id")
    p.add_argument("--kind", required=True, choices=client_commands.FEEDBACK_KINDS)
    p.add_argument("--text")
    p.add_argument("--text-file", help="read the text from this file (`-`: standard input)")
    return p, lambda conn, a: client_commands.feedback(
        conn, a.order_id, a.kind, read_text_arg(a.text, a.text_file), a.command_id)


def _sync() -> tuple[Parser, Handler]:
    p = _with_command_id(_parser("sync", "merge current main into the cluster branch"))
    p.add_argument("order_id", nargs="?")
    p.add_argument("--project")
    return p, lambda conn, a: client_commands.sync(conn, a.order_id, a.project, a.command_id)


def _status() -> tuple[Parser, Handler]:
    p = _parser("status", "projects, live counts, clusters, edges; a paused order's `pause`"
                " (reason, since, who lifts it), a held order's `held_why`")
    p.add_argument("--project")
    p.add_argument("--order")
    return p, lambda conn, a: status.status(conn, a.project, a.order)


def _events() -> tuple[Parser, Handler]:
    p = _parser("events", "events after a cursor, in id order; --tail N: the last N, and the"
                " cursor to continue from")
    start = p.add_mutually_exclusive_group(required=True)
    start.add_argument("--after", type=_int(0, INT64_MAX),
                       help="the last event id you handled")
    start.add_argument("--tail", type=_int(1, events.MAX_LIMIT),
                       help=f"the last N matching events (at most {events.MAX_LIMIT}), oldest"
                       " first; next_after is the newest event id, to continue with --after")
    p.add_argument("--limit", type=_int(1, events.MAX_LIMIT),
                   help=f"default 100, at most {events.MAX_LIMIT} (with --after only; --tail N"
                   " is its own count)")
    p.add_argument("--project", help="only this project's events")
    p.add_argument("--order", help="only this order's events")

    def run(conn: sqlite3.Connection, a: argparse.Namespace) -> dict[str, Any]:
        if a.tail is not None and a.limit is not None:
            raise VerbError("bad_args", detail="--tail N is the count: give --tail or --limit,"
                            " not both")
        if a.tail is not None:
            return {"ok": True, "contract": CONTRACT,
                    **events.tail(conn, a.tail, a.project, a.order)}
        return {"ok": True, "contract": CONTRACT,
                **events.read_after(conn, a.after, a.limit or 100, a.project, a.order)}

    return p, run


def _report() -> tuple[Parser, Handler]:
    p = _parser("report", "review-efficiency telemetry of one order: per PR and per round")
    p.epilog = report.HELP
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--order", help="one order's telemetry (and its `cost`)")
    which.add_argument("--orders", action="store_true",
                       help="every order pushed in [--since, --until): its cost, and the"
                       " reconciliation of every call read")
    p.add_argument("--since", help="with --orders: an ISO date or time (UTC when no zone) or"
                   " a duration back from now (30m, 12h, 7d, 2w)")
    p.add_argument("--until", help="with --orders: as --since (excluded); default: now")
    p.add_argument("--project", help="with --orders: only this project's orders")

    def run(conn: sqlite3.Connection, a: argparse.Namespace) -> dict[str, Any]:
        if a.orders:
            if not a.since:
                raise VerbError("bad_args", detail="--orders needs --since")
            return ordercost.listing(conn, a.since, a.until, a.project)
        if a.since or a.until or a.project:
            raise VerbError("bad_args", detail="--since, --until and --project go with"
                            " --orders")
        return report.report(conn, a.order)

    return p, run


def _render_report(r: dict[str, Any]) -> str:
    return report.render_orders(r) if "orders" in r else report.render(r)


#: Verbs with a human-readable form when `--json` is not given
TEXT: dict[str, Callable[[dict[str, Any]], str]] = {"report": _render_report}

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
    "report": _report,
}


def run(verb: str, argv: list[str]) -> int:
    """Parse, run and print one client verb; exit codes as `boundary`"""
    parser, handler = VERBS[verb]()
    as_json = "--json" in argv
    try:
        ns = parser.parse_args(argv)
    except ArgsError as exc:
        boundary.emit({"ok": False, "error": "bad_args", "detail": str(exc)}, as_json)
        return boundary.BAD_ARGS
    except SystemExit as exc:  # --help
        return int(exc.code or 0)

    def body() -> dict[str, Any]:
        conn = db.connect()
        try:
            return handler(conn, ns)
        finally:
            conn.close()

    _note_lead(verb, ns)
    return boundary.guarded(body, ns.json, TEXT.get(verb))


def _note_lead(verb: str, ns: argparse.Namespace) -> None:
    """A client verb naming an order or a project, run by a Claude session outside the
    cluster (the client-side project lead): a sighting for its usage (`leadcost.note`;
    nothing from a plain shell, a cluster session or the client loop; never raises)"""
    try:
        from .thin_client import leadcost

        order = getattr(ns, "order_id", None) or getattr(ns, "order", None)
        leadcost.note(verb, [order], getattr(ns, "project", None))
    except Exception:  # noqa: BLE001, S110 - a sighting never fails a verb
        pass

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
