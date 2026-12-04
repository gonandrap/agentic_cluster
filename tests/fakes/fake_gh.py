"""A fake `gh` for tests: pull requests on a local bare repository, as the merge queue uses them.

The executable `tests/fakes/gh` runs `main()`; tests set it up through `FakeGh`. State is one
JSON file in the directory named by FAKE_GH_STATE:

    repos   {"owner/name": "<path to a bare repository>"}
    prs     {"owner/name": [pr, ...]}   head SHA and mergeability read live from the bare repo
    checks  {"<sha>": {"<check name>": "<SUCCESS | FAILURE | PENDING | ...>"}}
    api     {"<path>": {"status": 200 | 403 | 404, "body": ...}}   unset paths answer 404

Every invocation is appended to calls.jsonl. Merges squash in a scratch clone and push.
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


class GhError(Exception):
    def __init__(self, message: str, code: int = 1, stdout: str = ""):
        super().__init__(message)
        self.code, self.stdout = code, stdout


def git(*args: str, cwd: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *GIT_ID, *args], cwd=cwd, capture_output=True, text=True)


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
            for key in ("repos", "prs", "checks", "api"):
                data.setdefault(key, {})
            yield data
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=1))
            tmp.replace(path)


# -- reading the bare repository


def sha_of(bare: str, branch: str) -> str | None:
    p = git("--git-dir", bare, "rev-parse", "--verify", "-q", f"refs/heads/{branch}")
    return p.stdout.strip() if p.returncode == 0 else None


def mergeable(bare: str, base: str, head: str) -> str:
    p = git("--git-dir", bare, "merge-tree", "--write-tree", f"refs/heads/{base}",
            f"refs/heads/{head}")
    return {0: "MERGEABLE", 1: "CONFLICTING"}.get(p.returncode, "UNKNOWN")


def view(bare: str, pr: dict) -> dict:
    out = dict(pr)
    if pr["state"] == "OPEN":
        out["headRefOid"] = sha_of(bare, pr["headRefName"])
        out["mergeable"] = mergeable(bare, pr["baseRefName"], pr["headRefName"])
    else:
        out["mergeable"] = "UNKNOWN"
    return out


# -- the CLI


def _opts(args: list[str], values: set[str], flags: frozenset[str] | set[str] = frozenset()
          ) -> tuple[dict[str, str], list[str]]:
    opts, rest, i = {}, [], 0
    while i < len(args):
        a = args[i]
        if a in values:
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


def _find(data: dict, repo: str, ref: str) -> dict:
    ref = ref.rstrip("/").rsplit("/", 1)[-1] if "/pull/" in ref else ref
    for pr in data["prs"].get(repo, []):
        if str(pr["number"]) == ref or (pr["headRefName"] == ref and pr["state"] == "OPEN"):
            return pr
    raise GhError(f"no pull requests found for {ref}")


REPO = {"--repo", "-R"}


def pr_create(data: dict, args: list[str]) -> str:
    opts, _ = _opts(args, REPO | {"--base", "-B", "--head", "-H", "--title", "-t", "--body",
                                  "-b", "--body-file", "-F"})
    repo, bare = _repo(data, opts)
    base = opts.get("--base") or opts.get("-B") or "main"
    head = opts.get("--head") or opts.get("-H")
    title = opts.get("--title") or opts.get("-t")
    body = opts.get("--body") or opts.get("-b")
    if opts.get("--body-file") or opts.get("-F"):
        body = Path(opts.get("--body-file") or opts["-F"]).read_text()
    if not head or not title or body is None:
        raise GhError("fake gh: pr create needs --head, --title and --body")
    for branch in (base, head):
        if sha_of(bare, branch) is None:
            raise GhError(f"could not find branch {branch!r} on the remote")
    prs = data["prs"].setdefault(repo, [])
    for pr in prs:
        if pr["headRefName"] == head and pr["baseRefName"] == base and pr["state"] == "OPEN":
            raise GhError(f'a pull request for branch "{head}" into branch "{base}" already '
                          f"exists:\n{pr['url']}")
    number = max((p["number"] for p in prs), default=0) + 1
    pr = {"number": number, "title": title, "body": body, "baseRefName": base,
          "headRefName": head, "state": "OPEN", "isDraft": False, "mergeCommit": None,
          "url": f"https://{HOST}/{repo}/pull/{number}"}
    prs.append(pr)
    return pr["url"]


def pr_view(data: dict, args: list[str]) -> str:
    opts, rest = _opts(args, REPO | {"--json"})
    repo, bare = _repo(data, opts)
    pr = view(bare, _find(data, repo, rest[0]))
    if "--json" not in opts:
        return f"title:\t{pr['title']}\nstate:\t{pr['state']}\nnumber:\t{pr['number']}"
    fields = opts["--json"].split(",")
    unknown = [f for f in fields if f not in pr]
    if unknown:
        raise GhError(f"Unknown JSON field: {unknown[0]!r}")
    return json.dumps({f: pr[f] for f in fields})


def pr_checks(data: dict, args: list[str]) -> str:
    opts, rest = _opts(args, REPO | {"--json"}, {"--required"})
    repo, bare = _repo(data, opts)
    pr = _find(data, repo, rest[0])
    sha = sha_of(bare, pr["headRefName"]) if pr["state"] == "OPEN" else pr.get("headRefOid")
    checks = [{"name": n, "state": s, "bucket": BUCKETS.get(s, "pending"),
               "link": f"https://{HOST}/{repo}/actions", "workflow": "ci", "event":
               "pull_request", "description": "", "startedAt": "", "completedAt": ""}
              for n, s in data["checks"].get(sha, {}).items()]
    if not checks:
        raise GhError(f"no checks reported on the '{pr['headRefName']}' branch")
    if "--json" in opts:
        out = json.dumps([{f: c[f] for f in opts["--json"].split(",")} for c in checks])
    else:
        out = "\n".join(f"{c['name']}\t{c['bucket']}\t0\t{c['link']}" for c in checks)
    buckets = {c["bucket"] for c in checks}
    if "fail" in buckets:
        raise GhError("", 1, out)
    if "pending" in buckets:
        raise GhError("", EXIT_PENDING, out)
    return out


def pr_edit(data: dict, args: list[str]) -> str:
    opts, rest = _opts(args, REPO | {"--base", "-B", "--title", "-t", "--body", "-b"})
    repo, bare = _repo(data, opts)
    pr = _find(data, repo, rest[0])
    base = opts.get("--base") or opts.get("-B")
    if base is not None:
        if sha_of(bare, base) is None:
            raise GhError(f"could not find branch {base!r} on the remote")
        pr["baseRefName"] = base
    pr["title"] = opts.get("--title") or opts.get("-t") or pr["title"]
    pr["body"] = opts.get("--body") or opts.get("-b") or pr["body"]
    return pr["url"]


def _scratch_merge(bare: str, into: str, other: str, squash_message: str | None) -> str:
    """Merge `other` into `into` in a scratch clone and push; the new tip of `into`"""
    with tempfile.TemporaryDirectory() as tmp:
        git("clone", "-q", "-b", into, bare, tmp)
        if squash_message is None:
            p = git("merge", "--no-edit", f"origin/{other}", cwd=tmp)
        else:
            p = git("merge", "--squash", f"origin/{other}", cwd=tmp)
            if p.returncode == 0:
                p = git("commit", "-q", "-m", squash_message, cwd=tmp)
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
    if not ("--squash" in opts or "-s" in opts):
        raise GhError("fake gh: only --squash merges are modelled")
    repo, bare = _repo(data, opts)
    pr = _find(data, repo, rest[0])
    if pr["state"] != "OPEN":
        raise GhError(f"Pull request {repo}#{pr['number']} is not open")
    head = sha_of(bare, pr["headRefName"])
    expected = opts.get("--match-head-commit")
    if expected is not None and expected != head:
        raise GhError("Head branch was modified. Review and try the merge again.")
    message = opts.get("--subject") or f"{pr['title']} (#{pr['number']})"
    merge_sha = _scratch_merge(bare, pr["baseRefName"], pr["headRefName"], message)
    pr.update(state="MERGED", headRefOid=head, mergeCommit={"oid": merge_sha})
    if "--delete-branch" in opts or "-d" in opts:
        git("--git-dir", bare, "branch", "-D", pr["headRefName"])
    return f"Squashed and merged pull request {repo}#{pr['number']}"


def pr_update_branch(data: dict, args: list[str]) -> str:
    opts, rest = _opts(args, REPO)
    repo, bare = _repo(data, opts)
    pr = _find(data, repo, rest[0])
    try:
        _scratch_merge(bare, pr["headRefName"], pr["baseRefName"], None)
    except GhError as e:
        raise GhError("merge conflict between base and head") from e
    return f"PR branch {repo}#{pr['number']} updated"


def api(data: dict, args: list[str]) -> str:
    opts, rest = _opts(args, {"-X", "--method", "-H", "--header", "--jq", "-q"})
    if "--jq" in opts or "-q" in opts:
        raise GhError("fake gh: api --jq is not modelled")
    path = rest[0].lstrip("/")
    answer = data["api"].get(path, {"status": 404, "body": {"message": "Not Found"}})
    body = json.dumps(answer.get("body"))
    if answer["status"] >= 400:
        message = (answer.get("body") or {}).get("message", "error")
        raise GhError(f"gh: {message} (HTTP {answer['status']})", 1, body)
    return body


COMMANDS = {("pr", "create"): pr_create, ("pr", "view"): pr_view, ("pr", "checks"): pr_checks,
            ("pr", "edit"): pr_edit, ("pr", "merge"): pr_merge,
            ("pr", "update-branch"): pr_update_branch}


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

    def set_api(self, path: str, status: int, body=None) -> None:
        with self.state.data() as data:
            data["api"][path.lstrip("/")] = {"status": status, "body": body}

    def prs(self, repo: str) -> list[dict]:
        with self.state.data() as data:
            return [view(data["repos"][repo], p) for p in data["prs"].get(repo, [])]

    def calls(self) -> list[dict]:
        path = self.state.dir / "calls.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
