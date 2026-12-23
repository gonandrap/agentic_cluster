# cluster hook protocol 1
"""What the client loop releases as one: an order, or an experiment's held arms (design 4)

Pure rules shared by the loop, which decides (`client.release`), and `whyheld`, which explains
that decision in `status` and `inbox`, so both group, count and word it the same way:

- `units`: the held queue as release units, a standalone order or all the held arms of one
  experiment, by each unit's earliest position. A partly started experiment compares unequal
  runs, so its arms start all together or not at all.
- `ready_slots`: an experiment's arms at `ready_for_main` count once against `max_ready` (the
  owner merges only one of them); every other order counts one.
- `too_wide`, `waits`: why an experiment is not released.
"""

from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class Unit:
    exp_id: str | None      # None: a standalone order
    order_ids: list[str]    # in queue order


def units(held: Iterable[tuple[str, str | None]]) -> list[Unit]:
    """`(order_id, experiment_id)` oldest first, grouped into units"""
    out: list[Unit] = []
    by_exp: dict[str, Unit] = {}
    for oid, exp_id in held:
        if exp_id is not None and exp_id in by_exp:
            by_exp[exp_id].order_ids.append(oid)
            continue
        unit = Unit(exp_id, [oid])
        out.append(unit)
        if exp_id is not None:
            by_exp[exp_id] = unit
    return out


def ready_slots(exp_ids: Iterable[str | None]) -> int:
    """`max_ready` slots taken, given each `ready_for_main` order's experiment id or None"""
    ids = list(exp_ids)
    return ids.count(None) + len(set(ids) - {None})


def too_wide(exp_id: str, slots: int, cap: int) -> str:
    return f"experiment {exp_id} needs {slots} slots (cap = {cap})"


def waits(exp_id: str, slots: int, live: int, cap: int) -> str:
    return f"experiment {exp_id} waits for {slots} free slots ({live}/{cap} live)"


def unmet_note(deps: list[str]) -> str:
    """What a held order's `detail` adds for the `depends_on` not merged yet"""
    if not deps:
        return ""
    return f"; depends_on not merged yet: {', '.join(deps)} (its PR to main waits for them)"

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
