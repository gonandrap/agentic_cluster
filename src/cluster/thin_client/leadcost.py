"""The client-side project lead's usage, attributed to orders (docs/client.md "Lead cost")

Each project has one long-lived Claude Code session outside the cluster (the project lead):
it writes and pushes orders, reads `status`/`events`/`report`, answers, relays feedback and
verifies the final PR. It has no hook and no session row, so the cluster never counts it. This
module counts it, mechanically (no model call), in two halves:

**Sightings** (`note`, run by every `cluster client ...` verb and every client verb of the
cluster that names an order or a project, outside any store transaction). The calling Claude
session is found from the process itself (`caller`), in this order:
1. `CLAUDE_CODE_SESSION_ID`, which Claude Code sets for its tool subprocesses (a subagent's
   Bash gets its parent session's id: the lead's reviewer subagent maps to the lead);
2. else `<claude config>/sessions/<pid>.json` (`sessionId`, `name`, `cwd`) for `CLAUDE_PID`,
   else for the first ancestor process (`/proc/<pid>/stat`, at most 64 levels) that has one.
Its transcript is `<claude config>/projects/<cwd with every non-alphanumeric as '->/<id>.jsonl`
(the session's own cwd, else this process's and its parents'), else the one
`projects/*/<id>.jsonl`. A process with `CLUSTER_SESSION` / `CLUSTER_ROLE` (a cluster session,
counted by the cluster itself) or `CLUSTER_CLIENT_LOOP` (the loop's own children) records
nothing; so does a shell outside Claude Code (no id is found). A sighting is one appended line
in `client/lead_calls.jsonl` (no lock, never blocks a verb, every error swallowed); the loop
folds it into `state.json` `lead_calls` (`fold`): per order and per project, each session's
`{transcript, name, cwd, first, last, calls}`. A lead restarted under a new session id is a
second session of the same order.

**Which sessions count** (`is_lead`). A sighted session is project P's lead when its cwd is
inside P's registered checkout (`lead_checkouts` in `client.toml`), or, for a project with no
checkout registered, when its name is `cluster-lead-<P>`. A lead's whole transcript counts for
P: its turns naming orders go to them, the rest to P's `unattributed`. Any other sighted
session (one that merely ran a verb) adds only its turns that name an order, kept apart
(`other`); the rest of its transcript is kept apart as `ignored`. Both are also kept on its
transcript (`held`): once the session is recognised as the lead (a later sighting gives its name
or cwd, or `lead_checkouts` changes), they move to the lead's buckets (`promote`), so a role
decided late loses nothing. Every call read is in exactly one of `orders`, `unattributed`,
`other`, `ignored` or `uncounted` (past the id store's bound): together, the whole. Each call is
also counted once more in `read` (`{by_model, since}`), whatever its bucket: the independent
side of `cluster report --orders`' reconciliation (a state from before it starts it from the
buckets' sum).

**Reading** (`read`, a step of the client loop, run outside the state's lock on a snapshot,
within a budget of bytes and seconds per tick). Every sighted transcript is read once,
incrementally: the open turn is kept in the state, never re-read. The unit of attribution is
the **turn** (a user prompt to the next one: tool results, Stop-hook feedback and compaction
summaries continue it), not the API call: an order's id is typically named once (in the
prompt, a `cluster ... --order` call or its result) while the turn's other calls serve the same
request. A turn's orders are those named in its prompt, its tool calls' inputs or its tool
results (assistant prose is not read): the order id or cluster id (`k-...`), not followed by a
word character, `-` or a `.` that goes on; the URL of its PR in its own repository; or `PR #<n>`
/ `gh pr <verb> <n>`, only in a turn that names no other repository. Each API call of the turn
is split equally between them (largest remainder: tokens, and `api_units`, `API_UNIT` per call,
sum back exactly); a lead's turn naming none goes to its project's `unattributed`. Subagent
transcripts (`<session>/subagents/*.jsonl`) go wholly to the turn that spawned them: the
counted turn whose text names the file's agent id, else the one whose time span holds the
subagent's first entry; they are also kept apart as `subagent` counts.

**Counting once.** A turn is counted once it is closed (the next prompt) or the file has been
idle for `settle_seconds`. Every call is counted at most once across all transcripts by its
`message.id` (`Seen`: a fork or a resumed session copies earlier messages, ids included, into a
new file). A file that is not the one read before (another inode, shorter, or other bytes just
before the offset) is read again from its start (`resets`): its copied calls are skipped by id.
A line longer than `MAX_LINE` is skipped (`skipped_lines`, the period it was written in:
`skipped_spans`); a missing file (a lead transcript or a lead subagent file) is marked `missing`,
with when it was found gone and the period of data it may have taken uncounted (`_gone`:
`gone_at`, `lost_periods`; none when it had been seen read to its end and quiet for
`GONE_QUIET_S`). Calls past the id bound keep the orders
their turns named (`_named`). The report makes each a gap only of the orders it could concern.
Cache reads of a long-lived lead are large on every call: they are its real cost and are kept,
apart, as everywhere.
"""

import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

#: Set by the client loop for its own `cluster` children: they record no sighting
LOOP_ENV = "CLUSTER_CLIENT_LOOP"
#: A cluster session's own environment (identity.SESSION_ENV): counted by the cluster
SESSION_ENV = ("CLUSTER_SESSION", "CLUSTER_ROLE")
SPOOL = "lead_calls.jsonl"
SEEN_FILE = "lead_seen.bin"
MAX_PARENTS = 64
#: Message ids kept counted (`Seen`, 8 bytes each on disk): past it new calls are not counted
MAX_SEEN = 1_000_000
#: Read per transcript per tick, and per tick overall (bytes, seconds); the rest next tick
FILE_BUDGET = 16 * 1024 * 1024
TICK_BYTES = 64 * 1024 * 1024
TICK_SECONDS = 5.0
BLOCK = 1024 * 1024
#: A transcript line longer than this is skipped unparsed (`skipped_lines`), never held whole
MAX_LINE = 32 * 1024 * 1024
#: Calls an open turn holds before it is counted so far (its continuation keeps its orders)
MAX_PENDING = 1000
#: The counted turns' spans kept per transcript (subagents are matched against them)
KEEP_TURNS = 500
#: Bytes before the offset whose digest tells a file replaced in place
TAIL = 64
#: `api_calls` are kept as integer units: a call split between k orders sums back exactly
API_UNIT = 720720
DEFAULT_SETTLE_S = 600.0
DEFAULT_KEEP_DAYS = 30.0
#: The client's order states after which an order's lead usage is final
TERMINAL = ("merged", "cancelled", "failed", "merge_reported", "close_reported")
KEYS = ("input", "output", "cache_read", "cache_write", "cache_write_5m", "cache_write_1h",
        "cache_write_unsplit")
SYNTHETIC = "<synthetic>"
STOP_FEEDBACK = "Stop hook feedback:"
_SID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,127}$")


# -- who is calling


def claude_dir(env: Mapping[str, str]) -> Path:
    return Path(env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


def project_dir_name(cwd: str) -> str:
    """Claude Code's directory name for a cwd under `projects/`"""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def _parent(pid: int, proc: Path) -> int | None:
    try:
        stat = (proc / str(pid) / "stat").read_text()
    except OSError:
        return None
    try:  # the command name may hold spaces and parentheses: fields follow the last ')'
        return int(stat[stat.rindex(")") + 2:].split()[1])
    except (ValueError, IndexError):
        return None


def _session_file(pid: int, root: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((root / "sessions" / f"{pid}.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("sessionId"), str) else None


def _find_transcript(sid: str, root: Path, cwds: Iterable[str]) -> str | None:
    projects = root / "projects"
    for cwd in cwds:
        p = Path(cwd)
        for d in (p, *p.parents):
            candidate = projects / project_dir_name(str(d)) / f"{sid}.jsonl"
            if candidate.is_file():
                return str(candidate)
    try:
        found = sorted(projects.glob(f"*/{sid}.jsonl"))
    except OSError:
        return None
    return str(found[0]) if len(found) == 1 else None


def caller(env: Mapping[str, str] | None = None, *, proc: Path = Path("/proc"),
           pid: int | None = None, cwd: str | None = None) -> dict[str, Any] | None:
    """`{session_id, transcript, name, cwd}` of the Claude Code session running this process,
    or None (a cluster session, the loop's own child, or no Claude session found); `cwd` the
    session's own (its sessions file), else this process's"""
    env = os.environ if env is None else env
    if any(env.get(k) for k in (*SESSION_ENV, LOOP_ENV)):
        return None
    root = claude_dir(env)
    info: dict[str, Any] | None = None
    sid = env.get("CLAUDE_CODE_SESSION_ID") or None
    pids: list[int] = []
    if env.get("CLAUDE_PID", "").isdigit():
        pids.append(int(env["CLAUDE_PID"]))
    current: int | None = os.getpid() if pid is None else pid
    for _ in range(MAX_PARENTS):
        current = None if current is None else _parent(current, proc)
        if current is None or current <= 1:
            break
        pids.append(current)
    for p in pids:
        info = _session_file(p, root)
        if info is not None and (sid is None or info["sessionId"] == sid):
            break
        info = None
    if sid is None and info is not None:
        sid = info["sessionId"]
    if not sid or not _SID.match(sid):
        return None
    here = os.getcwd() if cwd is None else cwd
    cwds = [c for c in ((info or {}).get("cwd"), here) if isinstance(c, str) and c]
    name = (info or {}).get("name")
    return {"session_id": sid, "transcript": _find_transcript(sid, root, cwds),
            "name": name if isinstance(name, str) else None, "cwd": cwds[0] if cwds else None}


def note(verb: str, orders: Iterable[str | None] = (), project: str | None = None, *,
         base: Path | None = None, env: Mapping[str, str] | None = None,
         now: float | None = None, proc: Path = Path("/proc")) -> dict[str, Any] | None:
    """Record that the calling Claude session ran `verb` for `orders` / `project` (one line
    appended to `client/lead_calls.jsonl`). Never raises; None when nothing was recorded"""
    try:
        ids = sorted({o for o in orders if isinstance(o, str) and o})
        if not ids and not project:
            return None
        who = caller(env, proc=proc)
        if who is None:
            return None
        if base is None:
            from .. import home

            base = home.cluster_home()
        import time

        rec = {"ts": time.time() if now is None else now, "verb": verb, "orders": ids,
               "project": project, **who}
        directory = base / "client"
        directory.mkdir(parents=True, exist_ok=True)
        fd = os.open(directory / SPOOL, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (json.dumps(rec, sort_keys=True) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        return rec
    except Exception:  # noqa: BLE001 - a sighting must never break the verb it rides on
        return None


# -- folding sightings into the state


def _seen(into: dict[str, Any], rec: dict[str, Any]) -> None:
    s = into.setdefault(rec["session_id"], {"transcript": None, "name": None, "cwd": None,
                                            "first": rec["ts"], "last": rec["ts"], "calls": 0})
    s["first"] = min(float(s["first"]), float(rec["ts"]))
    s["last"] = max(float(s["last"]), float(rec["ts"]))
    s["calls"] = int(s.get("calls") or 0) + 1
    for key in ("transcript", "name", "cwd"):
        if isinstance(rec.get(key), str) and rec[key]:
            s[key] = rec[key]


def spool_files(directory: Path) -> list[Path]:
    return sorted(directory.glob(f"{SPOOL}.*.fold"))


def take_spool(directory: Path) -> list[Path]:
    """Move the spool aside (appenders then start a new one) and return every file to fold,
    leftovers of an interrupted fold included; `drop_spool` removes them once folded"""
    live = directory / SPOOL
    if live.exists():
        try:
            live.replace(directory / f"{SPOOL}.{os.getpid()}.fold")
        except OSError:
            pass
    return spool_files(directory)


def fold(data: dict[str, Any], files: Iterable[Path]) -> int:
    """Fold sighting files into `data["lead_calls"]`; idempotent (first/last are min/max,
    `calls` may count a line twice only if a fold was interrupted). Returns lines folded"""
    calls = data.setdefault("lead_calls", {})
    by_order = calls.setdefault("orders", {})
    by_project = calls.setdefault("projects", {})
    n = 0
    for path in files:
        try:
            lines = path.read_bytes().splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not (isinstance(rec, dict) and isinstance(rec.get("session_id"), str)
                    and isinstance(rec.get("ts"), int | float)):
                continue
            n += 1
            for oid in rec.get("orders") or []:
                if isinstance(oid, str):
                    entry = by_order.setdefault(oid, {"project": None, "sessions": {}})
                    if rec.get("project") and not entry.get("project"):
                        entry["project"] = rec["project"]
                    _seen(entry["sessions"], rec)
            if isinstance(rec.get("project"), str) and rec["project"]:
                _seen(by_project.setdefault(rec["project"], {}), rec)
    return n


def drop_spool(files: Iterable[Path]) -> None:
    for path in files:
        try:
            path.unlink()
        except OSError:
            pass


# -- reading transcripts


class Seen:
    """Message ids already counted, across every lead transcript and subagent file (a fork or
    a resumed session copies earlier messages with their ids into a new file): 8-byte digests
    in an append-only file (`client/lead_seen.bin`), at most `limit`. Past the bound a new call
    is not counted (the `uncounted` bucket): an under-count, never a double count. A digest
    collision also skips a call (under-count). `path` None: in memory only.

    The committed state is the single source of truth: it records how many bytes of the file
    its counts cover (`lead_usage.seen_bytes`). `sync(committed)` cuts the file back to that
    length before every read, so ids appended by a tick whose state was never written (a crash,
    a failed write) or a torn tail are dropped, and the calls they stood for are read and
    counted again from the committed offsets: a crash at any point loses nothing and counts
    nothing twice. The loop appends ids (`flush`) and then writes the state with the new
    length"""

    def __init__(self, path: Path | None = None, limit: int | None = None):
        self.path, self.limit = path, MAX_SEEN if limit is None else limit
        self.ids: set[int] = set()
        self.new: list[int] = []
        self.loaded = 0

    @staticmethod
    def key(mid: str) -> int:
        return int.from_bytes(hashlib.blake2b(mid.encode("utf-8", "replace"),
                                              digest_size=8).digest(), "big")

    def sync(self, committed: int) -> None:
        """Hold exactly the ids of the file's first `committed` bytes (the committed state's):
        anything past them is cut, in the file and in memory"""
        committed -= committed % 8
        if self.new or self.loaded > committed:
            self.ids, self.new, self.loaded = set(), [], 0
        if self.path is None:
            return
        try:
            with open(self.path, "rb+") as f:
                size = os.fstat(f.fileno()).st_size
                if size > committed:
                    f.truncate(committed)
                    size = committed
                f.seek(self.loaded)
                raw = f.read(size - self.loaded) if size > self.loaded else b""
        except FileNotFoundError:
            return
        for i in range(0, len(raw) - len(raw) % 8, 8):
            self.ids.add(int.from_bytes(raw[i:i + 8], "big"))
        self.loaded += len(raw) - len(raw) % 8

    def take(self, mid: str) -> str:
        """`new` (now counted), `seen` (counted before) or `full` (not counted: the bound)"""
        k = self.key(mid)
        if k in self.ids:
            return "seen"
        if len(self.ids) >= self.limit:
            return "full"
        self.ids.add(k)
        self.new.append(k)
        return "new"

    def flush(self) -> int:
        """Append the ids taken since the last flush; returns the file's length, which the
        state about to be written records as committed"""
        if self.path is None or not self.new:
            self.new = []
            return self.loaded
        raw = b"".join(k.to_bytes(8, "big") for k in self.new)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, raw)
            os.fsync(fd)
        finally:
            os.close(fd)
        self.loaded += len(raw)
        self.new = []
        return self.loaded


def _units(n: int, k: int, i: int) -> int:
    """Share `i` of `k` of `n` (largest remainder: the shares sum to `n` exactly)"""
    base, rem = divmod(n, k)
    return base + (1 if i < rem else 0)


def _zero() -> dict[str, Any]:
    return {**dict.fromkeys(KEYS, 0), "api_units": 0}


def _ts(obj: dict[str, Any]) -> float | None:
    raw = obj.get("timestamp")
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _int(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(_text_of(b.get("text") if b.get("type") == "text" else b.get("content"))
                        if isinstance(b, dict) else "" for b in content)
    return ""


def _prompt(obj: dict[str, Any]) -> str | None:
    """The text of a user entry that starts a turn, else None (it continues the turn)"""
    if obj.get("isMeta") or obj.get("isCompactSummary"):
        return None
    msg = obj.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        text = " ".join(b.get("text", "") for b in content
                        if isinstance(b, dict) and b.get("type") == "text")
    elif isinstance(content, str):
        text = content
    else:
        return None
    if not text.strip() or text.startswith(STOP_FEEDBACK):
        return None
    return text


def _call(obj: dict[str, Any]) -> tuple[str, str, dict[str, int]] | None:
    msg = obj.get("message")
    if obj.get("isApiErrorMessage") or not isinstance(msg, dict):
        return None
    mid, model, u = msg.get("id"), msg.get("model"), msg.get("usage")
    if model == SYNTHETIC or not isinstance(mid, str) or not mid or not isinstance(u, dict):
        return None
    write = _int(u.get("cache_creation_input_tokens"))
    split = u.get("cache_creation")
    counts = {"input": _int(u.get("input_tokens")), "output": _int(u.get("output_tokens")),
              "cache_read": _int(u.get("cache_read_input_tokens")), "cache_write": write,
              "cache_write_5m": 0, "cache_write_1h": 0, "cache_write_unsplit": 0}
    if isinstance(split, dict):
        counts["cache_write_5m"] = _int(split.get("ephemeral_5m_input_tokens"))
        counts["cache_write_1h"] = _int(split.get("ephemeral_1h_input_tokens"))
    else:
        counts["cache_write_unsplit"] = write
    return mid, str(model or "unknown"), counts


# -- what a turn names

#: After an id or a PR number: not a word character, `-`, nor a `.` that goes on (so `o-1.5`
#: is not `o-1`, while a sentence ending in `o-1.` still names it)
_AFTER = r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9_-])"
_REPO_PART = r"[A-Za-z0-9_.-]+"
#: Repositories a text names: a GitHub URL, `--repo`/`-R owner/repo`, `owner/repo#n`
_REPOS = (re.compile(rf"github\.com[/:]({_REPO_PART})/({_REPO_PART})", re.I),
          re.compile(rf"(?:--repo|-R)[= ]+(?:https?://github\.com/)?({_REPO_PART})/"
                     rf"({_REPO_PART})"),
          re.compile(rf"(?<![\w/.-])({_REPO_PART})/({_REPO_PART})#\d"))
MAX_REPOS = 20


def _repo(owner: str, name: str) -> str:
    name = name.removesuffix(".git").rstrip(".")
    return f"{owner}/{name}".lower()


def repos_named(text: str) -> set[str]:
    return {_repo(o, n) for pat in _REPOS for o, n in pat.findall(text)}


class Alias:
    """How a turn names one order: `strong` patterns (its id, its cluster id, the URL of its
    PR in its own repo) and a `weak` one (`PR #<n>`, `gh pr <verb> <n>`), which counts only
    when the turn names no other repository"""

    def __init__(self, order_id: str, words: list[str], pr: int | None, repo: str | None):
        self.order_id, self.repo = order_id, (repo or "").lower() or None
        self.strong = [re.compile(r"(?<![A-Za-z0-9_.-])" + re.escape(w) + _AFTER)
                       for w in words]
        self.weak: re.Pattern[str] | None = None
        if pr is not None:
            if self.repo:
                owner, _, name = self.repo.partition("/")
                self.strong.append(re.compile(
                    rf"github\.com/{re.escape(owner)}/{re.escape(name)}/pull/{pr}{_AFTER}",
                    re.I))
            self.weak = re.compile(rf"(?:(?<![\w-])PR\s*#?|(?<![\w-])gh\s+pr\s+[a-z-]+\s+#?)"
                                   rf"{pr}{_AFTER}", re.I)


def aliases(data: dict[str, Any], project: str) -> list[Alias]:
    """How each order of `project` the client knows is named"""
    out: list[Alias] = []
    known = dict(data.get("orders") or {})
    for oid, entry in ((data.get("lead_calls") or {}).get("orders") or {}).items():
        known.setdefault(oid, {"project": entry.get("project")})
    for oid, o in sorted(known.items()):
        if (o or {}).get("project") != project:
            continue
        cid = o.get("cluster_id")
        pr = o.get("pr")
        repo = o.get("repo")
        out.append(Alias(oid, [oid] + ([cid] if isinstance(cid, str) and cid else []),
                         pr if isinstance(pr, int) and not isinstance(pr, bool) else None,
                         repo if isinstance(repo, str) and "/" in repo else None))
    return out


def mentions(text: str, pats: list[Alias]) -> list[str]:
    """The orders `text` alone names (a weak PR mention counts unless it names another repo)"""
    turn = _new_turn(None, False, [])
    _mention(turn, text, pats)
    return _orders_of(turn, pats)


def _mention(turn: dict[str, Any], text: str, pats: list[Alias]) -> None:
    if not text:
        return
    strong, weak = set(turn["orders"]), set(turn["weak"])
    for a in pats:
        if a.order_id in strong:
            continue
        if any(p.search(text) for p in a.strong):
            strong.add(a.order_id)
        elif a.weak is not None and a.weak.search(text):
            weak.add(a.order_id)
    turn["orders"], turn["weak"] = sorted(strong), sorted(weak - strong)
    repos = set(turn["repos"]) | repos_named(text)
    turn["repos"] = sorted(repos)[:MAX_REPOS] if len(repos) <= MAX_REPOS else ["*"]
    turn["agents"] = sorted(set(turn["agents"]) | set(_AGENT.findall(text)))


def _orders_of(turn: dict[str, Any], pats: list[Alias]) -> list[str]:
    repo = {a.order_id: a.repo for a in pats}
    named = set(turn["repos"])
    out = set(turn["orders"])
    for oid in turn["weak"]:
        own = repo.get(oid)
        if not named or (own is not None and named <= {own}):
            out.add(oid)
    return sorted(out)


# -- reading lines


def _lines(f: Any, offset: int, budget: int, skipping: bool
           ) -> tuple[list[tuple[int, bytes]], int, bool, int, bool]:
    """Complete lines from `offset`: (lines with their start, the offset after them, still
    skipping, lines skipped, stopped at the budget). A line longer than `MAX_LINE` is never
    buffered whole: it is skipped to its newline (`skipped`) and the offset moves past it"""
    f.seek(offset)
    lines: list[tuple[int, bytes]] = []
    buf = bytearray()
    start = pos = offset
    skipped = 0
    while True:
        block = f.read(BLOCK)
        if not block:
            return lines, (pos if skipping else start), skipping, skipped, False
        i = 0
        while i < len(block):
            nl = block.find(b"\n", i)
            end = len(block) if nl < 0 else nl + 1
            if skipping:
                pos += end - i
                i = end
                if nl >= 0:
                    skipping, start = False, pos
                elif pos - offset >= budget:
                    return lines, pos, True, skipped, True
                continue
            buf += block[i:end]
            i = end
            if nl < 0:
                if len(buf) > MAX_LINE:
                    skipping, skipped, pos = True, skipped + 1, start + len(buf)
                    buf.clear()
                continue
            lines.append((start, bytes(buf)))
            start += len(buf)
            buf.clear()
            if start - offset >= budget:
                return lines, start, False, skipped, True


def _tail(f: Any, offset: int) -> str | None:
    if offset <= 0:
        return None
    f.seek(max(0, offset - TAIL))
    return hashlib.blake2b(f.read(min(TAIL, offset)), digest_size=8).hexdigest()


def _advance(path: Path, cur: dict[str, Any], budget: int
             ) -> tuple[list[tuple[int, bytes]], bool, float, int, bool] | None:
    """The new complete lines of `path` past `cur["offset"]`, `cur` moved after them: (lines,
    stopped at the budget, mtime, bytes read, replaced). A file that is not the one read
    before (another inode, shorter than the offset, other bytes just before it) is read again
    from its start: its calls already counted are skipped by id. None: missing"""
    try:
        with open(path, "rb") as f:
            st = os.fstat(f.fileno())
            offset = int(cur.get("offset") or 0)
            replaced = bool(offset) and (cur.get("ino") not in (None, st.st_ino)
                                         or st.st_size < offset
                                         or _tail(f, offset) != cur.get("tail"))
            if replaced:
                offset = 0
                cur["resets"] = int(cur.get("resets") or 0) + 1
                cur["skipping"] = False
            lines, end, skipping, skipped, capped = _lines(f, offset, budget,
                                                           bool(cur.get("skipping")))
            capped = capped and end < st.st_size
            cur.update(offset=end, ino=st.st_ino, tail=_tail(f, end), skipping=skipping,
                       skipped_lines=int(cur.get("skipped_lines") or 0) + skipped,
                       mtime=st.st_mtime, missing=False, size=st.st_size)
    except OSError:
        cur["missing"] = True
        return None
    return lines, capped, st.st_mtime, end - offset, replaced


def _obj(line: bytes) -> dict[str, Any] | None:
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


# -- attributing


class _Ctx:
    def __init__(self, data: dict[str, Any], usage: dict[str, Any], seen: Seen, now: float):
        self.data, self.usage, self.seen, self.now = data, usage, seen, now


def _project_of(data: dict[str, Any], oid: str) -> str | None:
    return (((data.get("orders") or {}).get(oid) or {}).get("project")
            or (((data.get("lead_calls") or {}).get("orders") or {}).get(oid) or {}).get(
                "project"))


def _bucket(acc: dict[str, Any], model: str, counts: dict[str, int], i: int, k: int,
            sub: bool) -> None:
    """Share `i` of `k` of one call into `acc` (`by_model`, and `subagent_by_model` for a
    subagent's call); `api_units`: 1 call = `API_UNIT` units"""
    share = {name: _units(counts[name], k, i) for name in KEYS}
    share["api_units"] = _units(API_UNIT, k, i)
    for key in ("by_model", *(("subagent_by_model",) if sub else ())):
        m = acc.setdefault(key, {}).setdefault(model, _zero())
        for name, n in share.items():
            m[name] = int(m.get(name) or 0) + n


#: Order ids an `uncounted` record keeps; past it the record names none (`named_overflow`)
MAX_NAMED = 1000


def _named(rec: dict[str, Any], orders: list[str], now: float) -> None:
    """An `uncounted` record's `named`: the orders its calls' turns named (a turn naming none
    is no order's). A record from before `named` keeps `named_unknown_until`: its earlier calls
    could be any order's up to then"""
    if "named" not in rec:
        rec["named"] = []
        if rec.get("by_model"):
            rec["named_unknown_until"] = float(rec.get("last") or now)
    named = set(rec["named"]) | set(orders)
    if len(named) > MAX_NAMED:
        rec["named_overflow_until"] = now
        named = set(rec["named"])
    rec["named"] = sorted(named)


def _emit(ctx: _Ctx, t: dict[str, Any], orders: list[str],
          calls: Iterable[tuple[str, str, dict[str, int]]], sub: bool) -> None:
    """Count each call not counted before (by id, across every transcript). Every call read
    lands in exactly one class, so the classes rebuild the whole:
    - split equally between `orders`, each into the lead's bucket of its project (`orders`)
      or, from a session that is not (yet) that project's lead, `other`;
    - naming none: the `unattributed` bucket of the projects this session leads, else
      `ignored` (split between the projects it was seen for);
    - past the id store's bound: `uncounted` (split likewise).
    What a session adds while not a project's lead is also kept on its transcript (`held`),
    so that it moves to the lead's buckets once the session is recognised as the lead"""
    for mid, model, counts in calls:
        taken = ctx.seen.take(mid)
        if taken == "seen":
            continue
        # every distinct call read, once, whatever bucket it lands in (`read`: the
        # reconciliation's independent side)
        _bucket(ctx.usage["read"], model, counts, 0, 1, False)
        leads = t.get("leads") or []
        projects = t.get("projects") or []
        held = t.setdefault("held", {})
        targets: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
        if taken == "full":
            targets = [(ctx.usage["uncounted"].setdefault(p, {}), None) for p in projects]
            for rec, _ in targets:  # whose they could have been (`_named`)
                _named(rec, orders, ctx.now)
        elif orders:
            for oid in orders:
                project = _project_of(ctx.data, oid)
                if project in leads:
                    targets.append((ctx.usage["orders"].setdefault(oid, {"project": project}),
                                    None))
                else:
                    targets.append((ctx.usage["other"].setdefault(oid, {"project": project}),
                                    held.setdefault("other", {}).setdefault(oid, {})))
        elif leads:
            targets = [(ctx.usage["unattributed"].setdefault(p, {}), None) for p in leads]
        else:
            targets = [(ctx.usage["ignored"].setdefault(p, {}),
                        held.setdefault("ignored", {}).setdefault(p, {})) for p in projects]
        for i, (rec, mirror) in enumerate(targets):
            _bucket(rec, model, counts, i, len(targets), sub)
            if mirror is not None:
                _bucket(mirror, model, counts, i, len(targets), sub)
            rec["last"] = ctx.now
            sessions = rec.setdefault("sessions", [])
            if t["session_id"] not in sessions:
                sessions.append(t["session_id"])


def _move(src: dict[str, Any] | None, dst: dict[str, Any], part: dict[str, Any], sid: str,
          now: float) -> None:
    """Move counts `part` out of bucket `src` into `dst`"""
    for key in ("by_model", "subagent_by_model"):
        for model, counts in (part.get(key) or {}).items():
            into = dst.setdefault(key, {}).setdefault(model, _zero())
            out = ((src or {}).get(key) or {}).get(model)
            for name, n in counts.items():
                into[name] = int(into.get(name) or 0) + int(n)
                if out is not None:
                    out[name] = int(out.get(name) or 0) - int(n)
    dst["last"] = max(float(dst.get("last") or 0), float((src or {}).get("last") or now))
    if sid not in dst.setdefault("sessions", []):
        dst["sessions"].append(sid)
    if src is not None and sid in (src.get("sessions") or []):
        src["sessions"].remove(sid)


def _empty(rec: dict[str, Any]) -> bool:
    return not any(int(n) for key in ("by_model", "subagent_by_model")
                   for counts in (rec.get(key) or {}).values() for n in counts.values())


def promote(data: dict[str, Any], usage: dict[str, Any], t: dict[str, Any],
            project: str, now: float) -> None:
    """The session of transcript `t` is now `project`'s lead: what it added before, while it
    was not, moves to the lead's buckets (its turns naming the project's orders from `other`
    to `orders`, its turns naming none from `ignored` to `unattributed`)"""
    held = t.get("held") or {}
    sid = t.get("session_id") or ""
    for oid, part in list((held.get("other") or {}).items()):
        if _project_of(data, oid) != project:
            continue
        src = usage["other"].get(oid)
        _move(src, usage["orders"].setdefault(oid, {"project": project}), part, sid, now)
        del held["other"][oid]
        if src is not None and _empty(src):
            del usage["other"][oid]
    part = (held.get("ignored") or {}).pop(project, None)
    if part:
        src = usage["ignored"].get(project)
        _move(src, usage["unattributed"].setdefault(project, {}), part, sid, now)
        if src is not None and _empty(src):
            del usage["ignored"][project]


def _new_turn(ts: float | None, continued: bool, carry: list[str]) -> dict[str, Any]:
    return {"start": ts, "last": ts, "continued": continued, "orders": sorted(carry),
            "weak": [], "repos": [], "agents": [], "calls": []}


def _open(t: dict[str, Any], ts: float | None, continued: bool) -> dict[str, Any]:
    spans = t.setdefault("turns", [])
    if spans and spans[-1][1] is None and ts is not None:
        spans[-1][1] = ts  # the turn before ends where this one starts
    turn = _new_turn(ts, continued, list(t.get("carry") or []) if continued else [])
    t["open"] = turn
    return turn


def _close(ctx: _Ctx, t: dict[str, Any], end: float | None, pats: list[Alias]) -> None:
    """Count the open turn: each new call split between the orders it named"""
    turn = t.get("open")
    if turn is None:
        return
    t["open"] = None
    orders = _orders_of(turn, pats)
    _emit(ctx, t, orders, [tuple(c) for c in turn["calls"]], False)
    spans = t.setdefault("turns", [])
    spans.append([turn["start"], end, orders, turn["agents"]])
    del spans[:-KEEP_TURNS]
    t["carry"] = orders


def _feed(ctx: _Ctx, t: dict[str, Any], obj: dict[str, Any], pats: list[Alias]) -> None:
    kind, ts = obj.get("type"), _ts(obj)
    msg = obj.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if kind == "user":
        prompt = _prompt(obj)
        if prompt is not None:
            _close(ctx, t, ts, pats)
            turn = _open(t, ts, False)
            _mention(turn, prompt, pats)
            return
        turn = t.get("open") or _open(t, ts, True)
        _mention(turn, _text_of(content), pats)
        extra = obj.get("toolUseResult")
        if isinstance(extra, dict | list):
            _mention(turn, json.dumps(extra, sort_keys=True), pats)
        elif isinstance(extra, str):
            _mention(turn, extra, pats)
    elif kind == "assistant":
        turn = t.get("open") or _open(t, ts, True)
        if isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    _mention(turn, json.dumps(b.get("input"), sort_keys=True), pats)
        c = _call(obj)
        if c is not None and all(c[0] != x[0] for x in turn["calls"]):
            turn["calls"].append(list(c))
            if len(turn["calls"]) >= MAX_PENDING:  # a bounded open turn: count it so far
                _close(ctx, t, None, pats)
                return
    else:
        return
    if ts is not None and t.get("open") is not None:
        t["open"]["last"] = ts


def _read_main(ctx: _Ctx, path: str, t: dict[str, Any], pats: list[Alias], settle_s: float,
               budget: int) -> int:
    if t.get("skipped_lines") and "skipped_spans" not in t:
        # skipped before their times were kept: some time up to now
        t["skipped_spans"] = [[None, ctx.now, int(t["skipped_lines"])]]
    before = int(t.get("skipped_lines") or 0)
    after_ts = t.get("read_through")
    got = _advance(Path(path), t, budget)
    if got is None:
        _gone(ctx.now, t)
        return 0
    t.pop("gone_at", None)  # here again: what it lost before stays in `lost_periods`
    lines, capped, mtime, used, replaced = got
    if replaced:  # another file now: its turns start afresh (ids already counted skip)
        t.update(open=None, carry=None)
    for _start, line in lines:
        obj = _obj(line)
        if obj is not None:
            _through(t, obj)
            _feed(ctx, t, obj, pats)
    if int(t.get("skipped_lines") or 0) > before:
        # a skipped line was written after the last line read before it, by the file's mtime
        _span(t, after_ts, mtime, int(t["skipped_lines"]) - before)
    if not capped and ctx.now - mtime >= settle_s:
        _close(ctx, t, None, pats)  # idle: count the open turn; a continuation keeps its orders
    _quiet(t, ctx.now)
    return used


def _quiet(cur: dict[str, Any], now: float) -> None:
    """`quiet`: at this poll the file was read to its end, with no open turn, and left
    unmodified for `GONE_QUIET_S` (set and cleared only when that changes: the state is
    written only on change)"""
    turn = cur.get("open")
    done = (int(cur.get("size") or 0) <= int(cur.get("offset") or 0)
            and not cur.get("skipping")
            and not (isinstance(turn, dict) and turn.get("calls"))
            and now - float(cur.get("mtime") or now) >= GONE_QUIET_S)
    if done:
        cur["quiet"] = True
    else:
        cur.pop("quiet", None)


def _through(cur: dict[str, Any], obj: dict[str, Any]) -> None:
    """`read_through`: the latest time of a line read from the file"""
    ts = _ts(obj)
    if ts is not None:
        cur["read_through"] = max(float(cur.get("read_through") or ts), ts)


#: Skipped-line and lost periods kept per file; past it the oldest two merge
MAX_SPANS = 32
#: A file found gone counts as read to its end only when, at the last poll that still saw it,
#: it had been read to its end and left unmodified for this long. Claude Code's retention
#: (`cleanupPeriodDays`, whole days) deletes only files idle at least a day: such a file was
#: seen quiet for a day and lost nothing. One deleted sooner may have grown between our last
#: poll and its deletion: its data from that poll's view on is possibly lost
GONE_QUIET_S = 86400.0


def _span(t: dict[str, Any], start: float | None, end: float, n: int) -> None:
    spans = t.setdefault("skipped_spans", [])
    spans.append([start, end, n])
    while len(spans) > MAX_SPANS:
        a, b = spans[0], spans[1]
        spans[:2] = [[None if a[0] is None or b[0] is None else min(a[0], b[0]),
                      max(a[1], b[1]), a[2] + b[2]]]


def _lost_period(cur: dict[str, Any], now: float) -> dict[str, Any] | None:
    """The period of data a file found gone at `now` may have taken uncounted (`{from,
    until}`; `from` null when unknown), or None when it lost nothing: at its last poll it had
    been read to its end, with no open turn, and left unmodified for `GONE_QUIET_S` (`quiet`)"""
    if cur.get("quiet"):
        return None
    size, mtime = cur.get("size"), cur.get("mtime")
    offset = int(cur.get("offset") or 0)
    turn = cur.get("open")
    pending = isinstance(turn, dict) and bool(turn.get("calls"))
    unread = size is not None and (int(size) > offset or bool(cur.get("skipping")))
    start: float | None = None
    if size is not None and mtime is not None:
        # unread bytes come after the last line read; bytes appended after the last poll
        # after the modification it saw; an open turn's calls from its start
        through = cur.get("read_through")
        start = (None if through is None else float(through)) if unread else float(mtime)
        if pending and isinstance(turn, dict):
            first = turn.get("start")
            start = None if start is None or first is None else min(start, float(first))
    return {"from": start, "until": now}


def _gone(now: float, cur: dict[str, Any], orders: Any = False) -> None:
    """A file found gone (`missing`): when (`gone_at`), and the period of data it may have
    taken uncounted (`_lost_period`, kept in `lost_periods`; a subagent file's also with the
    orders of the turn that spawned it, `orders`: null when not known yet)"""
    if cur.get("gone_at") is not None:
        return
    cur["gone_at"] = now
    cur["missing"] = True
    p = _lost_period(cur, now)
    if p is None:
        return
    if orders is not False:
        p["orders"] = orders
    periods = cur.setdefault("lost_periods", [])
    periods.append(p)
    while len(periods) > MAX_SPANS:
        a, b = periods[0], periods[1]
        merged: dict[str, Any] = {
            "from": None if a["from"] is None or b["from"] is None
            else min(a["from"], b["from"]), "until": max(a["until"], b["until"])}
        if orders is not False:
            oa, ob = a.get("orders"), b.get("orders")
            merged["orders"] = None if oa is None or ob is None else sorted({*oa, *ob})
        periods[:2] = [merged]


_AGENT = re.compile(r"agent[-_ ]?[Ii]d[\"']?\s*[:=]\s*[\"']?([A-Za-z0-9_-]{6,64})")


def _first_ts(path: Path) -> float | None:
    try:
        with open(path, "rb") as f:
            for _ in range(50):
                line = f.readline(BLOCK)
                if not line:
                    return None
                obj = _obj(line)
                if obj is not None and _ts(obj) is not None:
                    return _ts(obj)
    except OSError:
        return None
    return None


def _spawned_by(sub: Path, t: dict[str, Any]) -> list[str] | bool:
    """The orders of the counted turn that spawned subagent file `sub`; [] for one older
    than the turns kept; False while its turn is still open (read it later)"""
    agent = sub.stem.removeprefix("agent-")
    spans = t.get("turns") or []
    for span in spans:
        if agent and agent in (span[3] or []):
            return list(span[2])
    first = _first_ts(sub)
    if first is None:
        return False
    turn = t.get("open")
    if turn is not None and turn.get("start") is not None and first >= turn["start"]:
        return False
    for start, end, orders, _ in spans:
        if start is not None and start <= first and (end is None or first < end):
            return list(orders)
    return [] if spans or t.get("pruned") else False


def _read_subagents(ctx: _Ctx, path: str, t: dict[str, Any], budget: int) -> int:
    directory = Path(path).with_suffix("") / "subagents"
    try:
        files = sorted(directory.glob("*.jsonl"))
    except OSError:
        return 0
    subs = t.setdefault("subagents", {})
    names = {f.name for f in files}
    for name, cur in subs.items():  # a file the glob no longer lists: gone
        if name not in names:
            _gone(ctx.now, cur, cur.get("orders"))
    used = 0
    for sub in files:
        if used >= budget:
            break
        s = subs.setdefault(sub.name, {"offset": 0, "orders": None})
        if s["orders"] is None:
            spawned = _spawned_by(sub, t)
            if spawned is False:
                continue
            s["orders"] = spawned
        got = _advance(sub, s, budget - used)
        if got is None:
            _gone(ctx.now, s, s.get("orders"))
            continue
        s.pop("gone_at", None)
        lines, _capped, _mtime, n, _replaced = got
        used += n
        for _start, line in lines:
            obj = _obj(line)
            if obj is not None:
                _through(s, obj)
            c = None if obj is None or obj.get("type") != "assistant" else _call(obj)
            if c is not None:
                _emit(ctx, t, list(s["orders"]), [c], True)
        _quiet(s, ctx.now)
    return used


# -- which sessions, and pruning


def is_lead(session: dict[str, Any], project: str, checkouts: Mapping[str, str]) -> bool:
    """Whether a sighted session is `project`'s lead: its cwd inside the project's registered
    checkout (`lead_checkouts`), the longest registered checkout holding it (nested checkouts:
    the inner project's); for a project with none registered, its name is
    `cluster-lead-<project>`"""
    root = checkouts.get(project)
    if root:
        cwd = session.get("cwd")
        if not isinstance(cwd, str) or not cwd:
            return False
        c = os.path.normpath(cwd)
        holding = [r for r in (os.path.normpath(os.path.expanduser(v))
                               for v in checkouts.values())
                   if c == r or c.startswith(r.rstrip(os.sep) + os.sep)]
        own = os.path.normpath(os.path.expanduser(root))
        return own in holding and len(own) == max(len(r) for r in holding)
    return session.get("name") == f"cluster-lead-{project}"


def transcripts(data: dict[str, Any], checkouts: Mapping[str, str] | None = None
                ) -> dict[str, dict[str, Any]]:
    """{transcript path: {session_id, projects, leads}} of every session seen calling verbs;
    `leads`: the projects it is the lead of (`is_lead`)"""
    checkouts = checkouts or {}
    out: dict[str, dict[str, Any]] = {}
    calls = data.get("lead_calls") or {}
    orders = data.get("orders") or {}

    def add(sid: str, s: dict[str, Any], project: Any) -> None:
        path = s.get("transcript")
        if not isinstance(path, str) or not path or not isinstance(project, str):
            return
        t = out.setdefault(path, {"session_id": sid, "projects": [], "leads": []})
        if project not in t["projects"]:
            t["projects"].append(project)
        if project not in t["leads"] and is_lead(s, project, checkouts):
            t["leads"].append(project)

    for oid, entry in (calls.get("orders") or {}).items():
        project = (orders.get(oid) or {}).get("project") or entry.get("project")
        for sid, s in (entry.get("sessions") or {}).items():
            add(sid, s, project)
    for project, sessions in (calls.get("projects") or {}).items():
        for sid, s in sessions.items():
            add(sid, s, project)
    for t in out.values():
        t["projects"].sort()
        t["leads"].sort()
    return out


def prune(data: dict[str, Any], now: float, keep_days: float) -> None:
    """Orders in a final state whose last lead call is older than `keep_days` keep only their
    totals (their sightings and session lists go); transcripts not modified for as long keep
    their position and totals, not their turns"""
    horizon = now - keep_days * 86400
    usage = data.get("lead_usage") or {}
    sightings = (data.get("lead_calls") or {}).get("orders") or {}
    orders = data.get("orders") or {}
    for kind in ("orders", "other"):
        for oid, rec in (usage.get(kind) or {}).items():
            state = (orders.get(oid) or {}).get("state")
            if (not rec.get("pruned") and (oid not in orders or state in TERMINAL)
                    and float(rec.get("last") or now) < horizon):
                rec.pop("sessions", None)
                rec["pruned"] = True
                sightings.pop(oid, None)
    for t in (usage.get("transcripts") or {}).values():
        if (not t.get("pruned") and t.get("open") is None
                and float(t.get("mtime") or now) < horizon):
            t.update(turns=[], carry=None, pruned=True)


#: The buckets every call read lands in exactly one of (`_emit`)
BUCKETS = ("orders", "other", "unattributed", "ignored", "uncounted")


def baseline(usage: dict[str, Any]) -> dict[str, dict[str, int]]:
    """The counts per model of every bucket summed: where the `read` counter starts on a
    state that has none (it was added later), so that it balances from then on"""
    out: dict[str, dict[str, int]] = {}
    for kind in BUCKETS:
        for rec in (usage.get(kind) or {}).values():
            for model, counts in (rec.get("by_model") or {}).items():
                acc = out.setdefault(model, _zero())
                for name, n in counts.items():
                    acc[name] = int(acc.get(name) or 0) + int(n)
    return out


def read(data: dict[str, Any], now: float, settle_s: float = DEFAULT_SETTLE_S,
         seen: Seen | None = None, *, checkouts: Mapping[str, str] | None = None,
         keep_days: float = DEFAULT_KEEP_DAYS, budget_bytes: int = TICK_BYTES,
         budget_s: float = TICK_SECONDS,
         clock: Callable[[], float] = time.monotonic) -> bool:
    """Read the sighted sessions' transcripts into `data["lead_usage"]`, in place, within a
    budget of bytes and seconds (the next read resumes where this one stopped). Run on a
    snapshot, outside the state's lock: the loop writes `lead_usage` and `lead_calls` back.
    Returns whether anything changed"""
    seen = Seen() if seen is None else seen
    usage = data.setdefault("lead_usage", {})
    before = json.dumps([usage, data.get("lead_calls")], sort_keys=True, default=str)
    for key in ("orders", "other", "unattributed", "ignored", "uncounted", "transcripts"):
        usage.setdefault(key, {})
    if "read" not in usage:  # a state from before the counter: it starts from what is there
        usage["read"] = {"by_model": baseline(usage), "since": now}
    usage["settle_s"] = settle_s  # the report's tail after an order's end (`leadview`)
    ctx = _Ctx(data, usage, seen, now)
    paths = sorted(transcripts(data, checkouts).items())
    for path, info in paths:  # a session recognised as a lead since: its earlier calls move
        t = usage["transcripts"].get(path)
        if t is None:
            continue
        for project in info["leads"]:
            if project not in (t.get("leads") or []):
                promote(data, usage, t, project, now)
        t.update(session_id=info["session_id"], projects=info["projects"],
                 leads=info["leads"])
    resume = usage.get("resume_at")
    if resume:
        paths = [p for p in paths if p[0] >= resume] + [p for p in paths if p[0] < resume]
    usage["resume_at"] = None
    left, started = budget_bytes, clock()
    for path, info in paths:
        if left <= 0 or clock() - started >= budget_s:
            usage["resume_at"] = path
            break
        t = usage["transcripts"].setdefault(path, {"offset": 0, "open": None, "carry": None,
                                                   "turns": [], "subagents": {}})
        t.update(session_id=info["session_id"], projects=info["projects"],
                 leads=info["leads"])
        pats = [a for project in info["projects"] for a in aliases(data, project)]
        left -= _read_main(ctx, path, t, pats, settle_s, min(FILE_BUDGET, max(left, 0)))
        left -= _read_subagents(ctx, path, t, min(FILE_BUDGET, max(left, 0)))
    prune(data, now, keep_days)
    changed = before != json.dumps([usage, data.get("lead_calls")], sort_keys=True,
                                   default=str)
    if changed or usage.get("read_at") is None:
        usage["read_at"] = now
        return True
    return False


# -- shared with the cluster's own subagent counting (`cluster.subagents`)
#
# A cluster session's subagent files are counted the same way as the project lead's: a file is
# read incrementally from a stored cursor (`advance`: a file replaced, shortened or rewritten is
# read again from its start, a line longer than `MAX_LINE` is skipped), and a call counts once
# by its `message.id` digest (`message_key`) across every file reachable. These names are that
# reader's public surface; the cluster side imports them lazily (nothing here imports it).


def message_key(mid: str) -> int:
    """The 8-byte digest a counted call is remembered by (`Seen.key`)"""
    return Seen.key(mid)


def tail_digest(f: Any, offset: int) -> str | None:
    """The digest of the `TAIL` bytes just before `offset` (a cursor's `tail`: the file is still
    the one read)"""
    return _tail(f, offset)


def parse_line(line: bytes) -> dict[str, Any] | None:
    return _obj(line)


def parse_call(obj: dict[str, Any]) -> tuple[str, str, dict[str, int]] | None:
    """(message id, model, counts) of an assistant entry that is an API call, else None"""
    return _call(obj)


def timestamp(obj: dict[str, Any]) -> float | None:
    return _ts(obj)
