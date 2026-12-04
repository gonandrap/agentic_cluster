"""Who may call which `cluster` verb from a session (design 2.2): the ONE table

Imported by the hook (`guards`, which refuses a verb the role may not call and records the
ones in `RECORDED_VERBS`) and by the verbs (`session_verbs`, which check the role again from
the authenticated caller). Change it here only.
"""

#: Verb -> the roles that may call it from a session. `status` is a read every role may run
#: and needs no verb record.
VERB_ROLES: dict[str, frozenset[str]] = {
    "task": frozenset({"lead"}),
    "edge": frozenset({"lead"}),
    "complete": frozenset({"lead"}),
    "claim": frozenset({"lead"}),
    "answer": frozenset({"lead"}),
    "escalate": frozenset({"lead"}),
    "withdraw": frozenset({"lead"}),
    "ask": frozenset({"lead", "worker", "integrator"}),
    "send": frozenset({"lead", "worker", "integrator"}),
    "inbox": frozenset({"lead", "worker", "integrator"}),
    "question": frozenset({"lead", "worker", "integrator"}),
    "wait": frozenset({"lead", "worker", "integrator"}),
    "delivered": frozenset({"worker", "integrator"}),
    "review": frozenset({"reviewer"}),
    "learning": frozenset({"lead", "worker", "integrator", "reviewer"}),
    "status": frozenset({"lead", "worker", "integrator", "reviewer"}),
}

ROLES = ("lead", "worker", "reviewer", "integrator")

#: Role -> the verbs it may call (the hook's view of the same table)
ROLE_VERBS: dict[str, frozenset[str]] = {
    role: frozenset(v for v, roles in VERB_ROLES.items() if role in roles) for role in ROLES
}

#: Verbs whose call PreToolUse records in `verb_calls` (the verb takes identity from it)
RECORDED_VERBS = frozenset(v for v in VERB_ROLES if v != "status")
