"""Fill a new, throwaway cluster home with one running cluster whose lead had a `cluster complete`
refused by the harness permission check, and serve the UI page on it.

Usage: CLUSTER_HOME=<new empty dir> python fixture.py <port>
All data is invented. The refusal goes through the real path: an open `verb_calls` row (what
PreToolUse writes) and the refusal in the session's transcript, confirmed and recorded by
`denials.check`. So the hint on the page is `denials.HINTS["complete"]` itself.
"""
import json
import os
import shlex
import sys
import time
from pathlib import Path

from cluster import db, denials
from cluster.ui import server

CHARS = 20_000
ORDER, CLUSTER, TASK = "o-5c81e07d", "k-5c81e07d", "t-2ab94f16"
LEAD, WORKER = "s-91d3c6aa", "s-e4075b2f"

home = Path(os.environ["CLUSTER_HOME"])
port = int(sys.argv[1]) if len(sys.argv) > 1 else 0
if home.exists() and any(home.iterdir()):
    sys.exit(f"{home} is not empty: this fixture only fills a new home")
home.mkdir(parents=True, exist_ok=True)
now = time.time()
conn = db.connect()


def insert(table, **cols):
    names = ", ".join(cols)
    marks = ", ".join("?" for _ in cols)
    with db.write(conn):
        conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", tuple(cols.values()))


with db.write(conn):
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('as_of', ?)", (str(now),))
insert("orders", order_id=ORDER, cluster_id=CLUSTER, args_hash="h", project="shop",
       repo="acme/shop", kind="work", title="Add a CSV export to the orders page", brief="b",
       ci_timeout_min=45, default_branch="main", state="running", created_at=now - 5400,
       updated_at=now - 300)
insert("tasks", task_id=TASK, order_id=ORDER, kind="work", title="Export button and endpoint",
       brief="b", state="running", branch=f"work/{CLUSTER}/{TASK}", created_at=now - 4800,
       updated_at=now - 600)
transcript = home / "lead.jsonl"
insert("sessions", session_id=LEAD, name="shop-lead", claude_session_id="claude-lead",
       order_id=ORDER, role="lead", state="working", transcript_path=str(transcript),
       last_hook_at=now - 200, created_at=now - 5300)
insert("sessions", session_id=WORKER, name="shop-worker", claude_session_id="claude-worker",
       order_id=ORDER, task_id=TASK, role="worker", parent_session_id=LEAD, state="working",
       last_hook_at=now - 60, created_at=now - 4700)

# the refused call: allowed and recorded by the hook, then refused, so never consumed
frame = len(shlex.join(["cluster", "complete", "--summary", "x y"])) - len("x y")
summary = ("The orders page can now export its rows as CSV. " * CHARS)[:CHARS - frame]
command = shlex.join(["cluster", "complete", "--summary", summary])
insert("verb_calls", tool_use_id="toolu_example", claude_session_id="claude-lead",
       session_id=LEAD, command=command, created_at=now - 240)
transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": [
    {"type": "tool_result", "tool_use_id": "toolu_example", "is_error": True,
     "content": f"Permission to use Bash with command {command} has been denied."}]}}) + "\n")
if denials.check(conn, LEAD, now=now - 200) != ["complete"]:
    sys.exit("the refusal was not recorded")
order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (ORDER,)).fetchone()
[shown] = denials.view(conn, order)
assert shown["hint"] == denials.HINTS["complete"] and shown["chars"] == CHARS
conn.close()

srv = server.make_server("127.0.0.1", port, home)
print("serving", srv.server_address, flush=True)
srv.serve_forever()
