"""The event cursor (design 3.1): `--after N` returns `id > N` in order, with `next_after`"""

from cluster import db, events


def _append(conn, n: int) -> None:
    for i in range(n):
        with db.write(conn):
            events.append(conn, "learning", project="p", session_id="s-1", text=f"l{i}")


def test_cursor_replay_returns_each_event_once_in_order(conn):
    _append(conn, 25)
    cursor, seen = 0, []
    while True:
        page = events.read_after(conn, cursor, limit=7)
        if not page["events"]:
            assert page["next_after"] == cursor
            break
        seen += [e["id"] for e in page["events"]]
        cursor = page["next_after"]
    assert seen == list(range(1, 26))
    # replay from an older cursor: at-least-once, same events again
    again = events.read_after(conn, 20, limit=100)["events"]
    assert [e["id"] for e in again] == [21, 22, 23, 24, 25]
    assert again[0]["text"] == "l20"


def test_event_envelope(conn):
    _append(conn, 1)
    e = events.read_after(conn, 0)["events"][0]
    assert {"id", "ts", "contract", "type", "project", "order_id", "cluster_id"} <= set(e)
    assert e["contract"] == 1 and e["type"] == "learning" and e["session_id"] == "s-1"


def test_limit_is_clamped(conn):
    _append(conn, 3)
    assert len(events.read_after(conn, 0, limit=0)["events"]) == 1
    assert len(events.read_after(conn, 0, limit=10**6)["events"]) == 3
