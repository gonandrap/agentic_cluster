"""Trust in the user's Claude config (design 3.3): atomic, other keys kept, recorded in `trust`"""

import json
import multiprocessing
import os
import subprocess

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


def test_a_writer_landing_between_read_and_rename_is_not_clobbered(conn, cfg, dirs,
                                                                    monkeypatch):
    """Claude Code writes the same file without our lock: the change is detected before the
    rename and the read-modify-write starts again on the newer file"""
    real_read, calls = trust._read, []

    def racing_read(path):
        data = real_read(path)
        if not calls:
            calls.append(1)
            other = real_read(path)
            other["writtenByClaudeCode"] = 1
            path.write_text(json.dumps(other, indent=4))
        return data

    monkeypatch.setattr(trust, "_read", racing_read)
    trust.trust_dirs(conn, "o-1", dirs, config=cfg)
    data = json.loads(cfg.read_text())
    assert data["writtenByClaudeCode"] == 1
    assert all(trust.is_trusted(d, config=cfg) for d in dirs)


def test_a_writer_that_never_stops_makes_it_give_up_not_clobber(conn, cfg, dirs,
                                                                 monkeypatch):
    real_read = trust._read

    def always_racing(path):
        data = real_read(path)
        other = real_read(path)
        other["counter"] = other.get("counter", 0) + 1
        path.write_text(json.dumps(other))
        return data

    monkeypatch.setattr(trust, "_read", always_racing)
    with pytest.raises(trust.TrustError):
        trust.trust_dirs(conn, "o-1", dirs, config=cfg)
    assert json.loads(cfg.read_text())["counter"] == trust.ATTEMPTS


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
