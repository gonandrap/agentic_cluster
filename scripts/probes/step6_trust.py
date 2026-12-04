"""Trust probe helper, through the cluster's own `trust` module (design 3.3).

    CLUSTER_HOME=<scratch>/home uv run python scripts/probes/step6_trust.py show
    ... step6_trust.py untrust <dir>     # remove one directory's entry (the order's row too)
    ... step6_trust.py trust <dir>       # add it back
    ... step6_trust.py untrust-all       # cleanup: every entry the probe order holds

Prints only the `projects` keys of the user's Claude config that lie under CLUSTER_HOME, before
and after; nothing else of that file.
"""

import json
import sys

from cluster import db, home, trust

ORDER = "o-probe6"


def ours() -> dict[str, bool]:
    root = str(home.cluster_home().resolve())
    path = trust.config_path()
    data = json.loads(path.read_text()) if path.exists() else {}
    return {k: bool(v.get(trust.KEY)) for k, v in data.get("projects", {}).items()
            if k.startswith(root) and isinstance(v, dict)}


def main() -> None:
    cmd = sys.argv[1]
    conn = db.connect()
    print("before:", json.dumps(ours(), indent=1))
    if cmd == "untrust":
        print("removed:", trust.untrust(conn, ORDER, [sys.argv[2]]))
    elif cmd == "trust":
        print("added:", trust.trust_dirs(conn, ORDER, [sys.argv[2]]))
    elif cmd == "untrust-all":
        print("removed:", trust.untrust(conn, ORDER))
    print("after:", json.dumps(ours(), indent=1))
    print("trust rows:", [tuple(r) for r in conn.execute("SELECT path, order_id FROM trust")])


if __name__ == "__main__":
    main()
