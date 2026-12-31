# cluster hook protocol 1
"""Who may call which session verb (design 2.2): the one table the hook's guard and the verbs
themselves both read"""

SESSION_ROLES = ("lead", "worker", "integrator")
ALL_ROLES = ("lead", "worker", "integrator", "reviewer")

#: verb -> the roles that may call it (`task new|send|cancel` and `edge add|drop` are the lead's)
VERB_ROLES: dict[str, tuple[str, ...]] = {
    "task": ("lead",),
    "edge": ("lead",),
    "complete": ("lead",),
    "claim": ("lead",),
    "answer": ("lead",),
    "escalate": ("lead",),
    "withdraw": ("lead",),
    "question": SESSION_ROLES,
    "ask": SESSION_ROLES,
    "send": SESSION_ROLES,
    "inbox": SESSION_ROLES,
    "wait": SESSION_ROLES,
    "delivered": ("worker", "integrator"),
    "review": ("reviewer",),
    "judge": ("reviewer",),
    "learning": ALL_ROLES,
    "draft": ALL_ROLES,
}

#: role -> the verbs it may call
ROLE_VERBS: dict[str, frozenset[str]] = {
    role: frozenset(v for v, roles in VERB_ROLES.items() if role in roles) for role in ALL_ROLES}

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
