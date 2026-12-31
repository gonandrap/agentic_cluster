# cluster hook protocol 1
"""The `cluster` command: every verb the design names, as a stub until its build step lands"""

import importlib
import importlib.util
import sys
from collections.abc import Callable
from typing import cast

from . import CONTRACT, __version__

#: Verb groups as design sections 2.1-2.3, 3.2, 3.5, 3.6, 4 and 5 name them
GROUPS: dict[str, dict[str, str]] = {
    "Client verbs (2.1)": {
        "push": "push an order",
        "release": "release a held order",
        "answer": "answer a question you own",
        "send": "message an order's lead",
        "feedback": "relay review, merged or closed feedback",
        "cancel": "cancel an order",
        "pause": "pause an order",
        "resume": "resume a paused order",
        "sync": "merge current main into a cluster branch",
        "purge": "delete what a failed cluster kept",
        "status": "what the UI shows; why an order is paused or held",
        "events": "events after a cursor, or the last N (--tail); --project, --order",
        "report": "review telemetry of one order: per PR, per round",
        "doctor": "read-only: schema, indexes, version, loop ticks",
        "inbox": "client-owned questions, ready, failed, held and paused orders",
        "exp": "push | release | status | report | summary | judge | pick | cancel"
               " (N-arm experiments)",
    },
    "Lead verbs (2.2)": {
        "task": "new | send | cancel | reopen",
        "edge": "drop an observed edge",
        "ask": "ask your parent a question",
        "claim": "claim a question",
        "escalate": "send a question up",
        "withdraw": "withdraw a question (lead or client)",
        "question": "show <qid>: a question and its whole answer",
        "wait": "block until events for this lead exist",
        "complete": "declare the order complete",
        "learning": "emit a learning",
        "draft": "<part> | --show | --clear: long text in parts, for a verb's --draft",
    },
    "Worker and reviewer verbs (2.3)": {
        "delivered": "report a PR into the cluster branch",
        "review": "pass or fail a PR",
        "judge": "submit a blind experiment judgement",
    },
    "Host (3.2, 3.5, 3.6, 4, 5)": {
        "supervisor": "run | tick | unit | stop-all",
        "harness": "add <dir>: install a harness bundle",
        "hook": "the sessions' hook entry point",
        "agy-hook": "the agy sessions' hook entry point (docs/vendors.md 4)",
        "agy-holder": "<dir>: hold one agy session (agy acp); started by the supervisor",
        "codex-hook": "the codex sessions' hook entry point (docs/vendors.md 5)",
        "codex-holder": "<dir>: hold one codex session (app-server); started by the supervisor",
        "client": "the thin client: run | push | unit",
        "ui": "the local status page",
        "upgrade": "install another commit and restart the services; sessions work on",
    },
}

VERBS = {verb for group in GROUPS.values() for verb in group}

#: Every verb's handler, `module:function` with signature `(verb, argv) -> exit code`, and the
#: build step that implements it (design 7). A step creates its module and function; it never
#: edits this table. A module or function that does not exist yet is "not implemented".
HANDLERS: dict[str, tuple[str, int]] = {
    "push": ("cluster.client_verbs:run", 3),
    "release": ("cluster.client_verbs:run", 3),
    # `answer` is a lead verb (2.2) and a client verb (2.1): the caller's verb record decides,
    # and both reach `questions.apply_answer`
    "answer": ("cluster.session_verbs:answer_verb", 10),
    "feedback": ("cluster.client_verbs:run", 3),
    "cancel": ("cluster.client_verbs:run", 3),
    "pause": ("cluster.client_verbs:run", 3),
    "resume": ("cluster.client_verbs:run", 3),
    "sync": ("cluster.client_verbs:run", 3),
    "status": ("cluster.client_verbs:run", 3),
    "events": ("cluster.client_verbs:run", 3),
    "report": ("cluster.client_verbs:run", 3),
    "send": ("cluster.mailbox:send_verb", 10),
    "purge": ("cluster.commands_apply:purge_verb", 9),
    # `inbox` is a client verb (2.1, step 13) and a session verb (2.2): a verb record routes
    # it to the session's own messages, else step 13's client inbox runs
    "inbox": ("cluster.session_verbs:inbox_verb", 13),
    "task": ("cluster.session_verbs:run", 10),
    "ask": ("cluster.session_verbs:run", 10),
    "claim": ("cluster.session_verbs:run", 10),
    "escalate": ("cluster.session_verbs:run", 10),
    "withdraw": ("cluster.session_verbs:withdraw_verb", 10),
    "question": ("cluster.session_verbs:run", 10),
    "wait": ("cluster.session_verbs:run", 10),
    "complete": ("cluster.session_verbs:run", 10),
    "learning": ("cluster.session_verbs:run", 10),
    "draft": ("cluster.session_verbs:run", 10),
    "delivered": ("cluster.session_verbs:run", 10),
    "review": ("cluster.session_verbs:run", 10),
    "judge": ("cluster.session_verbs:run", 15),
    # `edge drop` is a lead verb: step 10 resolves the caller from its verb record, then
    # calls `graph.drop_edge` (step 11) inside its write
    "edge": ("cluster.session_verbs:run", 10),
    "harness": ("cluster.harness:harness_verb", 4),
    "hook": ("cluster.hook:main", 7),
    "agy-hook": ("cluster.vendors.agy:hook_main", 7),
    "agy-holder": ("cluster.vendors.agy_holder:main", 7),
    "codex-hook": ("cluster.vendors.codex:hook_main", 7),
    "codex-holder": ("cluster.vendors.codex_holder:main", 7),
    "supervisor": ("cluster.supervisor:main", 9),
    "client": ("cluster.thin_client:main", 13),
    "ui": ("cluster.ui:main", 14),
    "doctor": ("cluster.doctor:main", 9),
    "upgrade": ("cluster.upgrade:main", 9),
    "exp": ("cluster.experiments:exp_verb", 15),
}

Handler = Callable[[str, list[str]], int]


def handler_for(verb: str) -> Handler | None:
    """The verb's handler, or None while its build step has not landed"""
    module_name, _, function = HANDLERS[verb][0].partition(":")
    if importlib.util.find_spec(module_name) is None:
        return None
    found = getattr(importlib.import_module(module_name), function, None)
    return cast(Handler, found) if callable(found) else None


def usage() -> str:
    lines = ["usage: cluster [--version] [--help] <verb> [args...]", ""]
    for title, verbs in GROUPS.items():
        lines.append(f"{title}:")
        lines += [f"  {verb:<13}{text}" for verb, text in verbs.items()]
        lines.append("")
    lines.append("Every verb takes --json. Specification: docs/design.md.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args or args[0] in ("-h", "--help", "help"):
        print(usage())
        return 0 if args else 2
    if args[0] == "--version":
        print(f"cluster {__version__} (contract {CONTRACT})")
        return 0
    verb = args[0]
    if verb not in VERBS:
        print(f"cluster: unknown verb {verb!r}\n\n{usage()}", file=sys.stderr)
        return 2
    handler = handler_for(verb)
    if handler is not None:
        return handler(verb, args[1:])
    print(f"cluster {verb}: not implemented (build step {HANDLERS[verb][1]})", file=sys.stderr)
    return 1

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True


if __name__ == "__main__":
    sys.exit(main())
