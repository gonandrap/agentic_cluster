"""The `cluster` command: every verb the design names, as a stub until its build step lands"""

import sys

from . import CONTRACT, __version__, client_verbs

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
        "status": "what the UI shows",
        "events": "events after a cursor",
        "inbox": "client-owned questions, ready and failed orders",
    },
    "Lead verbs (2.2)": {
        "task": "new | send | cancel",
        "edge": "drop an observed edge",
        "ask": "ask your parent a question",
        "claim": "claim a question",
        "escalate": "send a question up",
        "wait": "block until events for this lead exist",
        "complete": "declare the order complete",
        "learning": "emit a learning",
    },
    "Worker and reviewer verbs (2.3)": {
        "delivered": "report a PR into the cluster branch",
        "review": "pass or fail a PR",
    },
    "Host (3.2, 3.5, 3.6, 4, 5)": {
        "supervisor": "run | unit",
        "harness": "add | init",
        "hook": "the sessions' hook entry point",
        "client": "the thin client: run | push",
        "ui": "the local status page",
    },
}

VERBS = {verb for group in GROUPS.values() for verb in group}


def usage() -> str:
    lines = ["usage: cluster [--version] [--help] <verb> [args...]", ""]
    for title, verbs in GROUPS.items():
        lines.append(f"{title}:")
        lines += [f"  {verb:<12}{text}" for verb, text in verbs.items()]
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
    if verb in client_verbs.VERBS:
        return client_verbs.run(verb, args[1:])
    print(f"cluster {verb}: not implemented", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
