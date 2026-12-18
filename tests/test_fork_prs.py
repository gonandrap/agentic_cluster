"""Only a PR whose head is a branch of the repository itself is the cluster's

`gh pr list --head <branch>` matches a same-named branch in any fork too. The final PR is
adopted, settled (merged, closed) and edited only when GitHub reports `isCrossRepository`
false and the head owner is the repository's owner; a task's PR is held to the same rule at
`delivered` and at merge; a missing field counts as not the cluster's.
"""

import json
from typing import Any

import pytest
from queue_fix import BRANCH, DEFAULT, OID, REPO, World, complete, world

from cluster import commands_apply, db, delivery, ghcmd
from cluster.errors import VerbError


@pytest.fixture
def w(conn, tmp_path, fake_gh) -> World:
    return world(conn, tmp_path, fake_gh)


def _fork_pr(w: World, head: str, base: str, **origin: Any) -> int:
    """A PR from a fork's branch named `head`: the fake resolves its head in the base
    repository, so it carries the very same head sha as the cluster's branch"""
    origin = origin or {"isCrossRepository": True, "headRepositoryOwner": {"login": "someone"}}
    with w.gh.state.data() as data:
        prs = data["prs"].setdefault(REPO, [])
        number = max((p["number"] for p in prs), default=0) + 1
        prs.append({"number": number, "title": "fork title", "body": "fork body",
                    "baseRefName": base, "headRefName": head, "state": "OPEN",
                    "isDraft": False, "mergeCommit": None,
                    "url": f"https://github.example/{REPO}/pull/{number}", **origin})
    return number


def _set(w: World, number: int, **fields: Any) -> None:
    with w.gh.state.data() as data:
        for p in data["prs"][REPO]:
            if p["number"] == number:
                p.update(fields)


def _edits(w: World, number: int) -> list[list[str]]:
    return [c["argv"] for c in w.gh.calls()
            if c["argv"][:3] == ["pr", "edit", str(number)]]


def _to_ready(w: World) -> None:
    complete(w)
    w.drive(lambda: w.order()["state"] == "ready_for_main", rounds=40)


# -- ghcmd: the one filter and its fail-closed reading


@pytest.mark.parametrize("pr,ok", [
    ({"isCrossRepository": False, "headRepositoryOwner": {"login": "acme"}}, True),
    ({"isCrossRepository": False, "headRepositoryOwner": {"login": "ACME"}}, True),
    ({"isCrossRepository": True, "headRepositoryOwner": {"login": "acme"}}, False),
    ({"isCrossRepository": False, "headRepositoryOwner": {"login": "acme-x"}}, False),
    ({"isCrossRepository": False, "headRepositoryOwner": {"login": "xacme"}}, False),
    ({"isCrossRepository": False}, False),
    ({"headRepositoryOwner": {"login": "acme"}}, False),
    ({"isCrossRepository": None, "headRepositoryOwner": {"login": "acme"}}, False),
    ({"isCrossRepository": "false", "headRepositoryOwner": {"login": "acme"}}, False),
    ({"isCrossRepository": False, "headRepositoryOwner": None}, False),
    ({"isCrossRepository": False, "headRepositoryOwner": {"login": ""}}, False),
    ({}, False)])
def test_same_repo_is_true_only_for_a_head_in_the_repository_itself(pr, ok):
    assert ghcmd.same_repo(REPO, pr) is ok


def test_list_prs_keeps_only_heads_in_the_repository_and_asks_for_the_fields(monkeypatch):
    seen: list[list[str]] = []
    listed = [
        {"number": 1, "headRefName": "h", "baseRefName": "b", "isCrossRepository": True,
         "headRepositoryOwner": {"login": "someone"}},
        {"number": 2, "headRefName": "h", "baseRefName": "b"},  # the fields missing
        {"number": 3, "headRefName": "h", "baseRefName": "b", "isCrossRepository": False,
         "headRepositoryOwner": {"login": "acme"}}]

    def fake(argv, *, repo, ok_codes=(0,)):
        seen.append(list(argv))
        return listed

    monkeypatch.setattr(ghcmd, "json_call", fake)
    assert [p["number"] for p in ghcmd.list_prs(REPO, head="h", base="b")] == [3]
    assert "isCrossRepository,headRepositoryOwner" in seen[0][-1]


def test_view_always_asks_for_the_origin_fields(monkeypatch):
    seen: list[list[str]] = []
    monkeypatch.setattr(ghcmd, "json_call",
                        lambda argv, *, repo, ok_codes=(0,): seen.append(list(argv)) or {})
    ghcmd.view(REPO, 7, "number,state")
    ghcmd.view(REPO, 7)
    assert seen[0][-1] == "number,state,isCrossRepository,headRepositoryOwner"
    assert seen[1][-1].count("isCrossRepository") == 1


# -- the PR to the default branch


def test_a_fork_pr_with_the_cluster_branch_name_is_not_adopted_and_its_own_is_opened(w):
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    fork = _fork_pr(w, BRANCH, DEFAULT)
    _to_ready(w)
    own = int(w.order()["main_pr"])
    assert own != fork
    assert w.pr(own)["headRefName"] == BRANCH and not w.pr(own).get("isCrossRepository")
    assert w.pr(fork)["headRefOid"] == w.pr(own)["headRefOid"]  # the same head sha
    assert (w.pr(fork)["title"], w.pr(fork)["body"]) == ("fork title", "fork body")
    assert _edits(w, fork) == []
    assert w.pr_row(fork) is None


def test_an_existing_own_pr_is_still_adopted_beside_a_fork_pr(w):
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    fork = _fork_pr(w, BRANCH, DEFAULT)
    own = w.open_pr(BRANCH, base=DEFAULT, title="opened before")
    _to_ready(w)
    assert int(w.order()["main_pr"]) == own
    creates = [c for c in w.gh.calls() if c["argv"][:2] == ["pr", "create"]
               and f"--base={DEFAULT}" in c["argv"]]
    assert creates == []
    assert _edits(w, fork) == []


@pytest.mark.parametrize("fork_state", ["CLOSED", "MERGED"])
def test_a_recorded_fork_pr_settles_nothing_and_the_order_opens_its_own(w, fork_state):
    """An order that adopted a fork's PR before this rule: a read drops it, and its close or
    merge neither cancels nor merges the order"""
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    _to_ready(w)
    own = int(w.order()["main_pr"])
    _set(w, own, state="CLOSED")  # out of the way: the order must open a new one
    fork = _fork_pr(w, BRANCH, DEFAULT)
    with db.write(w.conn):
        w.conn.execute("UPDATE orders SET main_pr = ? WHERE order_id = ?", (fork, OID))
    _set(w, fork, state=fork_state,
         mergeCommit={"oid": w.head(DEFAULT)} if fork_state == "MERGED" else None)
    w.tick(advance=400)
    assert w.order()["state"] == "finishing" and w.order()["main_pr"] is None
    assert w.order()["reason"] == "foreign_pr"
    w.drive(lambda: w.order()["state"] == "ready_for_main", rounds=40)
    new = int(w.order()["main_pr"])
    assert new not in (own, fork) and not w.pr(new).get("isCrossRepository")
    assert w.events("merged") == []
    assert _edits(w, fork) == []


def test_a_recorded_pr_whose_read_lacks_the_origin_fields_is_not_acted_on(w, monkeypatch):
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    _to_ready(w)
    own = int(w.order()["main_pr"])
    real = ghcmd.view

    def bare(repo, number, fields=ghcmd.PR_FIELDS):
        v = real(repo, number, fields)
        v.pop("isCrossRepository", None)
        return v

    monkeypatch.setattr(ghcmd, "view", bare)
    _set(w, own, state="CLOSED")
    w.tick(advance=400)
    assert w.order()["state"] == "finishing" and w.order()["main_pr"] is None


def test_feedback_merged_is_refused_for_a_fork_pr():
    order = {"order_id": OID, "state": "ready_for_main", "main_pr": 9, "repo": REPO,
             "default_branch": DEFAULT, "project": "p"}
    view = {"state": "MERGED", "mergeCommit": {"oid": "abc"}, "isCrossRepository": True,
            "headRepositoryOwner": {"login": "someone"}}
    with pytest.raises(VerbError) as exc:
        commands_apply._feedback(None, order, {"kind": "merged"}, view, 1.0, "c-1")  # type: ignore[arg-type]
    assert exc.value.error == "not_merged"


# -- a task's PR


def test_delivered_refuses_a_pr_whose_head_is_in_a_fork():
    target = {"repo": REPO, "base": BRANCH, "head": "work/x/t-1"}
    view = {"number": 4, "state": "OPEN", "baseRefName": BRANCH, "headRefName": "work/x/t-1"}
    with pytest.raises(VerbError) as exc:
        delivery.check_pr({**view, "isCrossRepository": True,
                           "headRepositoryOwner": {"login": "someone"}}, 4, target)
    assert exc.value.error == "pr_mismatch"
    with pytest.raises(VerbError):
        delivery.check_pr(view, 4, target)  # the fields missing
    delivery.check_pr({**view, "isCrossRepository": False,
                       "headRepositoryOwner": {"login": "acme"}}, 4, target)
    assert "isCrossRepository" in delivery.PR_FIELDS


def test_a_task_pr_in_a_fork_is_refused_at_merge(w):
    branch = w.add_task("t-00000001")
    w.commit(branch, {"one.txt": "1\n"}, start=BRANCH, message="t-00000001")
    fork = _fork_pr(w, branch, BRANCH)
    w.deliver("t-00000001", fork)
    for _ in range(15):
        for p in w.gh.prs(REPO):
            if p["state"] == "OPEN" and p["headRefOid"]:
                w.gh.set_checks(p["headRefOid"], {"ci": "SUCCESS"})
        for (n,) in w.conn.execute("SELECT number FROM prs WHERE order_id = ? AND"
                                   " review_state = 'assigned'", (OID,)).fetchall():
            w.approve(n)
        w.tick()
    merges = [c["argv"] for c in w.gh.calls() if c["argv"][:2] == ["pr", "merge"]]
    assert merges == []
    assert w.pr(fork)["state"] == "OPEN"
    assert w.task("t-00000001")["state"] != "integrated"
    assert any("not a branch of" in json.dumps(dict(r)) for r in w.conn.execute(
        "SELECT payload FROM events WHERE order_id = ?", (OID,))) or any(
        "not a branch of" in m for m in w.messages())

