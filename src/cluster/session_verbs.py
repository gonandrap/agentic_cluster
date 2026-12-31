# cluster hook protocol 1
"""The session verbs (design 2.2): what lead, worker, integrator and reviewer sessions call

Every call is authenticated from its hook record (`identity.authenticate`): never from an
argument or the environment. Then the caller's role must be one the shared table
`roleverbs.VERB_ROLES` allows: the hook (`guards`) refuses by the same table first. A
state-changing verb runs as one keyed command (`idempotency.run`, key: the tool call's
`tool_use_id`, issuer: the session) in one write transaction, so its effect and its `commands`
row commit together and a refusal is stored too. Reads (`wait`, `inbox`, `question show`) store
no command; the asker's read of an answer and `inbox --id` are its delivery.

| Verb | Roles | Effect |
|---|---|---|
| `task new --title --brief [--depends-on t-..] [--model] [--effort]` | lead | task `pending` |
| `task send <task_id> <text>` | lead | message to that task's live session |
| `task cancel <task_id>` | lead | task `cancelled`, its questions withdrawn |
| `task reopen <task_id> --text/--text-file` | lead | merged task back to its own worker |
| `edge add <from_task> <to_task>` | lead | declared edge; a cycle is refused |
| `edge drop <edge_id> --reason` | lead | observed edge `dropped` (`lead_override`) |
| `complete --summary` | lead | order `running -> finishing` when every task is terminal |
| `claim` / `answer` / `escalate <qid>` | lead (`answer`: also the client) | question moves |
| `withdraw <qid>` | lead of its order, the client | question `withdrawn`; asker un-parks |
| `ask <text>` | lead, worker, integrator | question to the parent; caller parks |
| `question show <qid>` | lead, worker, integrator | whole text; the asker's read delivers |
| `send <lead or task/session id> <text>` | lead, worker, integrator (and the client) | message |
| `inbox [--id N]` | lead, worker, integrator | own messages; `--id`: one whole, delivered |
| `wait [--timeout N]` | lead, worker, integrator | blocks, prints a digest (one wait per session) |
| `delivered --pr <n>` | worker, integrator | PR checked, task `in_queue` |
| `review <n> --pass/--fail --notes [--findings N]` | reviewer (assigned) | verdict, `reviewed` |
| `judge <id> --scores-file/--scores-json` | reviewer (assigned) | `experiment_judged` |
| `learning <text>` | all | `learning` event |
| `draft <part>` / `--show` / `--clear` | all | one part added to the caller's own draft |

A long text goes in parts: `draft <part>` several times, then the verb with `--draft` in place
of its text (`complete`, `task new`, `task send`, `task reopen`, `send`, `ask`, `answer`,
`review`). The verb stores the joined text as its inline form does, and empties the draft when
it is applied (`drafts`).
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
    drafts,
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
from .roleverbs import VERB_ROLES

#: Verbs with a client form: no verb record and no session environment is the client
CLIENT_FORMS = ("answer", "withdraw")
MAX_LEARNING = 2000
DRAFT_HELP = "take the text from your draft (cluster draft '<part>')"
NO_CLIENT_DRAFT = "only a session has a draft: give the text"
#: The argument `--draft` fills, as parsed and as stored; every other verb's is `text`
DRAFT_FIELDS = {"complete": "summary", "review": "notes", "task new": "brief"}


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
        identity.require_role(conn, caller, verb, VERB_ROLES[verb], now)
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


def _count(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from None
    if not 0 <= n <= 2**31 - 1:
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


def drafted(argv: Sequence[str]) -> bool:
    """The call names `--draft`: `text_argument` then asks for no text"""
    return "--draft" in (argv[:argv.index("--")] if "--" in argv else argv)


def text_argument(p: argparse.ArgumentParser, draft: bool) -> None:
    """A verb's positional text, or `--draft` in its place. The text is optional only in a
    call that names `--draft`: an optional positional takes nothing, and the text is then
    refused, where an option stands before it (`answer <qid> --project p <text>`)"""
    if draft:
        p.add_argument("text", nargs="?")
    else:
        p.add_argument("text")
    p.add_argument("--draft", action="store_true", help=DRAFT_HELP)


def check_text(ns: argparse.Namespace) -> None:
    """Not both a text and `--draft` (`text_argument`)"""
    if getattr(ns, "draft", False) and getattr(ns, "text", None) is not None:
        raise ArgsError("give the text or --draft, not both")


def _text_option(p: argparse.ArgumentParser, *names: str) -> None:
    """A verb's text option (`--summary`, ...), or `--draft` in its place: exactly one"""
    g = p.add_mutually_exclusive_group(required=True)
    for name in names:
        g.add_argument(name, help="read the text from this file" if name.endswith("-file")
                       else None)
    g.add_argument("--draft", action="store_true", help=DRAFT_HELP)


def _draft_argv(argv: list[str]) -> list[str]:
    """A part is any text, a Markdown list (`- one`) or `-h ...` included: an argument that
    starts with a dash and holds white space is never an option, so it goes behind `--`"""
    if "--" in argv:
        return argv
    texts = [a for a in argv if a.startswith("-") and any(c.isspace() for c in a)]
    return [*(a for a in argv if a not in texts), "--", *texts] if texts else argv


def _parser(verb: str, draft: bool = False) -> Parser:
    """`draft`: the call names `--draft` (`text_argument`)"""
    p = Parser(prog=f"cluster {verb}")
    p.add_argument("--json", action="store_true")
    if verb == "task":
        sub = p.add_subparsers(dest="sub", required=True, parser_class=Parser)
        new = sub.add_parser("new")
        new.add_argument("--json", action="store_true")
        new.add_argument("--title", required=True)
        _text_option(new, "--brief")
        new.add_argument("--depends-on", action="append")
        new.add_argument("--model")
        new.add_argument("--effort")
        send = sub.add_parser("send")
        send.add_argument("--json", action="store_true")
        send.add_argument("task_id")
        text_argument(send, draft)
        cancel = sub.add_parser("cancel")
        cancel.add_argument("--json", action="store_true")
        cancel.add_argument("task_id")
        reopen = sub.add_parser("reopen")
        reopen.add_argument("--json", action="store_true")
        reopen.add_argument("task_id")
        _text_option(reopen, "--text", "--text-file")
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
        _text_option(p, "--summary")
        p.add_argument("--feedback-handled",
                       help="one line per client feedback this round: what was done")
    elif verb in ("claim", "escalate"):
        p.add_argument("question_id")
    elif verb == "withdraw":
        p.add_argument("question_id")
        p.add_argument("--command-id")
    elif verb == "question":
        sub = p.add_subparsers(dest="sub", required=True, parser_class=Parser)
        show = sub.add_parser("show")
        show.add_argument("--json", action="store_true")
        show.add_argument("question_id")
    elif verb == "inbox":
        p.add_argument("--id", dest="message_id", type=_positive)
    elif verb == "answer":
        p.add_argument("question_id")
        text_argument(p, draft)
        p.add_argument("--command-id")
        p.add_argument("--project",
                       help="refuse (wrong_project) a question of another project's order")
    elif verb == "ask":
        text_argument(p, draft)
    elif verb == "wait":
        p.add_argument("--timeout", type=_seconds)
    elif verb == "delivered":
        p.add_argument("--pr", type=_positive, required=True)
    elif verb == "review":
        p.add_argument("pr", type=_positive)
        g = p.add_mutually_exclusive_group(required=True)
        g.add_argument("--pass", dest="verdict", action="store_const", const="pass")
        g.add_argument("--fail", dest="verdict", action="store_const", const="fail")
        _text_option(p, "--notes")
        p.add_argument("--findings", type=_count,
                       help="how many real defects the verdict names (0 on a clean pass)")
    elif verb == "judge":
        p.add_argument("judgement_id")
        g = p.add_mutually_exclusive_group(required=True)
        g.add_argument("--scores-file", help="read JSON judgement payload from this file")
        g.add_argument("--scores-json", help="inline JSON judgement payload")
    elif verb == "learning":
        p.add_argument("text")
    elif verb == "draft":
        g = p.add_mutually_exclusive_group(required=True)
        g.add_argument("text", nargs="?", help="one part, kept as it is; the parts are joined "
                                               "with one newline")
        g.add_argument("--show", action="store_true", help="print the draft and its length")
        g.add_argument("--clear", action="store_true", help="empty the draft")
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
            now: float, env: Mapping[str, str] | None = None
            ) -> tuple[str, dict[str, Any], Callable[[], dict[str, Any]]]:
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
        if ns.sub == "reopen":
            from .client_verbs import read_text_arg

            text = read_text_arg(ns.text, ns.text_file) or ""  # stored as its content
            return "task reopen", {"task_id": ns.task_id, "text": text}, \
                lambda: lead_verbs.task_reopen(conn, c, ns.task_id, text, now)
        return "task cancel", {"task_id": ns.task_id}, \
            lambda: lead_verbs.task_cancel(conn, c, ns.task_id, now)
    if verb == "edge":
        if ns.sub == "add":
            return "edge add", {"from": ns.from_task, "to": ns.to_task}, \
                lambda: lead_verbs.edge_add(conn, c, ns.from_task, ns.to_task, now)
        return "edge drop", {"edge_id": ns.edge_id, "reason": ns.reason}, \
            lambda: lead_verbs.edge_drop(conn, c, ns.edge_id, ns.reason, now)
    if verb == "complete":
        handled = ns.feedback_handled
        return "complete", {"summary": ns.summary,
                            **({"feedback_handled": handled} if handled else {})}, \
            lambda: lead_verbs.complete(conn, c, ns.summary, now, feedback_handled=handled)
    if verb == "claim":
        return "claim", {"question_id": ns.question_id}, \
            lambda: questions.claim(conn, c, ns.question_id, now)
    if verb == "escalate":
        return "escalate", {"question_id": ns.question_id}, \
            lambda: questions.escalate(conn, c, ns.question_id, now)
    if verb == "answer":
        return "answer", {"question_id": ns.question_id, "text": ns.text}, \
            lambda: questions.apply_answer(conn, ns.question_id, ns.text, c.name, now,
                                           order_id=c.order_id)
    if verb == "withdraw":
        return "withdraw", {"question_id": ns.question_id}, \
            lambda: questions.withdraw_by(conn, c, ns.question_id, now)
    if verb == "ask":
        return "ask", {"text": ns.text}, lambda: questions.ask(conn, c, ns.text, now)
    if verb == "review":
        args = {"pr": ns.pr, "verdict": ns.verdict, "notes": ns.notes,
                **({"findings": ns.findings} if ns.findings is not None else {})}
        return "review", args, \
            lambda: delivery.review(conn, c, ns.pr, ns.verdict, ns.notes, now,
                                    findings=ns.findings)
    if verb == "judge":
        from . import exp_judge

        policy = (
            exp_judge.resolve_scores_policy(conn, c, ns.judgement_id, env=env)
            if ns.scores_file is not None
            else None
        )
        payload = exp_judge.load_scores_payload(ns.scores_json, ns.scores_file, policy=policy)
        return "judge", {"judgement_id": ns.judgement_id, "payload": payload}, \
            lambda: exp_judge.submit_judgement(conn, c, ns.judgement_id, payload, now)
    if verb == "learning":
        return "learning", {"text": ns.text}, lambda: _learning(conn, c, ns.text, now)
    if verb == "draft":
        if ns.clear:
            return "draft", {"clear": True}, drafts.clear
        return "draft", {"text": ns.text}, lambda: drafts.append(conn, c, ns.text)
    raise AssertionError(verb)


def _client(conn: sqlite3.Connection, verb: str, ns: argparse.Namespace,
            now: float) -> dict[str, Any]:
    """The client form of `answer` / `withdraw` (mode S, keyed by `--command-id`)"""
    if not ns.command_id:
        raise VerbError("bad_args", detail=f"the client's {verb} needs --command-id")
    if verb == "answer":
        return client_commands.answer(conn, ns.question_id, ns.text, ns.command_id, now,
                                      project=ns.project)
    q = conn.execute("SELECT order_id FROM questions WHERE question_id = ?",
                     (ns.question_id,)).fetchone()
    return idempotency.run(
        conn, command_id=ns.command_id, verb="withdraw", mode="S",
        args={"question_id": ns.question_id}, order_id=q["order_id"] if q else None,
        apply=lambda: {**questions.withdraw_by(conn, identity.CLIENT_CALLER, ns.question_id,
                                               now), "command_id": ns.command_id}, now=now)


def _discard(verb: str, argv: list[str]) -> None:
    """A call refused before it authenticates leaves no record behind (`identity.discard`);
    without a store there is none, and none is created"""
    from . import home

    try:
        if not home.db_path().is_file():
            return
        conn = db.connect()
    except Exception:  # noqa: BLE001 - best effort: the refusal stands either way
        return
    try:
        identity.discard(conn, verb, argv)
    finally:
        conn.close()


def execute(verb: str, argv: list[str], env: Mapping[str, str],
            emit: waitverb.Emit | None = None) -> dict[str, Any]:
    """Authenticate, check the role, apply; returns the verb's one object (raises VerbError).
    `emit` prints a wait's digest before its marks commit"""
    try:
        ns = _parser(verb, drafted(argv)).parse_args(
            _draft_argv(argv) if verb == "draft" else argv)
        check_text(ns)
    except ArgsError as exc:
        _discard(verb, argv)
        raise VerbError("bad_args", detail=str(exc)) from None
    except SystemExit:  # `--help`: printed, nothing to run; its record goes too
        _discard(verb, argv)
        raise
    conn = db.connect()
    try:
        now = db.now()
        caller = authenticate(conn, verb, argv, env, client_ok=verb in CLIENT_FORMS, now=now)
        if caller.is_client:
            if getattr(ns, "draft", False):
                raise VerbError("bad_args", detail=NO_CLIENT_DRAFT)
            return _client(conn, verb, ns, now)
        if verb == "wait":
            conn.close()
            assert caller.session_id
            return waitverb.wait(caller.session_id, ns.timeout, emit=emit)
        if verb == "inbox":
            with db.write(conn):
                if ns.message_id is not None:
                    return mailbox.read_one(conn, caller, ns.message_id, now)
                return mailbox.inbox(conn, caller, now)
        if verb == "question":
            with db.write(conn):
                return questions.show(conn, caller, ns.question_id, now)
        if verb == "delivered":
            with db.read(conn):
                target = delivery.delivery_target(conn, caller)
            view = delivery.gh_pr_view(target["repo"], ns.pr)
            delivery.check_pr(view, ns.pr, target)
            return apply(conn, caller, "delivered", {"pr": ns.pr},
                         lambda: delivery.delivered(conn, caller, ns.pr, view, target, now),
                         now)
        if verb == "answer":
            client_commands.project_guard(conn, ns.question_id, ns.project)
        if verb == "draft" and ns.show:
            with db.read(conn):
                return drafts.show(conn, caller)
        if getattr(ns, "draft", False):
            field = DRAFT_FIELDS.get(f"{verb} {ns.sub}" if verb == "task" else verb, "text")

            def effect(text: str) -> drafts.Effect:
                setattr(ns, field, text)
                return _effect(conn, caller, verb, ns, now, env=env)

            return drafts.run(conn, caller, field, effect, now)
        name, args, fn = _effect(conn, caller, verb, ns, now, env=env)
        return apply(conn, caller, name, args, fn, now)
    finally:
        conn.close()


def run(verb: str, argv: list[str], env: Mapping[str, str] | None = None) -> int:
    """`cluster <session verb>`; exit codes as `boundary`. `wait` prints its digest as plain
    lines unless `--json`"""
    environ = os.environ if env is None else env
    as_json = "--json" in argv
    if verb == "wait":
        out = sys.stdout

        def emit(d: waitverb.Digest) -> None:
            # inside the wait's write: a failed print rolls the marks back
            if as_json:
                print(json.dumps({"ok": True, "contract": CONTRACT, "items": d.items,
                                  "more": d.more, "digest": d.text()}, sort_keys=True),
                      file=out)
            else:
                print(d.text(), file=out)
            out.flush()

        result = _outcome(lambda: execute(verb, argv, environ, emit))
        if result.get("ok") and result.get("emitted"):
            return boundary.OK
        if result.get("error") == "timed_out" and not as_json:
            print("timed out: nothing for you; start cluster wait again", file=out)
        else:
            boundary.emit(result, as_json)
        out.flush()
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


def _session_call(verb: str, argv: list[str]) -> bool:
    """A session's call (a verb record matches it, or a session environment): else the
    client's"""
    if identity.in_session(os.environ):
        return True
    conn = db.connect()
    try:
        with db.read(conn):
            return identity.has_record(conn, verb, argv)
    finally:
        conn.close()


def withdraw_verb(verb: str, argv: list[str]) -> int:
    """`cluster withdraw <qid>`: a lead's (by its verb record) or the client's"""
    return run(verb, argv)


def inbox_verb(verb: str, argv: list[str]) -> int:
    """`cluster inbox` from a session (by its verb record); without one, the client's inbox
    (step 13) when it exists"""
    if _session_call(verb, argv):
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

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
