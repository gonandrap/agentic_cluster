"""Build a throwaway cluster home with a start_refused order and serve the UI page on it.

Usage: CLUSTER_HOME=<dir> python fixture.py <port>
The refusal detail is the real message: agy.found_roots on a tree tracking skill roots,
formatted as agy_holder.roots_check does, recorded through refusals.record (the real path).
"""
import os
import sys
import time
from pathlib import Path

from cluster import db, refusals
from cluster.ui import server
from cluster.vendors import agy

home = Path(os.environ["CLUSTER_HOME"])
port = int(sys.argv[1]) if len(sys.argv) > 1 else 0
now = time.time()

conn = db.connect()


def insert(table, **cols):
    with db.write(conn):
        names = ", ".join(cols)
        marks = ", ".join("?" for _ in cols)
        conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", tuple(cols.values()))


def order(oid, state, title, created, **extra):
    insert("orders", order_id=oid, cluster_id="k-" + oid[2:], args_hash="h", project="shop",
           repo="acme/shop", kind="work", title=title, brief="b", ci_timeout_min=45,
           default_branch="main", state=state, test_cmd="pytest -q", created_at=created,
           updated_at=extra.pop("updated_at", created), **extra)


# a clone like the holder's: the repository tracks several customization roots
tree = home / "agy" / "k-3f9a1c27" / "s-8d2e4b10" / "tree"
(tree / ".git").mkdir(parents=True, exist_ok=True)
for rel in [".claude/skills/release-notes", ".agents/skills/triage", "GEMINI.md", ".gemini"]:
    p = tree / rel
    if "." in p.name and not p.name.startswith("."):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x\n")
    else:
        p.mkdir(parents=True, exist_ok=True)
found = agy.found_roots(tree)
detail = (f"agy would load {found}; a repository that tracks one cannot run on agy "
          "(remove it, then resume)")

with db.write(conn):
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('as_of', ?)", (str(now),))
order("o-3f9a1c27", "starting", "Add release-notes generator for the checkout service",
      now - 600, vendor="agy")
refusals.record(conn, "o-3f9a1c27", "vendor_files_in_tree", detail, now - 540)
order("o-1b7c55e0", "merged", "Fix rounding of VAT on mixed carts", now - 9000,
      vendor="claude", reason="merged", updated_at=now - 7200)
order("o-c41d0a92", "cancelled", "Spike: try a new search index", now - 8000,
      vendor="codex", reason="cancelled", updated_at=now - 6000)

print("detail length", len(detail), "recorded", len(refusals.get(conn, "o-3f9a1c27")["detail"]))
conn.close()

srv = server.make_server("127.0.0.1", port, home)
print("serving", srv.server_address, flush=True)
srv.serve_forever()
