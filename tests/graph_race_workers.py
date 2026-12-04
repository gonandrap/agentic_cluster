"""Process body for the graph race: open a connection, wait for the gun, tick a few times"""

import time
import traceback
from pathlib import Path
from typing import Any

from cluster import db, graph


def tick(home: str, i: int, start: float) -> Any:
    conn = db.connect(Path(home) / "cluster.db")
    time.sleep(max(0.0, start - time.time()))
    try:
        added = []
        for _ in range(3):
            added += graph.tick(conn).edges_added
        return {"ok": True, "added": added}
    except Exception:  # noqa: BLE001 - the test asserts there were none
        return {"crash": traceback.format_exc()}
    finally:
        conn.close()
