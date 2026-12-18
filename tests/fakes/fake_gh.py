"""A fake `gh` for tests: pull requests on a local bare repository, as the merge queue uses them.

The executable `tests/fakes/gh` runs `main()`; tests set it up through `FakeGh`. State is one
JSON file in the directory named by FAKE_GH_STATE:

    repos    {"owner/name": "<path to a bare repository>"}
    prs      {"owner/name": [pr, ...]}   head/base SHAs and mergeability read live while open
    checks   {"<sha>": {"<check name>": "<SUCCESS | FAILURE | PENDING | ...>"}}
    rules    {"owner/name": {"required_checks": [...], "strict": bool}}   enforced by pr merge
    unknown  {"owner/name#n": reads}     the next reads of that PR report mergeable UNKNOWN
    api      {"<path>": {"status": 200 | 403 | 404, "body": ...}}   unset paths answer 404
    settings {"owner/name": {"squashMergeAllowed": bool, "mergeCommitAllowed": bool,
              "rebaseMergeAllowed": bool}}   `repo view`; `pr merge` refuses a disallowed method

Every invocation is appended to calls.jsonl. Merges run in a scratch clone and push. An open PR
created with commits its base lacks is marked MERGED once its head is reachable from its base
(pushed there by a fast-forward or a local merge commit), as GitHub does; `mergeCommit` is then
the base tip at that moment.
"""

import contextlib
import fcntl
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

STATE_ENV = "FAKE_GH_STATE"
HOST = "github.example"
GIT_ID = ["-c", "user.name=fake-gh", "-c", "user.email=fake-gh", "-c", "commit.gpgsign=false"]
BUCKETS = {"SUCCESS": "pass", "NEUTRAL": "pass", "FAILURE": "fail", "ERROR": "fail",
           "TIMED_OUT": "fail", "ACTION_REQUIRED": "fail", "CANCELLED": "cancel",
           "SKIPPED": "skipping", "PENDING": "pending", "QUEUED": "pending",
           "IN_PROGRESS": "pending"}
EXIT_PENDING = 8
CHECK_FIELDS = {"bucket", "completedAt", "description", "event", "link", "name", "startedAt",
                "state", "workflow"}
POLICY = "the base branch policy prohibits the merge"


class GhError(Exception):
    def __init__(self, message: str, code: int = 1, stdout: str = ""):
        super().__init__(message)
        self.code, self.stdout = code, stdout


_GIT_CONFIG_DROP = ("GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS")
_GIT_CONFIG_DROP_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")


def _clean_git_env() -> dict[str, str]:
    """Caller env less injected `GIT_CONFIG_*` overrides (`queuestate.test_env()` blocks outer
    pushes via `remote.origin.pushurl`; local bare remotes in tests must still be pushable)"""
    return {k: v for k, v in os.environ.items()
            if k not in _GIT_CONFIG_DROP and not k.startswith(_GIT_CONFIG_DROP_PREFIXES)}


def git(*args: str, cwd: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *GIT_ID, *args], cwd=cwd, env=_clean_git_env(),
                          capture_output=True, text=True)


def init_remote(path: Path, files: dict[str, str] | None = None) -> Path:
    """A bare repository with one commit on `main`: the remote a test's clone talks to"""
    path = Path(path)
    git("init", "-q", "--bare", "-b", "main", str(path))
    with tempfile.TemporaryDirectory() as tmp:
        git("clone", "-q", str(path), tmp)
        for name, text in (files or {"README.md": "fixture\n"}).items():
            (Path(tmp) / name).parent.mkdir(parents=True, exist_ok=True)
            (Path(tmp) / name).write_text(text)
        git("add", "-A", cwd=tmp)
        git("commit", "-q", "-m", "initial", cwd=tmp)
        git("push", "-q", "origin", "HEAD:main", cwd=tmp)
    return path


class State:
    def __init__(self, state_dir: Path):
        self.dir = Path(state_dir)

    @contextlib.contextmanager
    def data(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / "state.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            path = self.dir / "state.json"
            try:
                data = json.loads(path.read_text())
            except (OSError, ValueError):
                data = {}
            for key in ("repos", "prs", "checks", "rules", "unknown", "api", "settings"):
                data.setdefault(key, {})
            yield data
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=1))
            tmp.replace(path)


# -- reading the bare repository


def sha_of(bare: str, branch: str) -> str | None:
    p = git("--git-dir", bare, "rev-parse", "--verify", "-q", f"refs/heads/{branch}")
    return p.stdout.strip() if p.returncode == 0 else None


def _mergeable(bare: str, base: str, head: str) -> str:
    p = git("--git-dir", bare, "merge-tree", "--write-tree", f"refs/heads/{base}",
            f"refs/heads/{head}")
    return {0: "MERGEABLE", 1: "CONFLICTING"}.get(p.returncode, "UNKNOWN")


def _behind(bare: str, base: str, head: str) -> bool:
    return git("--git-dir", bare, "merge-base", "--is-ancestor", f"refs/heads/{base}",
               f"refs/heads/{head}").returncode != 0


def _contains(bare: str, ancestor: str, tip: str) -> bool:
    return git("--git-dir", bare, "merge-base", "--is-ancestor", ancestor, tip).returncode == 0


def _rollup(checks: dict[str, str]) -> list[dict]:
    out = []
    for name, state in checks.items():
        done = BUCKETS.get(state, "pending") != "pending"
        out.append({"__typename": "CheckRun", "name": name, "workflowName": "ci",
                    "status": "COMPLETED" if done else "IN_PROGRESS",
                    "conclusion": state if done else ""})
    return out


def _required_unmet(data: dict, repo: str, checks: dict[str, str]) -> list[str]:
    required = data["rules"].get(repo, {}).get("required_checks", [])
    return [c for c in required if checks.get(c) != "SUCCESS"]


def view(data: dict, repo: str, pr: dict) -> dict:
    """The PR as `pr view --json` sees it now; a PR from a fork sets `isCrossRepository` and
    `headRepositoryOwner` itself (its head branch is resolved in `repo`, as a same-named one)"""
    out = dict(pr)
    out.setdefault("isCrossRepository", False)
    out.setdefault("headRepositoryOwner", {"login": repo.split("/")[0]})
    if pr["state"] != "OPEN":
        out.update(mergeable="UNKNOWN", mergeStateStatus="UNKNOWN")
        out["statusCheckRollup"] = _rollup(data["checks"].get(pr.get("headRefOid"), {}))
        return out
    bare = data["repos"][repo]
    base, head = pr["baseRefName"], pr["headRefName"]
    out["headRefOid"], out["baseRefOid"] = sha_of(bare, head), sha_of(bare, base)
    last = out["headRefOid"] or pr.get("lastHeadOid")  # a deleted head: its last known tip
    if (pr.get("createdAhead") and last and out["baseRefOid"]
            and _contains(bare, last, out["baseRefOid"])):
        # the head reached the base outside `pr merge`: GitHub marks the PR merged
        pr.update(state="MERGED", headRefOid=last, baseRefOid=out["baseRefOid"],
                  mergeCommit={"oid": out["baseRefOid"]})
        return view(data, repo, pr)
    if out["headRefOid"]:
        pr["lastHeadOid"] = out["headRefOid"]
    checks = data["checks"].get(out["headRefOid"], {})
    out["statusCheckRollup"] = _rollup(checks)
    key = f"{repo}#{pr['number']}"
    if data["unknown"].get(key, 0) > 0:
        data["unknown"][key] -= 1
        out.update(mergeable="UNKNOWN", mergeStateStatus="UNKNOWN")
        return out
    out["mergeable"] = _mergeable(bare, base, head)
    if out["mergeable"] == "CONFLICTING":
        status = "DIRTY"
    elif data["rules"].get(repo, {}).get("strict") and _behind(bare, base, head):
        status = "BEHIND"
    elif _required_unmet(data, repo, checks):
        status = "BLOCKED"
    elif any(BUCKETS.get(s) == "fail" for s in checks.values()):
        status = "UNSTABLE"
    else:
        status = "CLEAN"
    out["mergeStateStatus"] = status
    return out


def _pick(obj: dict, fields: str, known: set[str]) -> dict:
    for f in fields.split(","):
        if f not in known:
            raise GhError(f"Unknown JSON field: {f!r}\nAvailable fields:\n  "
                          + "\n  ".join(sorted(known)))
    return {f: obj.get(f) for f in fields.split(",")}


PR_FIELDS = {"number", "title", "body", "state", "url", "isDraft", "baseRefName",
             "headRefName", "headRefOid", "baseRefOid", "mergeable", "mergeStateStatus",
             "mergeCommit", "statusCheckRollup", "reviews",
             "comments", "isCrossRepository", "headRepositoryOwner"}


# -- the CLI


def _opts(args: list[str], values: set[str], flags: frozenset[str] | set[str] = frozenset()
          ) -> tuple[dict[str, str], list[str]]:
    opts, rest, i = {}, [], 0
    while i < len(args):
        a = args[i]
        name, eq, value = a.partition("=")
        if a.startswith("--") and eq and name in values:
            opts[name], i = value, i + 1
        elif a in values:
            if i + 1 >= len(args):
                raise GhError(f"flag needs an argument: {a}")
            opts[a], i = args[i + 1], i + 2
        elif a in flags:
            opts[a], i = "1", i + 1
        elif a.startswith("-"):
            raise GhError(f"unknown flag: {a}")
        else:
            rest.append(a)
            i += 1
    return opts, rest


def _body(opts: dict) -> str | None:
    """The PR body as real gh sends it: `--body-file` (`-`: stdin) byte for byte, as UTF-8 (no
    newline translation, no stripping), else `--body`; None when neither was given"""
    path = opts.get("--body-file") or opts.get("-F")
    if path is not None:
        data = sys.stdin.buffer.read() if path == "-" else Path(path).read_bytes()
        return data.decode("utf-8")
    return opts.get("--body", opts.get("-b"))


def _repo(data: dict, opts: dict) -> tuple[str, str]:
    name = opts.get("--repo") or opts.get("-R") or os.environ.get("GH_REPO")
    if name is None:
        origin = git("remote", "get-url", "origin").stdout.strip()
        name = next((n for n, p in data["repos"].items()
                     if origin and os.path.realpath(p) == os.path.realpath(origin)), None)
    if name is None and len(data["repos"]) == 1:
        name = next(iter(data["repos"]))
    if name is None or name not in data["repos"]:
        raise GhError(f"fake gh: unknown repository {name!r}")
    return name, data["repos"][name]


def _find(data: dict, repo: str, rest: list[str]) -> dict:
    if not rest:
        raise GhError("fake gh: name the pull request")
    ref = rest[0]
    ref = ref.rstrip("/").rsplit("/", 1)[-1] if "/pull/" in ref else ref
    for pr in data["prs"].get(repo, []):
        if str(pr["number"]) == ref or (pr["headRefName"] == ref and pr["state"] == "OPEN"):
            return pr
    raise GhError(f"no pull requests found for {ref}")


REPO = {"--repo", "-R"}


def pr_create(data: dict, args: list[str]) -> str:
    opts, _ = _opts(args, REPO | {"--base", "-B", "--head", "-H", "--title", "-t", "--body",
                                  "-b", "--body-file", "-F"}, {"--draft", "-d"})
    repo, bare = _repo(data, opts)
    base = opts.get("--base") or opts.get("-B") or "main"
    head = opts.get("--head") or opts.get("-H")
    title = opts.get("--title") or opts.get("-t")
    body = _body(opts)
    draft = bool(opts.get("--draft") or opts.get("-d"))
    if not head or not title or body is None:
        raise GhError("fake gh: pr create needs --head, --title and --body")
    for branch in (base, head):
        if sha_of(bare, branch) is None:
            raise GhError(f"could not find branch {branch!r} on the remote")
    prs = data["prs"].setdefault(repo, [])
    for pr in prs:
        if (pr["headRefName"] == head and pr["baseRefName"] == base and pr["state"] == "OPEN"
                and not pr.get("isCrossRepository")):  # a fork's head is another ref
            raise GhError(f'a pull request for branch "{head}" into branch "{base}" already '
                          f"exists:\n{pr['url']}")
    number = max((p["number"] for p in prs), default=0) + 1
    ahead = not _contains(bare, f"refs/heads/{head}", f"refs/heads/{base}")
    head_sha = sha_of(bare, head)
    pr = {"number": number, "title": title, "body": body, "baseRefName": base,
          "headRefName": head, "state": "OPEN", "isDraft": draft, "mergeCommit": None,
          "url": f"https://{HOST}/{repo}/pull/{number}", "createdAhead": ahead,
          "lastHeadOid": head_sha}
    prs.append(pr)
    return pr["url"]


def pr_view(data: dict, args: list[str]) -> str:
    opts, rest = _opts(args, REPO | {"--json"})
    repo, _ = _repo(data, opts)
    pr = view(data, repo, _find(data, repo, rest))
    if "--json" not in opts:
        return f"title:\t{pr['title']}\nstate:\t{pr['state']}\nnumber:\t{pr['number']}"
    return json.dumps(_pick(pr, opts["--json"], PR_FIELDS))


def pr_list(data: dict, args: list[str]) -> str:
    opts, _ = _opts(args, REPO | {"--json", "--head", "-H", "--base", "-B", "--state", "-s",
                                  "--limit", "-L"})
    repo, _ = _repo(data, opts)
    limit = int(opts.get("--limit") or opts.get("-L") or 30)  # gh's default: 30
    head, base = opts.get("--head") or opts.get("-H"), opts.get("--base") or opts.get("-B")
    state = (opts.get("--state") or opts.get("-s") or "open").upper()
    seen = [view(data, repo, p) for p in data["prs"].get(repo, [])
            if (head is None or p["headRefName"] == head)
            and (base is None or p["baseRefName"] == base)]
    prs = [p for p in seen if state in ("ALL", p["state"])][:limit]
    if "--json" not in opts:
        return "\n".join(f"{p['number']}\t{p['title']}\t{p['headRefName']}\t{p['state']}"
                         for p in prs)
    return json.dumps([_pick(p, opts["--json"], PR_FIELDS) for p in prs])


def pr_checks(data: dict, args: list[str]) -> str:
    opts, rest = _opts(args, REPO | {"--json"}, {"--required"})
    repo, bare = _repo(data, opts)
    pr = _find(data, repo, rest)
    sha = sha_of(bare, pr["headRefName"]) if pr["state"] == "OPEN" else pr.get("headRefOid")
    states = data["checks"].get(sha, {})
    if "--required" in opts:
        required = data["rules"].get(repo, {}).get("required_checks", [])
        states = {n: s for n, s in states.items() if n in required}
    checks = [{"name": n, "state": s, "bucket": BUCKETS.get(s, "pending"),
               "link": f"https://{HOST}/{repo}/actions", "workflow": "ci", "event":
               "pull_request", "description": "", "startedAt": "", "completedAt": ""}
              for n, s in states.items()]
    if not checks:
        raise GhError(f"no checks reported on the '{pr['headRefName']}' branch")
    if "--json" in opts:
        out = json.dumps([_pick(c, opts["--json"], CHECK_FIELDS) for c in checks])
    else:
        out = "\n".join(f"{c['name']}\t{c['bucket']}\t0\t{c['link']}" for c in checks)
    buckets = {c["bucket"] for c in checks}
    if "fail" in buckets:
        raise GhError("", 1, out)
    if "pending" in buckets:
        raise GhError("", EXIT_PENDING, out)
    return out


def pr_edit(data: dict, args: list[str]) -> str:
    opts, rest = _opts(args, REPO | {"--base", "-B", "--title", "-t", "--body", "-b",
                                     "--body-file", "-F"})
    repo, bare = _repo(data, opts)
    pr = _find(data, repo, rest)
    body = _body(opts)
    base = opts.get("--base") or opts.get("-B")
    if base is not None:
        if sha_of(bare, base) is None:
            raise GhError(f"could not find branch {base!r} on the remote")
        pr["baseRefName"] = base
    pr["title"] = opts.get("--title") or opts.get("-t") or pr["title"]
    pr["body"] = pr["body"] if body is None else body
    return pr["url"]


def pr_close(data: dict, args: list[str]) -> str:
    opts, rest = _opts(args, REPO | {"--comment", "-c"}, {"--delete-branch", "-d"})
    repo, bare = _repo(data, opts)
    pr = _find(data, repo, rest)
    if pr["state"] != "OPEN":
        raise GhError(f"Pull request {repo}#{pr['number']} is already closed")
    pr.update(state="CLOSED", headRefOid=sha_of(bare, pr["headRefName"]),
              baseRefOid=sha_of(bare, pr["baseRefName"]))
    if "--delete-branch" in opts or "-d" in opts:
        git("--git-dir", bare, "branch", "-D", pr["headRefName"])
    return f"Closed pull request {repo}#{pr['number']}"


def _scratch_merge(bare: str, into: str, other: str, how: str, message: str) -> str:
    """Merge `other` into `into` in a scratch clone and push; the new tip of `into`.
    `how`: "squash", "merge" (a merge commit) or "update" (base into head, as update-branch)"""
    with tempfile.TemporaryDirectory() as tmp:
        git("clone", "-q", "-b", into, bare, tmp)
        if how == "squash":
            p = git("merge", "--squash", f"origin/{other}", cwd=tmp)
            if p.returncode == 0:
                p = git("commit", "-q", "-m", message, cwd=tmp)
        else:
            p = git("merge", "--no-ff", "-m", message, f"origin/{other}", cwd=tmp)
        if p.returncode != 0:
            raise GhError("Pull request is not mergeable: the merge commit cannot be cleanly "
                          "created.")
        push = git("push", "-q", "origin", f"HEAD:{into}", cwd=tmp)
        if push.returncode != 0:
            raise GhError(f"fake gh: push failed: {push.stderr.strip()}")
        return git("rev-parse", "HEAD", cwd=tmp).stdout.strip()


def pr_merge(data: dict, args: list[str]) -> str:
    opts, rest = _opts(args, REPO | {"--match-head-commit", "--subject", "-t", "--body", "-b"},
                       {"--squash", "-s", "--merge", "-m", "--rebase", "-r",
                        "--delete-branch", "-d"})
    squash, merge = "--squash" in opts or "-s" in opts, "--merge" in opts or "-m" in opts
    if squash == merge:
        raise GhError("fake gh: pass exactly one of --squash or --merge (rebase not modelled)")
    repo, bare = _repo(data, opts)
    pr = _find(data, repo, rest)
    view(data, repo, pr)  # a PR whose head already reached its base is marked merged first
    n = pr["number"]
    allowed = _settings(data, repo)
    key = "squashMergeAllowed" if squash else "mergeCommitAllowed"
    if not allowed[key]:
        raise GhError(f"Pull request {repo}#{n} is not mergeable: "
                      f"{'squash merges' if squash else 'merge commits'} are not allowed on "
                      "this repository")
    if pr["state"] != "OPEN":
        raise GhError(f"Pull request {repo}#{n} is not open")
    head, base = sha_of(bare, pr["headRefName"]), sha_of(bare, pr["baseRefName"])
    expected = opts.get("--match-head-commit")
    if expected is not None and expected != head:
        raise GhError("Head branch was modified. Review and try the merge again.")
    unmet = _required_unmet(data, repo, data["checks"].get(head, {}))
    if unmet:
        raise GhError(f"Pull request {repo}#{n} is not mergeable: {POLICY} "
                      f"(required checks not passing: {', '.join(unmet)})")
    if data["rules"].get(repo, {}).get("strict") and _behind(bare, pr["baseRefName"],
                                                             pr["headRefName"]):
        raise GhError(f"Pull request {repo}#{n} is not mergeable: {POLICY} "
                      "(head branch is not up to date with the base branch)")
    if squash:
        message = opts.get("--subject") or f"{pr['title']} (#{n})"
    else:
        message = opts.get("--subject") or f"Merge pull request #{n} from {pr['headRefName']}"
    merge_sha = _scratch_merge(bare, pr["baseRefName"], pr["headRefName"],
                               "squash" if squash else "merge", message)
    pr.update(state="MERGED", headRefOid=head, baseRefOid=base, mergeCommit={"oid": merge_sha})
    if "--delete-branch" in opts or "-d" in opts:
        git("--git-dir", bare, "branch", "-D", pr["headRefName"])
    return f"{'Squashed and merged' if squash else 'Merged'} pull request {repo}#{n}"


def pr_update_branch(data: dict, args: list[str]) -> str:
    opts, rest = _opts(args, REPO)
    repo, bare = _repo(data, opts)
    pr = _find(data, repo, rest)
    try:
        _scratch_merge(bare, pr["headRefName"], pr["baseRefName"], "update",
                       f"Merge branch '{pr['baseRefName']}' into {pr['headRefName']}")
    except GhError as e:
        raise GhError("merge conflict between base and head") from e
    return f"PR branch {repo}#{pr['number']} updated"


def _settings(data: dict, repo: str) -> dict[str, bool]:
    return {"squashMergeAllowed": True, "mergeCommitAllowed": True, "rebaseMergeAllowed": True,
            **data["settings"].get(repo, {})}


REPO_FIELDS = {"squashMergeAllowed", "mergeCommitAllowed", "rebaseMergeAllowed", "nameWithOwner",
               "defaultBranchRef"}


def repo_view(data: dict, args: list[str]) -> str:
    opts, rest = _opts(args, {"--json"})  # as real gh: the repository is positional only
    if rest:
        opts["--repo"] = rest[0]
    repo, bare = _repo(data, opts)
    head = git("--git-dir", bare, "symbolic-ref", "--short", "HEAD").stdout.strip()
    info = {**_settings(data, repo), "nameWithOwner": repo,
            "defaultBranchRef": {"name": head}}
    if "--json" not in opts:
        return repo
    return json.dumps(_pick(info, opts["--json"], REPO_FIELDS))


def api(data: dict, args: list[str]) -> str:
    opts, rest = _opts(args, {"-X", "--method", "-H", "--header", "--jq", "-q"})
    if "--jq" in opts or "-q" in opts:
        raise GhError("fake gh: api --jq is not modelled")
    if not rest:
        raise GhError("fake gh: api needs a path")
    path = rest[0].lstrip("/")
    answer = data["api"].get(path, {"status": 404, "body": {"message": "Not Found"}})
    body = json.dumps(answer.get("body"))
    if answer["status"] >= 400:
        message = (answer.get("body") or {}).get("message", "error")
        raise GhError(f"gh: {message} (HTTP {answer['status']})", 1, body)
    return body


COMMANDS = {("pr", "create"): pr_create, ("pr", "view"): pr_view, ("pr", "list"): pr_list,
            ("pr", "checks"): pr_checks, ("pr", "edit"): pr_edit, ("pr", "close"): pr_close,
            ("pr", "merge"): pr_merge, ("pr", "update-branch"): pr_update_branch,
            ("repo", "view"): repo_view}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    state_dir = os.environ.get(STATE_ENV)
    if not state_dir:
        print(f"fake gh: {STATE_ENV} is not set", file=sys.stderr)
        return 1
    state = State(Path(state_dir))
    with open(state.dir / "calls.jsonl", "a") as f:
        f.write(json.dumps({"argv": args, "cwd": os.getcwd()}) + "\n")
    if args[:1] == ["api"]:
        command, rest = api, args[1:]
    else:
        command = COMMANDS.get((args[0], args[1])) if len(args) > 1 else None
        rest = args[2:]
    try:
        if command is None:
            raise GhError(f"fake gh: not modelled: {' '.join(args)[:200]}")
        with state.data() as data:
            out = command(data, rest)
    except GhError as e:
        if e.stdout:
            print(e.stdout)
        if str(e):
            print(str(e), file=sys.stderr)
        return e.code
    print(out)
    return 0


# -- the test's side


class FakeGh:
    def __init__(self, state_dir: Path):
        self.state = State(state_dir)

    def add_repo(self, name: str, bare: Path) -> None:
        with self.state.data() as data:
            data["repos"][name] = str(bare)

    def set_checks(self, sha: str, checks: dict[str, str]) -> None:
        with self.state.data() as data:
            data["checks"][sha] = checks

    def set_rules(self, repo: str, required_checks: list[str] | None = None,
                  strict: bool = False) -> None:
        """What `pr merge` enforces: checks that must be SUCCESS on the head, and whether
        the head must contain the base tip ("require branches to be up to date")"""
        with self.state.data() as data:
            data["rules"][repo] = {"required_checks": required_checks or [], "strict": strict}

    def mergeable_unknown(self, repo: str, number: int, reads: int = 1) -> None:
        """The next `reads` views of the PR say mergeable UNKNOWN, as GitHub does for a while
        after a push"""
        with self.state.data() as data:
            data["unknown"][f"{repo}#{number}"] = reads

    def set_merge_methods(self, repo: str, *, squash: bool = True, merge: bool = True,
                          rebase: bool = True) -> None:
        """What `repo view` reports and `pr merge` enforces (a squash-only repo: merge=False,
        rebase=False)"""
        with self.state.data() as data:
            data["settings"][repo] = {"squashMergeAllowed": squash, "mergeCommitAllowed": merge,
                                      "rebaseMergeAllowed": rebase}

    def merge_calls(self) -> list[list[str]]:
        """The argv of every `pr merge` attempted, successful or not"""
        return [c["argv"] for c in self.calls() if c["argv"][:2] == ["pr", "merge"]]

    def set_api(self, path: str, status: int, body=None) -> None:
        with self.state.data() as data:
            data["api"][path.lstrip("/")] = {"status": status, "body": body}

    def prs(self, repo: str) -> list[dict]:
        with self.state.data() as data:
            return [view(data, repo, p) for p in data["prs"].get(repo, [])]

    def calls(self) -> list[dict]:
        path = self.state.dir / "calls.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
