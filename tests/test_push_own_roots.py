"""`cluster push` refuses an agy order whose repository tracks agy's own customization roots
(`pushtree`, `VendorFacts.own_roots`; issue #163 item 2): `vendor_files_in_tree`, exit 1, the
paths named, no order and no session. Other vendors' roots (`.claude/skills`) and other
vendors' orders are not refused here. A tree that cannot be fetched skips the check with a
warning on stderr"""

import json

import pytest
from gitfix import commit_to, git, make_remote
from supfix import make

from cluster import gitcmd, harness, interrupt, pushtree
from cluster.cli import main

AGY = "agy"
DEFAULT = "trunk"


def _push(capsys, order_id="o-1", *extra):
    """`cluster push` in process: (exit code, the printed object, stderr)"""
    capsys.readouterr()
    code = main(["push", "--order-id", order_id, "--project", "p", "--repo", "acme/app",
                 "--default-branch", DEFAULT, "--title", f"title {order_id}", "--brief",
                 "do it", "--ci-check", "ci", *extra, "--json"])
    cap = capsys.readouterr()
    lines = cap.out.strip().splitlines()
    assert len(lines) == 1, lines
    return code, json.loads(lines[0]), cap.err


@pytest.fixture
def remote(tmp_path, monkeypatch):
    """`acme/app` as the source every push and clone reads (`CLUSTER_REPO_SOURCE`)"""
    monkeypatch.setenv("CLUSTER_REPO_SOURCE", str(tmp_path / "remotes" / "{repo}.git"))
    return make_remote(tmp_path / "remotes" / "acme" / "app.git", DEFAULT)


def _orders(conn):
    return [r["order_id"] for r in conn.execute("SELECT order_id FROM orders")]


def _rejected(conn):
    return [json.loads(r["payload"])["reason"] for r in conn.execute(
        "SELECT payload FROM events WHERE type = 'rejected' ORDER BY id")]


def test_own_roots_come_from_the_vendor_facts():
    facts = harness.VENDOR_FACTS[AGY]
    assert facts.own_roots == (".agents", ".agent", "_agents", "_agent", ".gemini/skills")
    assert set(facts.own_roots) <= set(facts.tree_roots)
    assert ".claude/skills" not in facts.own_roots and ".cursor/skills" not in facts.own_roots
    assert pushtree.VENDORS == (AGY,)


def test_an_agy_push_of_a_repo_tracking_agents_is_refused_and_nothing_starts(
        conn, cli, fake_claude, fake_agy, fake_gh, tmp_path, monkeypatch, capsys):
    w = make(conn, cli, fake_claude, fake_gh, tmp_path)
    monkeypatch.setenv("CLUSTER_REPO_SOURCE", str(w.bare))
    commit_to(w.bare, DEFAULT, ".agents/x", "an agy customization\n")
    code, out = w.cli("push", "--order-id", "o-1", "--project", "p", "--repo", "acme/app",
                      "--default-branch", DEFAULT, "--title", "t", "--brief", "b",
                      "--ci-check", "ci", "--vendor", AGY)
    assert code == 1
    assert out["error"] == "vendor_files_in_tree" and out["ok"] is False
    assert out["paths"] == [".agents"] and out["files"] == [".agents/x"]
    assert ".agents/x" in out["detail"] and out["vendor"] == AGY
    assert _orders(conn) == [] and _rejected(conn) == ["vendor_files_in_tree"]
    code, out = w.cli("release", "o-1", "--command-id", "c-1")
    assert code == 1 and out["error"] == "unknown_order"
    for _ in range(3):
        w.tick()
    assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
    assert fake_agy.calls() == []


@pytest.mark.parametrize("path, root", [
    (".agent/x", ".agent"), ("_agents/x", "_agents"), ("_agent/x", "_agent"),
    (".gemini/skills/s/SKILL.md", ".gemini/skills"), (".Agents/x", ".Agents"),
    (".agents", ".agents")])
def test_every_own_root_is_refused_as_tracked(remote, conn, capsys, path, root):
    commit_to(remote, DEFAULT, path, "x\n")
    code, out, err = _push(capsys, "o-1", "--vendor", AGY)
    assert (code, out["error"], out["paths"]) == (1, "vendor_files_in_tree", [root])
    assert path in out["files"] and path in out["detail"] and err == ""
    assert _orders(conn) == []


def test_many_files_are_counted_past_the_named_ones(remote, conn, capsys):
    for i in range(pushtree.MAX_NAMED_FILES + 3):
        commit_to(remote, DEFAULT, f".agents/f{i:02d}", "x\n")
    code, out, _ = _push(capsys, "o-1", "--vendor", AGY)
    assert code == 1 and len(out["files"]) == pushtree.MAX_NAMED_FILES + 3
    assert "and 3 more" in out["detail"]


@pytest.mark.parametrize("path", [".claude/skills/x/SKILL.md", ".cursor/skills/x/SKILL.md",
                                  ".gemini/settings.json", "docs/.agents/x"])
def test_other_vendors_roots_push_fine_on_agy(remote, conn, capsys, path):
    commit_to(remote, DEFAULT, path, "x\n")
    code, out, err = _push(capsys, "o-1", "--vendor", AGY)
    assert code == 0 and out["state"] == "held", out
    assert err == "" and _orders(conn) == ["o-1"]


@pytest.mark.parametrize("extra", [(), ("--vendor", "claude"), ("--vendor", "codex")])
def test_the_same_repo_pushes_fine_on_another_vendor(remote, conn, capsys, monkeypatch, extra):
    def no_fetch(*_a, **_k):
        raise AssertionError("a non-agy push reads no tree")

    commit_to(remote, DEFAULT, ".agents/x", "x\n")
    monkeypatch.setattr(pushtree, "own_roots_check", no_fetch)
    code, out, err = _push(capsys, "o-1", *extra)
    assert code == 0 and out["state"] == "held", out
    assert err == "" and _orders(conn) == ["o-1"]


def test_the_refusal_is_not_replayed_once_the_root_is_gone(remote, conn, capsys, tmp_path):
    commit_to(remote, DEFAULT, ".agents/x", "x\n")
    assert _push(capsys, "o-1", "--vendor", AGY)[0] == 1
    work = tmp_path / "work"
    git("clone", "-q", "-b", DEFAULT, str(remote), str(work))
    git("rm", "-q", "-r", ".agents", cwd=work)
    git("commit", "-q", "-m", "drop .agents", cwd=work)
    git("push", "-q", "origin", f"HEAD:refs/heads/{DEFAULT}", cwd=work)
    code, out, _ = _push(capsys, "o-1", "--vendor", AGY)
    assert code == 0 and out["state"] == "held" and "duplicate" not in out
    code, out, _ = _push(capsys, "o-1", "--vendor", AGY)  # the replay reads no tree
    assert code == 0 and out["duplicate"] is True


def test_an_unreachable_repo_skips_the_check_with_a_warning(conn, capsys):
    # conftest's CLUSTER_REPO_SOURCE: a local path that does not exist
    code, out, err = _push(capsys, "o-1", "--vendor", AGY)
    assert code == 0 and out["state"] == "held", out
    lines = err.strip().splitlines()
    assert len(lines) == 1
    assert lines[0].startswith(f"cluster push: warning: {AGY} own-roots check skipped"
                               " (unreachable):")
    assert _orders(conn) == ["o-1"]


def test_a_missing_default_branch_skips_the_check_with_a_warning(remote, conn, capsys):
    code, out, err = _push(capsys, "o-1", "--vendor", AGY, "--default-branch", "nope")
    assert code == 0, out
    assert "own-roots check skipped (unreachable)" in err and "refs/heads/nope" in err


@pytest.mark.parametrize("code, stderr, why", [
    (interrupt.TIMED_OUT, "timed out after 30 s", "timeout"),
    (128, "fatal: could not read Username for 'https://github.com': terminal prompts"
          " disabled", "auth"),
    (128, "remote: Permission denied", "auth"),
    (128, "fatal: unable to access: Could not resolve host: github.com", "unreachable")])
def test_a_failed_fetch_says_why(monkeypatch, code, stderr, why):
    real = gitcmd.run

    def run(*args, **kw):
        if args[0] == "fetch":
            raise gitcmd.GitError(list(args), code, stderr)
        return real(*args, **kw)

    monkeypatch.setattr(gitcmd, "run", run)
    tree = pushtree.own_roots_check(AGY, "acme/app", DEFAULT)
    assert (tree.roots, tree.skipped) == ([], why)
    assert f"skipped ({why})" in tree.warning(AGY) and "\n" not in tree.warning(AGY)
