"""Why an order looks stuck: a pause and its lifter, a held order's wait, the client loop

`status` and `inbox` read these (additive fields, contract 1):

- `pause(conn, order)`: an order `paused`, or held in place by a pause (`held`, `starting`,
  `finishing`, `ready_for_main` keep their state, `commands_apply.HOLDABLE`), as
  `{reason, since, held_in_place, lifted_by, until, detail}`. `lifted_by` is `cluster` when the
  supervisor lifts it by itself (`usage_limit` at its reset time `until`; `guard_unavailable`
  when the hook self-test passes again), else `resume`: only `cluster resume <order>` lifts it.
- `held_why(...)`: why each `held` order of a project still waits, oldest first, as the
  client loop decides it (design 4): `max_ready` (that many PRs to the default branch await the
  owner's merge), `cap` (the project's live count is at the client's cap, counting the held
  orders ahead of it), else `release_pending` (the loop releases it at its next tick). The cap
  and `max_ready` are read from `client.toml` (the cluster itself never releases). An unmet
  `depends_on` is listed too; it does not hold the release, it holds the order's PR to main.
- `client_loop()`: the thin client's last tick (`client/state.json` `last_tick`) and whether
  that is older than `thin_client.state.loop_down_after(tick_seconds)`.

Reads only; never settings, env, prompts or transcript text.
"""

import json
import sqlite3
from typing import Any

from . import home

#: Pauses the supervisor lifts by itself, and how (`commands_apply.AUTO_RESUMED`)
_AUTO_LIFT = {
    "usage_limit": "the cluster resumes it by itself once the usage limit resets",
    "guard_unavailable": "the cluster resumes it by itself once the hook self-test passes",
}


def pause(conn: sqlite3.Connection, order: sqlite3.Row) -> dict[str, Any] | None:
    """The order's pause and who lifts it, or None when it is not paused"""
    from .adapter import limit
    from .commands_apply import hold

    oid = order["order_id"]
    h = hold(conn, oid)
    if order["state"] == "paused":
        reason, since, in_place = order["reason"], order["paused_at"], False
    elif h is not None:
        reason, since, in_place = h.get("reason"), h.get("at"), True
    else:
        return None
    until = None
    if reason in _AUTO_LIFT:
        lifted_by = "cluster"
        if reason == "usage_limit":
            lim = limit(conn, oid)
            until = lim.get("until") if lim else None
        detail = _AUTO_LIFT[reason] + (f" (at {until:.0f})" if until else "")
    else:
        lifted_by = "resume"
        detail = f"only `cluster resume {oid}` lifts it"
    where = (f"held in place in `{order['state']}`" if in_place else "paused")
    return {"reason": reason, "since": since, "held_in_place": in_place,
            "lifted_by": lifted_by, "until": until,
            "detail": f"{where} ({reason}); {detail}"}


def _client_config() -> tuple[int, int, float]:
    """(cap, max_ready, tick_seconds) from `client.toml`; the defaults if it does not parse"""
    from .thin_client import config as cfg_mod

    try:
        cfg = cfg_mod.load()
    except cfg_mod.ConfigError:
        cfg = cfg_mod.Config()
    return cfg.cap, cfg.max_ready, cfg.tick_seconds


def client_loop(now: float | None = None) -> dict[str, Any]:
    """The thin client loop's last tick, read from its own state file (never written here)"""
    from .thin_client.state import loop_view

    last = None
    try:
        raw = json.loads((home.cluster_home() / "client" / "state.json").read_text("utf-8"))
        value = raw.get("last_tick") if isinstance(raw, dict) else None
        if isinstance(value, int | float) and not isinstance(value, bool):
            last = float(value)
    except (OSError, ValueError):
        pass
    return loop_view(last, _client_config()[2], now)


def held_why(held: list[sqlite3.Row], live: int, ready: int, cap: int, max_ready: int,
             unmet: dict[str, list[str]], loop: dict[str, Any] | None = None
             ) -> dict[str, dict[str, Any]]:
    """Why each held order (oldest first, as the client releases them) still waits"""
    out: dict[str, dict[str, Any]] = {}
    for i, o in enumerate(held):
        oid = o["order_id"]
        if max_ready and ready >= max_ready:
            reason = "max_ready"
            detail = (f"{ready} PRs to the default branch await the owner's merge (max_ready ="
                      f" {max_ready}); releases in this project wait until one is merged or"
                      " closed")
        elif live + i >= cap:
            reason = "cap"
            detail = (f"project cap reached: {live} live of cap {cap}"
                      + (f", {i} held ahead of it" if i else ""))
        else:
            reason = "release_pending"
            detail = "under the cap: the client loop releases it at its next tick"
            if loop is not None and loop.get("down"):
                detail += f"; but {loop['detail']}"
        deps = unmet.get(oid) or []
        if deps:
            detail += (f"; depends_on not merged yet: {', '.join(deps)} (its PR to main waits"
                       " for them)")
        out[oid] = {"reason": reason, "since": o["created_at"], "position": i + 1,
                    "live_count": live, "cap": cap, "ready_for_main": ready,
                    "max_ready": max_ready, "depends_on_unmet": deps, "detail": detail}
    return out


def project_held(conn: sqlite3.Connection, project: str,
                 loop: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """`held_why` for one project from the store and `client.toml`"""
    from .status import LIVE

    marks = ", ".join("?" for _ in LIVE)
    live = conn.execute(f"SELECT COUNT(*) FROM orders WHERE project = ? AND state IN ({marks})",
                        (project, *LIVE)).fetchone()[0]
    ready = conn.execute("SELECT COUNT(*) FROM orders WHERE project = ? AND"
                         " state = 'ready_for_main'", (project,)).fetchone()[0]
    held = conn.execute("SELECT order_id, created_at, depends_on FROM orders WHERE project = ?"
                        " AND state = 'held' ORDER BY created_at, rowid", (project,)).fetchall()
    unmet: dict[str, list[str]] = {}
    for o in held:
        deps = json.loads(o["depends_on"] or "[]")
        if deps:
            marks = ", ".join("?" for _ in deps)
            merged = {r[0] for r in conn.execute(
                f"SELECT order_id FROM orders WHERE order_id IN ({marks}) AND state = 'merged'",
                deps)}
            unmet[o["order_id"]] = [d for d in deps if d not in merged]
    cap, max_ready, _ = _client_config()
    return held_why(held, int(live), int(ready), cap, max_ready, unmet, loop)
