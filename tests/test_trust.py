"""Trust in the user's Claude config (design 3.3): atomic, other keys kept, recorded in `trust`"""

import json
import multiprocessing
import os
import subprocess
import threading
import time

import pytest
from gitfix import order

from cluster import db, layout, trust
from cluster.errors import VerbError

FIXTURE = {
    "numStartups": 42,
    "theme": "dark",
    "oauthAccount": {"emailAddress": "redacted", "nested": {"keep": [1, 2, 3]}},
    "projects": {
        "/somewhere/else": {"hasTrustDialogAccepted": True, "allowedTools": ["Bash"]},
    },
    "someFutureKey": {"unknown": True},
}


@pytest.fixture
def cfg(tmp_path):
    path = tmp_path / "claude.json"
    path.write_text(json.dumps(FIXTURE, indent=2))
    path.chmod(0o600)
    return path


@pytest.fixture
def dirs(conn):
    order(conn)
    root = layout.cluster_dir("k-0000000a")
    made = [root / "clone", root / "wt" / "t-0000000b"]
    for d in made:
        d.mkdir(parents=True)
    return made


def rows(conn):
    return [tuple(r) for r in conn.execute("SELECT path, order_id FROM trust ORDER BY path")]


def without_projects(data):
    return {k: v for k, v in data.items() if k != "projects"}


def test_trust_and_untrust_keep_every_other_key(conn, cfg, dirs):
    paths = trust.trust_dirs(conn, "o-1", dirs, config=cfg)
    data = json.loads(cfg.read_text())
    assert without_projects(data) == without_projects(FIXTURE)
    assert data["projects"]["/somewhere/else"] == FIXTURE["projects"]["/somewhere/else"]
    for p in paths:
        assert data["projects"][p] == {"hasTrustDialogAccepted": True}
        assert trust.is_trusted(p, config=cfg)
    assert rows(conn) == sorted((p, "o-1") for p in paths)
    assert cfg.stat().st_mode & 0o777 == 0o600
    # Claude Code adds its own keys under the entry once a session ran there
    data["projects"][paths[0]]["lastCost"] = 0.5
    cfg.write_text(json.dumps(data))

    assert trust.untrust(conn, "o-1", config=cfg) == sorted(paths)
    after = json.loads(cfg.read_text())
    assert without_projects(after) == without_projects(FIXTURE)
    assert after["projects"] == {**FIXTURE["projects"], paths[0]: {"lastCost": 0.5}}
    assert rows(conn) == []
    assert not [f for f in cfg.parent.iterdir() if ".cluster-" in f.name]


def test_trust_is_idempotent_and_skips_a_no_op_write(conn, cfg, dirs):
    trust.trust_dirs(conn, "o-1", dirs, config=cfg)
    before = cfg.stat()
    trust.trust_dirs(conn, "o-1", dirs, config=cfg)
    assert cfg.stat().st_ino == before.st_ino and cfg.stat().st_mtime_ns == before.st_mtime_ns
    assert trust.untrust(conn, "o-1", config=cfg)
    assert trust.untrust(conn, "o-1", config=cfg) == []


def test_a_missing_config_is_created(conn, tmp_path, dirs):
    cfg = tmp_path / "fresh" / ".claude.json"
    trust.trust_dirs(conn, "o-1", dirs[:1], config=cfg)
    assert json.loads(cfg.read_text()) == {
        "projects": {os.path.realpath(dirs[0]): {"hasTrustDialogAccepted": True}}}


def test_the_default_path_follows_claude_config_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cc"))
    assert trust.config_path() == tmp_path / "cc" / ".claude.json"
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert trust.config_path() == tmp_path / "home" / ".claude.json"


def test_a_symlinked_config_is_written_through(conn, cfg, dirs, tmp_path):
    link = tmp_path / "link.json"
    link.symlink_to(cfg)
    trust.trust_dirs(conn, "o-1", dirs[:1], config=link)
    assert link.is_symlink()
    assert trust.is_trusted(dirs[0], config=cfg)


def test_only_cluster_directories_are_trusted(conn, cfg, dirs, tmp_path):
    for bad in (tmp_path, layout.clusters_dir(), "/"):
        with pytest.raises(VerbError):
            trust.trust_dirs(conn, "o-1", [bad], config=cfg)
    assert json.loads(cfg.read_text()) == FIXTURE


def test_another_orders_path_is_refused(conn, cfg, dirs):
    order(conn, "o-2", "k-0000000c")
    trust.trust_dirs(conn, "o-1", dirs[:1], config=cfg)
    with pytest.raises(VerbError) as e:
        trust.trust_dirs(conn, "o-2", dirs[:1], config=cfg)
    assert e.value.error == "trust_conflict"


@pytest.mark.parametrize("text", ["{not json", "[1, 2]", '{"projects": []}'])
def test_a_config_it_cannot_read_is_left_untouched(conn, tmp_path, dirs, text):
    cfg = tmp_path / "claude.json"
    cfg.write_text(text)
    with pytest.raises(trust.TrustError):
        trust.trust_dirs(conn, "o-1", dirs, config=cfg)
    assert cfg.read_text() == text


def _foreign_write(path, key, value):
    data = json.loads(path.read_text())
    data[key] = value
    path.write_text(json.dumps(data, indent=4))


def test_a_writer_landing_between_read_and_rename_is_not_clobbered(conn, cfg, dirs,
                                                                    monkeypatch):
    """Claude Code writes the same file without our lock: the bytes are compared again right
    before the rename and the read-modify-write starts over on the newer file"""
    real, calls = trust._replace, []

    def racing(path, data, expected):
        if not calls:
            calls.append(1)
            _foreign_write(path, "writtenByClaudeCode", 1)
        return real(path, data, expected)

    monkeypatch.setattr(trust, "_replace", racing)
    trust.trust_dirs(conn, "o-1", dirs, config=cfg)
    data = json.loads(cfg.read_text())
    assert data["writtenByClaudeCode"] == 1
    assert all(trust.is_trusted(d, config=cfg) for d in dirs)


def test_a_writer_that_never_stops_makes_it_give_up_not_clobber(conn, cfg, dirs,
                                                                 monkeypatch):
    real, n = trust._replace, [0]

    def always_racing(path, data, expected):
        n[0] += 1
        _foreign_write(path, "counter", n[0])
        return real(path, data, expected)

    monkeypatch.setattr(trust, "_replace", always_racing)
    monkeypatch.setattr(trust, "DEADLINE_S", 0.3)  # retried for a time, not a count
    t0 = time.monotonic()
    with pytest.raises(trust.TrustError):
        trust.trust_dirs(conn, "o-1", dirs, config=cfg)
    assert 0.3 <= time.monotonic() - t0 < 3.0 and n[0] > 1
    assert json.loads(cfg.read_text())["counter"] == n[0]  # the racer's last write stands
    assert not any(trust.is_trusted(d, config=cfg) for d in dirs)


def test_a_half_written_file_is_retried_not_refused(conn, cfg, dirs):
    whole = cfg.read_text()
    cfg.write_text(whole[: len(whole) // 2])  # another writer is mid-write

    def finish():
        time.sleep(0.03)
        cfg.write_text(whole)

    t = threading.Thread(target=finish)
    t.start()
    trust.trust_dirs(conn, "o-1", dirs, config=cfg)
    t.join()
    data = json.loads(cfg.read_text())
    assert without_projects(data) == without_projects(FIXTURE)
    assert all(trust.is_trusted(d, config=cfg) for d in dirs)


def test_ensure_trusted_re_adds_an_entry_an_old_copy_dropped(conn, cfg, dirs):
    old = cfg.read_text()
    paths = trust.trust_dirs(conn, "o-1", dirs, config=cfg)
    assert trust.ensure_trusted(conn, "o-1", config=cfg) == []
    cfg.write_text(old)  # a writer that read before us saves its copy after us
    assert trust.ensure_trusted(conn, "o-1", dirs[:1], config=cfg) == paths[:1]
    assert trust.ensure_trusted(conn, "o-1", config=cfg) == paths[1:]
    assert all(trust.is_trusted(d, config=cfg) for d in dirs)
    assert without_projects(json.loads(cfg.read_text())) == without_projects(FIXTURE)


def _in_place_writer(cfg, stop, key):
    """Writes the file in place, in two chunks: other readers can see it half-written"""
    n = 0
    while not stop.is_set():
        try:
            data = json.loads(cfg.read_text())
        except ValueError:
            time.sleep(0.001)
            continue
        n += 1
        data[key] = n
        text = json.dumps(data)
        with open(cfg, "w") as f:
            f.write(text[: len(text) // 2])
            f.flush()
            time.sleep(0.002)
            f.write(text[len(text) // 2:])
        time.sleep(0.02)  # a write every ~20 ms: far busier than Claude Code
    return n


def _rename_writer(cfg, stop, key):
    n = 0
    while not stop.is_set():
        try:
            data = json.loads(cfg.read_text())
        except ValueError:
            time.sleep(0.001)
            continue
        n += 1
        data[key] = n
        tmp = cfg.with_name(".rename-writer.tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, cfg)
        time.sleep(0.02)


def test_an_existing_empty_file_is_a_writer_mid_write_never_an_empty_config(
        conn, cfg, dirs, monkeypatch):
    """The in-place writer below truncates before it writes. If both our read and our check
    before the rename land in that window, an empty read taken as `{}` would put a
    projects-only file over the config and drop every other key (seen once as a flaky
    `numStartups` failure of the threaded test). Deterministic: the window held open."""
    monkeypatch.setattr(trust, "DEADLINE_S", 0.1)
    cfg.write_text("")
    with pytest.raises(trust.TrustError, match="is empty"):
        trust.trust_dirs(conn, "o-1", dirs[:1], config=cfg)
    assert cfg.read_text() == ""  # left untouched
    # the writer finishes: the next attempt keeps its keys
    cfg.write_text(json.dumps(FIXTURE))
    trust.trust_dirs(conn, "o-1", dirs[:1], config=cfg)
    assert without_projects(json.loads(cfg.read_text())) == without_projects(FIXTURE)


def test_a_missing_config_is_still_created(conn, tmp_path, dirs):
    cfg = tmp_path / "absent.json"
    trust.trust_dirs(conn, "o-1", dirs[:1], config=cfg)
    assert trust.is_trusted(dirs[0], config=cfg)


@pytest.mark.serial  # races two timed writers; see the README's "Running tests"
def test_trust_alongside_an_in_place_writer_and_a_rename_writer(conn, cfg, dirs):
    """Neither writer takes our lock. Our writes never fail on their half-written files, the
    file stays valid JSON, and after they stop `ensure_trusted` restores anything an old copy
    dropped"""
    stop = threading.Event()
    writers = [threading.Thread(target=_in_place_writer, args=(cfg, stop, "inPlace")),
               threading.Thread(target=_rename_writer, args=(cfg, stop, "renamed"))]
    for w in writers:
        w.start()
    try:
        extra = [layout.cluster_dir("k-0000000a") / "wt" / f"t-0000{i:04x}" for i in range(16, 31)]
        for d in [*dirs, *extra]:
            trust.trust_dirs(conn, "o-1", [d], config=cfg)
    finally:
        stop.set()
        for w in writers:
            w.join()
    trust.ensure_trusted(conn, "o-1", config=cfg)
    data = json.loads(cfg.read_text())
    assert all(trust.is_trusted(d, config=cfg) for d in [*dirs, *extra])
    assert data["numStartups"] == 42 and data["oauthAccount"] == FIXTURE["oauthAccount"]
    assert len([r for r in rows(conn)]) == 2 + 15


def _trust_many(home: str, cfg: str, order_id: str, names: list[str]) -> None:
    os.environ["CLUSTER_HOME"] = home
    conn = db.connect()
    for name in names:
        d = layout.cluster_dir(order_id.replace("o-", "k-0000000")) / "wt" / name
        trust.trust_dirs(conn, order_id, [d], config=cfg)  # type: ignore[arg-type]
    conn.close()


def test_concurrent_cluster_processes_lose_no_entry(conn, cfg, cluster_home):
    order(conn, "o-a", "k-0000000a")
    order(conn, "o-b", "k-0000000b")
    names = [f"t-0000{i:04x}" for i in range(15)]
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_trust_many, args=(str(cluster_home), str(cfg), o, names))
             for o in ("o-a", "o-b")]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    data = json.loads(cfg.read_text())
    assert without_projects(data) == without_projects(FIXTURE)
    assert len(data["projects"]) == 1 + 2 * len(names)
    assert len(rows(conn)) == 2 * len(names)


def test_a_crash_after_the_row_before_the_write_is_finished_by_a_rerun(conn, cfg, dirs,
                                                                        monkeypatch):
    def crash(*_a, **_k):
        raise OSError("crashed")

    with monkeypatch.context() as m:
        m.setattr(trust, "_update", crash)
        with pytest.raises(OSError):
            trust.trust_dirs(conn, "o-1", dirs, config=cfg)
    assert len(rows(conn)) == 2 and not trust.is_trusted(dirs[0], config=cfg)
    trust.trust_dirs(conn, "o-1", dirs, config=cfg)
    assert all(trust.is_trusted(d, config=cfg) for d in dirs)
    # and a crash before the rows go leaves rows a rerun of untrust acts on
    with monkeypatch.context() as m:
        m.setattr(db, "write", crash)
        with pytest.raises(OSError):
            trust.untrust(conn, "o-1", config=cfg)
    assert len(rows(conn)) == 2
    assert trust.untrust(conn, "o-1", config=cfg)
    assert rows(conn) == []


def test_the_fake_claude_refuses_an_untrusted_clone_then_starts_after_trust(
        conn, fake_claude, tmp_path):
    from gitfix import new_cluster
    _, made = new_cluster(conn, tmp_path, config=tmp_path / "unused.json")
    argv = ["claude", "--bg", "-n", "k-0000000a-lead-lead-1", "--", "hello"]
    p = subprocess.run(argv, cwd=made.path, capture_output=True, text=True)
    assert p.returncode != 0 and "Workspace not trusted" in p.stderr
    cfg = trust.config_path()  # the fake reads $CLAUDE_CONFIG_DIR/.claude.json, as Claude does
    trust.trust_dirs(conn, "o-1", [made.path], config=cfg)
    p = subprocess.run(argv, cwd=made.path, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    trust.untrust(conn, "o-1", config=cfg)
    p = subprocess.run([*argv[:3], "k-0000000a-lead-lead-2", *argv[4:]], cwd=made.path,
                       capture_output=True, text=True)
    assert p.returncode != 0 and "Workspace not trusted" in p.stderr
