# cluster hook protocol 1
"""Why an order looks stuck: a pause and its lifter, a held order's wait, the client loop

`status` and `inbox` read these (additive fields, contract 1):

- `pause(conn, order)`: an order `paused`, or held in place by a pause (`held`, `starting`,
  `finishing`, `ready_for_main` keep their state, `commands_apply.HOLDABLE`), as
  `{reason, since, held_in_place, lifted_by, until, detail}`. `lifted_by` is `cluster` when the
  supervisor lifts it by itself (`usage_limit` at its reset time `until`; `guard_unavailable`
  when the hook self-test passes again; `agy_verifying` when the agy self-test passes), else
  `resume`: only `cluster resume <order>` lifts it; `none` when the pause is final (a lead start
  refused for a reason no resume clears, `refusals`): resume is refused, `cancel` ends it.
  An ended order has none, whatever hold key it left behind.
- `held_why(...)`: why each `held` order of a project still waits, oldest first, as the
  client loop decides it (design 4): `max_ready` (that many PRs to the default branch await the
  owner's merge), `cap` (the project's live count is at the client's cap, counting the held
  orders ahead of it), else `release_pending` (the loop releases it at its next tick; with no
  loop ever run on this home, `cluster release` does). The cap and `max_ready` are those the
  running loop published in `client/state.json` (`config_source: client_loop`), else
  `client.toml`'s, else the defaults (`config_note` says why; the cluster itself never
  releases). An unmet `depends_on` is listed too; it does not hold the release, it holds the
  order's PR to main.
- `client_loop()`: the thin client's last tick (`client/tick.json` `last_tick`, or an older
  loop's in `client/state.json`, whichever is later): `loop` is
  `running`, `down` (older than `thin_client.state.loop_down_after(tick_seconds)`) or
  `never_run` (no tick ever recorded: a neutral fact, no warning); and `config`.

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
    "agy_verifying": "the cluster resumes it by itself once the agy self-test passes (a"
                     " failure pauses it for good: `agy_unverified`)",
}


def pause(conn: sqlite3.Connection, order: sqlite3.Row) -> dict[str, Any] | None:
    """The order's pause and who lifts it, or None when it is not paused"""
    from .adapter import limit
    from .commands_apply import auto_resumed, hold
    from .machines import CLUSTER
    from .refusals import get as get_refusal

    if order["state"] in CLUSTER.terminal:
        return None  # an ended order: a hold key it left behind holds nothing
    oid = order["order_id"]
    h = hold(conn, oid)
    if order["state"] == "paused":
        reason, since, in_place = order["reason"], order["paused_at"], False
    elif h is not None:
        reason, since, in_place = h.get("reason"), h.get("at"), True
    else:
        return None
    until = None
    refused = get_refusal(conn, oid)
    if refused is not None:
        lifted_by = "none"
        detail = (f"final: {refused.get('rule')}: {refused.get('detail')}; "
                  f"{refused.get('hint')}; `cluster resume {oid}` is refused, `cancel` ends it")
    elif auto_resumed(conn, order):
        lifted_by = "cluster"
        if reason == "usage_limit":
            lim = limit(conn, oid)
            until = lim.get("until") if lim else None
        detail = _AUTO_LIFT.get(str(reason), _AUTO_LIFT["agy_verifying"]) + (
            f" (at {until:.0f})" if until else "")
    else:
        lifted_by = "resume"
        detail = f"only `cluster resume {oid}` lifts it"
    where = (f"held in place in `{order['state']}`" if in_place else "paused")
    return {"reason": reason, "since": since, "held_in_place": in_place,
            "lifted_by": lifted_by, "until": until,
            "detail": f"{where} ({reason}); {detail}"}


def _client_state() -> dict[str, Any]:
    """The thin client's `client/state.json`, read-only; {} when absent or unreadable"""
    try:
        raw = json.loads((home.cluster_home() / "client" / "state.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def client_config(state: dict[str, Any]) -> dict[str, Any]:
    """The cap and `max_ready` releases follow, `wait_minutes` (how long an order may wait
    at `finishing` on another order before the inboxes and `doctor` surface it) and
    `stall_minutes` (how long an order may go without progress before they report a stall):
    those the running loop published (its effective settings, `source: client_loop`), else
    `client.toml` (`source: client.toml`, and a `note` that a loop started earlier may run
    with others), else the defaults (`source: defaults`, the file does not parse)"""
    from .thin_client import config as cfg_mod

    pub = state.get("config")
    if (isinstance(pub, dict) and isinstance(pub.get("cap"), int)
            and isinstance(pub.get("max_ready"), int) and _number(pub.get("tick_seconds"))):
        wait: Any = pub.get("wait_minutes")
        stall: Any = pub.get("stall_minutes")
        return {"cap": pub["cap"], "max_ready": pub["max_ready"],
                "tick_seconds": float(pub["tick_seconds"]), "loaded_at": pub.get("loaded_at"),
                "wait_minutes": float(wait) if _number(wait) and float(wait) > 0
                else cfg_mod.DEFAULT_WAIT_MINUTES,
                "stall_minutes": float(stall) if _number(stall) and float(stall) > 0
                else cfg_mod.DEFAULT_STALL_MINUTES,
                "source": "client_loop"}
    try:
        cfg = cfg_mod.load()
        source, note = "client.toml", ("no client loop has published its settings; read from"
                                       " client.toml, which a running loop may not have loaded")
    except cfg_mod.ConfigError as exc:
        cfg = cfg_mod.Config()
        source, note = "defaults", f"client.toml does not parse ({exc}); defaults assumed"
    return {"cap": cfg.cap, "max_ready": cfg.max_ready, "tick_seconds": cfg.tick_seconds,
            "loaded_at": None, "wait_minutes": cfg.wait_minutes,
            "stall_minutes": cfg.stall_minutes, "source": source,
            "note": note}


def client_loop(now: float | None = None) -> dict[str, Any]:
    """The thin client loop's last tick (`thin_client.state.loop_view`) and, under `config`,
    the settings its releases follow (`client_config`). Never written here"""
    from .thin_client.state import loop_view, read_tick, tick_view

    state = _client_state()
    config = client_config(state)
    last = tick_view(state, read_tick(home.cluster_home() / "client"))["last_tick"]
    view = loop_view(last, config["tick_seconds"], now)
    return {**view, "config": config}


def _held_units(held: list[sqlite3.Row]) -> list[tuple[str | None, list[tuple[int, sqlite3.Row]]]]:
    """Group held order rows by non-null `experiment_id`, preserving FIFO order by each unit's
    earliest position in `held`"""
    units: list[tuple[str | None, list[tuple[int, sqlite3.Row]]]] = []
    groups: dict[str, list[tuple[int, sqlite3.Row]]] = {}
    for i, o in enumerate(held):
        exp_id = (o["experiment_id"] or None) if "experiment_id" in o.keys() else None
        if exp_id is None:
            units.append((None, [(i, o)]))
        elif exp_id in groups:
            groups[exp_id].append((i, o))
        else:
            arms = [(i, o)]
            groups[exp_id] = arms
            units.append((exp_id, arms))
    return units


def held_why(held: list[sqlite3.Row], live: int, ready: int, cap: int, max_ready: int,
             unmet: dict[str, list[str]], loop: dict[str, Any] | None = None
             ) -> dict[str, dict[str, Any]]:
    """Why each held order (oldest first, as the client releases them) still waits"""
    config = (loop or {}).get("config") or {}
    out: dict[str, dict[str, Any]] = {}

    def record(i: int, o: sqlite3.Row, reason: str, detail: str,
               extra: dict[str, Any] | None = None) -> None:
        oid = o["order_id"]
        deps = unmet.get(oid) or []
        if deps:
            detail += (f"; depends_on not merged yet: {', '.join(deps)} (its PR to main waits"
                       " for them)")
        out[oid] = {"reason": reason, "since": o["created_at"], "position": i + 1,
                    "live_count": live, "cap": cap, "ready_for_main": ready,
                    "max_ready": max_ready, "depends_on_unmet": deps, "detail": detail,
                    "config_source": config.get("source"),
                    **({"config_note": config["note"]} if config.get("note") else {}),
                    **(extra or {})}

    if max_ready and ready >= max_ready:
        detail = (f"{ready} PRs to the default branch await the owner's merge (max_ready ="
                  f" {max_ready}); releases in this project wait until one is merged or"
                  " closed")
        for i, o in enumerate(held):
            exp_id = (o["experiment_id"] or None) if "experiment_id" in o.keys() else None
            extra = {"experiment_id": exp_id} if exp_id is not None else None
            record(i, o, "max_ready", detail, extra)
        return out

    projected_live = live
    ahead = 0
    fifo_blocked = False
    for exp_id, items in _held_units(held):
        if exp_id is None:
            i, o = items[0]
            oid = o["order_id"]
            if not fifo_blocked and projected_live < cap:
                reason = "release_pending"
                if loop is not None and loop.get("loop") == "never_run":
                    detail = (f"under the cap; no client loop has run on this home: release with"
                              f" `cluster release {oid}`")
                else:
                    detail = "under the cap: the client loop releases it at its next tick"
                    if loop is not None and loop.get("down"):
                        detail += f"; but {loop['detail']}"
                projected_live += 1
            else:
                fifo_blocked = True
                reason = "cap"
                detail = (f"project cap reached: {live} live of cap {cap}"
                          + (f", {ahead} held ahead of it" if ahead else ""))
            record(i, o, reason, detail)
            ahead += 1
            continue

        k = len(items)
        extra = {"experiment_id": exp_id, "slots_needed": k}
        if k > cap:
            detail = f"experiment {exp_id} needs {k} slots (cap = {cap})"
            for i, o in items:
                record(i, o, "cap", detail, extra)
            continue
        if not fifo_blocked and projected_live + k <= cap:
            if loop is not None and loop.get("loop") == "never_run":
                detail = (f"under the cap; no client loop has run on this home: release with"
                          f" `cluster exp release {exp_id}`")
            else:
                detail = "under the cap: the client loop releases it at its next tick"
                if loop is not None and loop.get("down"):
                    detail += f"; but {loop['detail']}"
            for i, o in items:
                record(i, o, "release_pending", detail, extra)
            projected_live += k
        else:
            fifo_blocked = True
            detail = (f"experiment {exp_id} waits for {k} free slots ({live}/{cap} live"
                      + (f", {ahead} held ahead of it" if ahead else "") + ")")
            for i, o in items:
                record(i, o, "cap", detail, extra)
        ahead += k
    return out


def project_held(conn: sqlite3.Connection, project: str,
                 loop: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """`held_why` for one project from the store and the settings `client_loop` found"""
    from .status import LIVE

    marks = ", ".join("?" for _ in LIVE)
    live = conn.execute(f"SELECT COUNT(*) FROM orders WHERE project = ? AND state IN ({marks})",
                        (project, *LIVE)).fetchone()[0]
    has_exp = any(
        r["name"] == "experiment_id"
        for r in conn.execute("PRAGMA table_info(orders)").fetchall()
    )
    if has_exp:
        ready = conn.execute(
            "SELECT COUNT(DISTINCT CASE WHEN experiment_id IS NOT NULL AND experiment_id != ''"
            " THEN 'exp:' || experiment_id ELSE 'ord:' || order_id END)"
            " FROM orders WHERE project = ? AND state = 'ready_for_main'",
            (project,),
        ).fetchone()[0]
    else:
        ready = conn.execute("SELECT COUNT(*) FROM orders WHERE project = ? AND"
                             " state = 'ready_for_main'", (project,)).fetchone()[0]
    exp_col = ", experiment_id" if has_exp else ""
    held = conn.execute(
        f"SELECT order_id, created_at, depends_on{exp_col} FROM orders WHERE project = ?"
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
    if loop is None:
        loop = client_loop()
    config = loop["config"]
    return held_why(held, int(live), int(ready), config["cap"], config["max_ready"], unmet,
                    loop)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
