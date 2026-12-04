"""Step 6 probe setup: a scratch cluster on a local bare mirror, through the cluster's own code.

Run with CLUSTER_HOME set to a scratch directory:

    CLUSTER_HOME=<scratch>/home uv run python scripts/probes/step6_setup.py \
        <bare-mirror> <stub-bin> <scratch>

It refuses to run unless CLUSTER_HOME is set and lies inside `<scratch>`, the scratch directory
named explicitly on the command line (it trusts directories in the user's real Claude config).

It records an order at `starting`, runs `clones.setup_clone` (clone, cluster branch, hooks,
role definitions, trust) and `worktrees.add_task_worktree` (one task worktree, trusted), then
composes the lead's and the worker's settings with the default bundle (`harness.compose`) and
writes, per role, the settings file and `<scratch>/launch-<role>.json` (cwd, flags, env) for
`step6_spawn.py`. `<stub-bin>` stands in for `cluster` in the hook command (`cluster hook` is
not built yet).

Prints which `projects` keys of the user's Claude config it added (only keys under
CLUSTER_HOME; nothing else of that file is printed).
"""

import json
import os
import sys
from pathlib import Path

from cluster import clones, db, harness, home, layout, trust, worktrees

ORDER, CLUSTER, TASK = "o-probe6", "k-0000006a", "t-0000006b"


def ours(cfg: Path, root: Path) -> list[str]:
    data = json.loads(cfg.read_text()) if cfg.exists() else {}
    return sorted(k for k in data.get("projects", {}) if k.startswith(str(root)))


def main() -> None:
    if len(sys.argv) != 4:
        sys.exit("usage: step6_setup.py <bare-mirror> <stub-bin> <scratch>")
    bare, stub, scratch = sys.argv[1], sys.argv[2], Path(sys.argv[3]).resolve()
    if not os.environ.get(home.ENV):
        sys.exit(f"refused: {home.ENV} is not set")
    root = home.cluster_home().resolve()
    if root == scratch or scratch not in root.parents:
        sys.exit(f"refused: {home.ENV}={root} is not inside the scratch directory {scratch}")
    cfg = trust.config_path()
    before = ours(cfg, root)
    conn = db.connect()
    if conn.execute("SELECT 1 FROM orders WHERE order_id = ?", (ORDER,)).fetchone() is None:
        with db.write(conn):
            conn.execute(
                "INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
                " brief, ci_timeout_min, default_branch, state, created_at, updated_at)"
                " VALUES (?, ?, 'h', 'painforwisdom', 'local/painforwisdom', 'work', 'probe',"
                " 'probe', 45, 'main', 'starting', ?, ?)",
                (ORDER, CLUSTER, db.now(), db.now()))
    made = clones.setup_clone(conn, ORDER, bare)
    wt = worktrees.add_task_worktree(conn, ORDER, TASK)
    bundle = harness.load_default()
    for role, cwd, branch in (("lead", made.path, made.branch),
                              ("worker", wt, layout.task_branch(CLUSTER, TASK, "main"))):
        sid = f"s-probe6{role[0]}"
        settings_path = layout.cluster_dir(CLUSTER) / "settings" / f"{sid}.json"
        ctx = harness.SessionContext(role=role, session_id=sid, cluster_home=str(root),
                                     home=str(Path.home()), branch=branch,
                                     settings_path=str(settings_path), cluster_bin=stub)
        c = harness.compose(bundle, role, ctx)
        c.write()
        launch = {"cwd": str(cwd), "flags": c.flags, "env": c.env, "unset": list(c.unset)}
        out = root.parent / f"launch-{role}.json"
        out.write_text(json.dumps(launch, indent=2) + "\n")
        print(f"{role}: cwd={cwd} settings={settings_path} launch={out}")
    after = ours(cfg, root)
    print("trust keys added:", sorted(set(after) - set(before)))
    print("trust rows:", [tuple(r) for r in conn.execute("SELECT path, order_id FROM trust")])


if __name__ == "__main__":
    main()
