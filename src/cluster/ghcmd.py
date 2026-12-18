# cluster hook protocol 1
"""Every `gh` call the merge queue makes, through one thin wrapper (design 3.10)

- argv only, never a shell; `--repo <owner/name>` is always added here and may not be passed in;
- JSON output parsed here (`json_call`, `view`, `list_prs`, `merge_methods`);
- every call has a timeout (`TIMEOUT_S`), and transient failures (rate limits, 5xx, a network
  timeout GitHub reports) are retried with backoff (`SLEEP` is patchable) only while the call's
  total budget (`TOTAL_S`, below the queue's 900 s lease) lasts; a call this wrapper had to kill
  is not retried;
- hard-coded refusals (`Refused`, raised before anything runs): a `pr merge` built anywhere but
  `merge_pr`; a `merge_pr` whose base is the default branch, or is not exactly the integration
  branch it was told, or that has no `--match-head-commit`; a `pr close` built anywhere but
  `close_pr`, which closes only a PR based on the integration branch and never the PR to the
  default branch; any `pr edit` of a PR's base; any `api` call that is not a plain GET read;
  and any command not on the list below.

`merge_pr` reads the PR first and checks its base: GitHub's `--match-head-commit` binds the
head, not the base, so a base edited between that read and the merge is not caught here. No
cluster session can edit a base to anything but its own cluster branch (design 3.7).
"""

import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

from . import harness, interrupt

#: (group, command) pairs this wrapper runs
ALLOWED = frozenset({("pr", "view"), ("pr", "list"), ("pr", "checks"), ("pr", "create"),
                     ("pr", "edit"), ("pr", "update-branch"), ("pr", "close"),
                     ("pr", "merge"), ("repo", "view"), ("api", "")})
RETRYABLE = ("rate limit", "secondary rate", "http 500", "http 502", "http 503", "http 504",
             "timed out", "timeout", "connection reset", "eof", "temporarily unavailable")
RETRIES = 4
BACKOFF_S = 2.0
#: One attempt's limit, and the whole call's (attempts and backoff), both under the lease
TIMEOUT_S = 120.0
TOTAL_S = 600.0
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
MERGE_METHODS = {"squash": "--squash", "merge": "--merge"}

#: Patched by tests; the backoff between retries, and the clock the budget is measured on
SLEEP: Callable[[float], None] = time.sleep
CLOCK: Callable[[], float] = time.monotonic


class Refused(RuntimeError):
    """A call this wrapper never builds; a bug in the caller, never retried"""


class GhError(RuntimeError):
    def __init__(self, argv: Sequence[str], code: int, stdout: str, stderr: str) -> None:
        super().__init__(f"gh {' '.join(argv[:3])} exited {code}: {stderr.strip()[:500]}")
        self.argv, self.code, self.stdout, self.stderr = list(argv), code, stdout, stderr

    @property
    def interrupted(self) -> bool:
        """gh did not finish (killed by a signal or after its time limit): its exit says
        nothing about the PR, so no caller reads it as a refusal; retry"""
        return interrupt.unknown(self.code)


def env() -> dict[str, str]:
    out = dict(harness.scrub_env(os.environ))
    out.pop("GH_REPO", None)  # the repository is always explicit
    out["GH_PROMPT_DISABLED"] = "1"
    out["NO_COLOR"] = "1"
    return out


def _check(argv: Sequence[str], repo: str, internal: bool) -> None:
    if not _REPO.match(repo or ""):
        raise Refused(f"bad repository {repo!r}")
    if not argv:
        raise Refused("empty gh call")
    group = argv[0]
    command = "" if group == "api" else (argv[1] if len(argv) > 1 else "")
    if (group, command) not in ALLOWED:
        raise Refused(f"gh {group} {command} is not a call the cluster makes")
    if any(a in ("--repo", "-R") or a.startswith("--repo=") for a in argv):
        raise Refused("--repo is added by the wrapper")
    if (group, command) == ("pr", "merge") and not internal:
        raise Refused("a merge is built only by merge_pr")
    if (group, command) == ("pr", "close") and not internal:
        raise Refused("a close is built only by close_pr")
    if (group, command) == ("pr", "edit") and any(
            a in ("--base", "-B") or a.startswith("--base=") for a in argv):
        raise Refused("the cluster never edits a PR's base")
    if group == "api":
        rest = list(argv[1:])
        if any(a in ("-f", "-F", "--field", "--raw-field", "--input") or
               a.startswith(("--field=", "--raw-field=", "--input=", "-f", "-F")) for a in rest):
            raise Refused("gh api with fields is a write")
        for i, a in enumerate(rest):
            if a in ("-X", "--method"):
                method = rest[i + 1] if i + 1 < len(rest) else ""
            elif a.startswith("--method="):
                method = a.split("=", 1)[1]
            elif a.startswith("-X"):
                method = a[2:]
            else:
                continue
            if method.upper() != "GET":
                raise Refused("gh api with a method other than GET")
        if any(a.lstrip("/").startswith("graphql") for a in rest):
            raise Refused("gh api graphql is a POST")


def _with_repo(argv: Sequence[str], repo: str) -> list[str]:
    if argv[0] == "api":
        return list(argv)  # api paths carry the repository themselves
    if tuple(argv[:2]) == ("repo", "view"):
        return [*argv[:2], repo, *argv[2:]]  # real gh: `repo view` has no --repo flag
    return [*argv[:2], "--repo", repo, *argv[2:]]


def _transient(p: subprocess.CompletedProcess[str]) -> bool:
    text = (p.stderr + p.stdout).lower()
    return any(t in text for t in RETRYABLE)


KILLED = "gh call killed after its time limit"


def run(argv: Sequence[str], *, repo: str, ok_codes: Sequence[int] = (0,),
        _internal: bool = False) -> subprocess.CompletedProcess[str]:
    """`gh <argv> --repo <repo>`; raises `GhError` on an exit outside `ok_codes` once retries
    of transient failures are spent or the call's `TOTAL_S` budget is"""
    _check(argv, repo, _internal)
    full = ["gh", *_with_repo(argv, repo)]
    deadline = CLOCK() + TOTAL_S
    attempt = 0
    while True:
        limit = min(TIMEOUT_S, deadline - CLOCK())
        if limit <= 0:
            raise GhError(full[1:], interrupt.TIMED_OUT, "",
                          f"{KILLED}: the call's {int(TOTAL_S)} s budget")
        try:
            p = subprocess.run(full, capture_output=True, text=True, env=env(), timeout=limit)
        except subprocess.TimeoutExpired:
            raise GhError(full[1:], interrupt.TIMED_OUT, "",
                          f"{KILLED} ({int(limit)} s)") from None
        if p.returncode in ok_codes:
            return p
        if interrupt.signalled(p.returncode):  # killed: never retried blindly, never a verdict
            raise GhError(full[1:], p.returncode, p.stdout, p.stderr)
        # a merge or a close is never retried blindly: the caller re-reads the PR first
        backoff = BACKOFF_S * (2 ** attempt)
        if (attempt < RETRIES and _transient(p) and argv[:2] not in (["pr", "merge"],
                                                                      ["pr", "close"])
                and CLOCK() + backoff < deadline):
            SLEEP(backoff)
            attempt += 1
            continue
        raise GhError(full[1:], p.returncode, p.stdout, p.stderr)


def json_call(argv: Sequence[str], *, repo: str, ok_codes: Sequence[int] = (0,)) -> Any:
    out = run(argv, repo=repo, ok_codes=ok_codes).stdout
    try:
        return json.loads(out) if out.strip() else None
    except ValueError as exc:
        raise GhError(list(argv), 0, out, f"not JSON: {exc}") from exc


#: Where a PR's head lives: every read of a PR carries them (`view`, `list_prs`)
ORIGIN_FIELDS = "isCrossRepository,headRepositoryOwner"

PR_FIELDS = ("number,state,url,title,body,baseRefName,headRefName,headRefOid,mergeCommit,"
             "statusCheckRollup," + ORIGIN_FIELDS)


def same_repo(repo: str, pr: dict[str, Any]) -> bool:
    """True only when GitHub says the PR's head is a branch of `repo` itself: not cross-
    repository and its head owner is `repo`'s owner (without case, as GitHub compares).
    A missing or malformed field is False: such a PR is never the cluster's"""
    owner = pr.get("headRepositoryOwner")
    login = owner.get("login") if isinstance(owner, dict) else None
    return (pr.get("isCrossRepository") is False and isinstance(login, str) and bool(login)
            and login.casefold() == repo.split("/")[0].casefold())


def _with_origin(fields: str) -> str:
    have = fields.split(",")
    return ",".join([*have, *(f for f in ORIGIN_FIELDS.split(",") if f not in have)])


def view(repo: str, number: int, fields: str = PR_FIELDS) -> dict[str, Any]:
    """The PR now; `headRefOid` and `statusCheckRollup` come from one read, so the checks are
    the checks of that exact head. `ORIGIN_FIELDS` are always read (`same_repo`)"""
    data = json_call(["pr", "view", str(int(number)), "--json", _with_origin(fields)],
                     repo=repo)
    if not isinstance(data, dict):
        raise GhError(["pr", "view"], 0, str(data), "unexpected output")
    return data


def list_prs(repo: str, *, head: str, base: str, state: str = "open") -> list[dict[str, Any]]:
    """The PRs from branch `head` of `repo` itself into `base`: `--head` matches a branch
    name in any fork too, so a PR whose head is elsewhere (`same_repo`) is left out"""
    data = json_call(["pr", "list", "--head", head, "--base", base, "--state", state,
                      "--json", "number,state,url,headRefName,baseRefName," + ORIGIN_FIELDS],
                     repo=repo)
    return [p for p in data or [] if p.get("headRefName") == head and
            p.get("baseRefName") == base and same_repo(repo, p)]


def merge_methods(repo: str) -> dict[str, bool]:
    """What the repository allows: `{"squash", "merge", "rebase"}` to bool"""
    data = json_call(["repo", "view", "--json",
                      "squashMergeAllowed,mergeCommitAllowed,rebaseMergeAllowed"], repo=repo)
    data = data or {}
    return {"squash": bool(data.get("squashMergeAllowed")),
            "merge": bool(data.get("mergeCommitAllowed")),
            "rebase": bool(data.get("rebaseMergeAllowed"))}


def merge_pr(repo: str, number: int, *, method: str, match_head: str, base: str,
             default_branch: str) -> subprocess.CompletedProcess[str]:
    """The only merge the cluster builds: an internal PR into `base` (the integration branch),
    with `--match-head-commit`. Refused before anything runs when `base` is the default branch,
    when the PR's base on GitHub is not exactly `base`, or without a full head SHA."""
    if not base or not default_branch or base == default_branch:
        raise Refused("the cluster never merges into the default branch")
    if method not in MERGE_METHODS:
        raise Refused(f"merge method {method!r}")
    if not _SHA.match(match_head or ""):
        raise Refused("a merge needs --match-head-commit <full sha>")
    pr = view(repo, number, "baseRefName,state")
    actual = pr.get("baseRefName")
    if actual == default_branch or actual != base:
        raise Refused(f"PR {number} is based on {actual!r}, not {base!r}")
    return run(["pr", "merge", str(int(number)), MERGE_METHODS[method],
                "--match-head-commit", match_head], repo=repo, _internal=True)


def close_pr(repo: str, number: int, *, base: str, default_branch: str,
             protected: Sequence[int | None] = ()) -> subprocess.CompletedProcess[str]:
    """The only close the cluster builds: an internal PR (a cancelled task's) based on `base`,
    the integration branch. Refused when `base` is the default branch, when the PR's base on
    GitHub is not exactly `base`, or when `number` is in `protected` (the PR to the default
    branch)."""
    if not base or not default_branch or base == default_branch:
        raise Refused("the cluster never closes a PR into the default branch")
    if int(number) in {int(p) for p in protected if p is not None}:
        raise Refused(f"PR {number} is the PR to the default branch: only the user closes it")
    pr = view(repo, number, "baseRefName,state")
    actual = pr.get("baseRefName")
    if actual == default_branch or actual != base:
        raise Refused(f"PR {number} is based on {actual!r}, not {base!r}")
    return run(["pr", "close", str(int(number))], repo=repo, _internal=True)


# -- check rollups ----------------------------------------------------------------------------

#: As GitHub counts a required check: skipped and neutral pass
PASS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
FAIL = frozenset({"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED",
                  "STARTUP_FAILURE", "STALE"})
#: A commit-message marker that makes GitHub Actions skip the push and pull_request runs of
#: the commit it heads (the `skip-checks: true` trailer included)
CI_SKIP = re.compile(r"\[(?:skip ci|ci skip|no ci|skip actions|actions skip)\]"
                     r"|skip-checks:\s*true", re.I)


def check_states(rollup: list[dict[str, Any]] | None) -> dict[str, str]:
    """Name -> `pass`, `fail` or `pending` from `statusCheckRollup` (check runs and status
    contexts); a name reported twice keeps its last entry"""
    out: dict[str, str] = {}
    for item in rollup or []:
        name = item.get("name") or item.get("context")
        if not name:
            continue
        if item.get("__typename") == "StatusContext" or "context" in item:
            state = str(item.get("state") or "").upper()
        else:
            state = str(item.get("conclusion") or "").upper() if str(
                item.get("status") or "").upper() == "COMPLETED" else ""
        out[name] = "pass" if state in PASS else "fail" if state in FAIL else "pending"
    return out


def required_checks(rollup: list[dict[str, Any]] | None, names: Sequence[str]
                    ) -> tuple[str, list[str], list[str]]:
    """(`green`, `red` or `pending`, failing names, missing or pending names): every name must
    pass; a name not reported at all is pending, never green"""
    states = check_states(rollup)
    failing = [n for n in names if states.get(n) == "fail"]
    waiting = [n for n in names if states.get(n) != "pass" and n not in failing]
    return ("red" if failing else "pending" if waiting else "green"), failing, waiting


def _epoch(stamp: Any) -> float | None:
    """An ISO-8601 time from GitHub (`2026-12-17T10:00:00Z`) as epoch seconds, else None"""
    if not isinstance(stamp, str) or not stamp or stamp.startswith("0001-"):
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def check_times(rollup: list[dict[str, Any]] | None) -> tuple[float | None, float | None]:
    """(earliest `startedAt`, latest `completedAt`) of `statusCheckRollup` as epoch seconds,
    None where no entry carries a readable one"""
    starts = [t for t in (_epoch(i.get("startedAt")) for i in rollup or []) if t is not None]
    ends = [t for t in (_epoch(i.get("completedAt")) for i in rollup or []) if t is not None]
    return (min(starts) if starts else None), (max(ends) if ends else None)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
