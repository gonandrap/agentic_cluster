"""The client-side project lead's usage, attributed to orders (docs/client.md "Lead cost")

Each project has one long-lived Claude Code session outside the cluster (the project lead):
it writes and pushes orders, reads `status`/`events`/`report`, answers, relays feedback and
verifies the final PR. It has no hook and no session row, so the cluster never counts it. This
module counts it, mechanically (no model call), in two halves:

**Sightings** (`note`, run inside every `cluster client ...` verb and every client verb of the
cluster that names an order or a project). The calling Claude session is found from the
process itself (`caller`), in this order:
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
`{transcript, name, first, last, calls}`. A lead restarted under a new session id is a second
session of the same order.

**Reading** (`read`, a step of the client loop). Every transcript seen for a project is read
incrementally. The unit of attribution is the **turn** (a user prompt to the next one: tool
results, Stop-hook feedback and compaction summaries continue it), not the API call: an
order's id is typically named once (in the prompt, a `cluster ... --order` call or its result)
while the calls before and after it in the same turn serve the same request; per call, most
calls would name nothing. A turn's orders are those whose id, cluster id (`k-...`) or PR to the
default branch (`#<n>`, `/pull/<n>`) appear in its prompt, its tool calls' inputs or its tool
results (assistant prose is not read). Each API call of the turn (a distinct `message.id`;
`<synthetic>` and API-error entries are not calls) is split equally between them (tokens by
integer division, the remainder to the first orders by id; `api_calls` as a fraction); a turn
naming none goes to the project's `unattributed` bucket (split equally when the transcript was
seen for several projects). So attributed + unattributed = everything the lead's transcripts
hold. Subagent transcripts (`<session>/subagents/*.jsonl`) go wholly to the turn that spawned
them: the finalized turn whose text names the file's agent id, else the one whose time span
holds the subagent's first entry; they are also kept apart as `subagent` counts.

A turn is counted once it is closed (the next prompt is in the file) or the file has been idle
for `settle_seconds`; an open turn is re-read from its first line at the next read. Nothing is
counted twice: each transcript keeps the offset it has counted to and the last message ids
counted (one message's lines may straddle a read). A file shorter than its offset (rewritten)
counts nothing and restarts at its end (`resets`); a missing one is marked `missing` and
skipped. Cache reads of a long-lived lead are large on every call: they are its real cost and
are kept, apart, as everywhere.
"""

import json
import os
import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

#: Set by the client loop for its own `cluster` children: they record no sighting
LOOP_ENV = "CLUSTER_CLIENT_LOOP"
#: A cluster session's own environment (identity.SESSION_ENV): counted by the cluster
SESSION_ENV = ("CLUSTER_SESSION", "CLUSTER_ROLE")
SPOOL = "lead_calls.jsonl"
MAX_BYTES = 16 * 1024 * 1024
MAX_PARENTS = 64
#: Kept per transcript: the last message ids counted, and the latest finalized turns' spans
RECENT_IDS = 200
KEEP_TURNS = 500
DEFAULT_SETTLE_S = 600.0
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
    """`{session_id, transcript, name}` of the Claude Code session running this process, or
    None (a cluster session, the loop's own child, or no Claude session found)"""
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
            "name": name if isinstance(name, str) else None}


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
    s = into.setdefault(rec["session_id"], {"transcript": None, "name": None,
                                            "first": rec["ts"], "last": rec["ts"], "calls": 0})
    s["first"] = min(float(s["first"]), float(rec["ts"]))
    s["last"] = max(float(s["last"]), float(rec["ts"]))
    s["calls"] = int(s.get("calls") or 0) + 1
    if rec.get("transcript"):
        s["transcript"] = rec["transcript"]
    if rec.get("name"):
        s["name"] = rec["name"]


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


def _zero() -> dict[str, Any]:
    return {**dict.fromkeys(KEYS, 0), "api_calls": 0.0}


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


class _Turn:
    def __init__(self, start: int, ts: float | None, text: str = "", continued: bool = False):
        self.start, self.ts, self.continued = start, ts, continued
        self.texts = [text] if text else []
        self.calls: list[tuple[str, str, dict[str, int]]] = []
        self.last_ts = ts

    @property
    def text(self) -> str:
        return "\n".join(self.texts)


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


def parse(data: bytes, offset: int) -> list[_Turn]:
    """The turns of complete lines `data` (read at byte `offset`); the first is `continued`
    when the data does not begin with a prompt. Tool inputs and results join a turn's text"""
    turns: list[_Turn] = []
    pos = offset
    for line in data.splitlines(keepends=True):
        start, pos = pos, pos + len(line)
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        ts = _ts(obj)
        kind = obj.get("type")
        if kind == "user":
            prompt = _prompt(obj)
            if prompt is not None:
                turns.append(_Turn(start, ts, prompt))
                continue
            if not turns:
                turns.append(_Turn(start, ts, continued=True))
            msg = obj.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            turns[-1].texts.append(_text_of(content))
            extra = obj.get("toolUseResult")
            if isinstance(extra, dict | list):
                turns[-1].texts.append(json.dumps(extra, sort_keys=True))
            elif isinstance(extra, str):
                turns[-1].texts.append(extra)
        elif kind == "assistant":
            if not turns:
                turns.append(_Turn(start, ts, continued=True))
            msg = obj.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        turns[-1].texts.append(json.dumps(b.get("input"), sort_keys=True))
            c = _call(obj)
            if c is not None:
                turns[-1].calls.append(c)
        else:
            continue
        if ts is not None and turns:
            turns[-1].last_ts = ts
    return turns


def aliases(data: dict[str, Any], project: str) -> list[tuple[re.Pattern[str], str]]:
    """(pattern, order id) for every order of `project` the client knows: its id, its cluster
    id and its PR to the default branch"""
    out: list[tuple[re.Pattern[str], str]] = []
    known = dict(data.get("orders") or {})
    for oid, entry in ((data.get("lead_calls") or {}).get("orders") or {}).items():
        known.setdefault(oid, {"project": entry.get("project")})
    for oid, o in known.items():
        if (o or {}).get("project") != project:
            continue
        words = [oid] + ([o["cluster_id"]] if isinstance(o.get("cluster_id"), str)
                         and o["cluster_id"] else [])
        for w in words:
            out.append((re.compile(r"(?<![A-Za-z0-9_.-])" + re.escape(w)
                                   + r"(?![A-Za-z0-9_-])"), oid))
        pr = o.get("pr")
        if isinstance(pr, int) and not isinstance(pr, bool):
            out.append((re.compile(rf"(?:(?<![\w&])#{pr}|/pull/{pr})(?!\d)"), oid))
    return out


def mentions(text: str, pats: list[tuple[re.Pattern[str], str]]) -> list[str]:
    return sorted({oid for pat, oid in pats if pat.search(text)})


def _split(n: int, k: int) -> list[int]:
    base, rem = divmod(n, k)
    return [base + (1 if i < rem else 0) for i in range(k)]


def _bucket(acc: dict[str, Any], model: str, counts: dict[str, int], i: int, k: int,
            sub: bool) -> None:
    """Share `i` of `k` of one call into `acc` (`by_model`, and `subagent_by_model` for a
    subagent's call)"""
    share = {name: _split(counts[name], k)[i] for name in KEYS}
    for key in ("by_model", *(("subagent_by_model",) if sub else ())):
        m = acc.setdefault(key, {}).setdefault(model, _zero())
        for name in KEYS:
            m[name] = int(m.get(name) or 0) + share[name]
        m["api_calls"] = round(float(m.get("api_calls") or 0) + 1.0 / k, 4)


def _add_call(usage: dict[str, Any], orders: list[str], projects: list[str], sid: str,
              model: str, counts: dict[str, int], sub: bool, data: dict[str, Any]) -> None:
    if orders:
        targets = [usage.setdefault("orders", {}).setdefault(o, {}) for o in orders]
        for o, t in zip(orders, targets, strict=True):
            t.setdefault("project", ((data.get("orders") or {}).get(o) or {}).get("project")
                         or (((data.get("lead_calls") or {}).get("orders") or {}).get(o)
                             or {}).get("project"))
    else:
        targets = [usage.setdefault("unattributed", {}).setdefault(p, {}) for p in projects]
    k = len(targets)
    for i, t in enumerate(targets):
        _bucket(t, model, counts, i, k, sub)
        sessions = t.setdefault("sessions", [])
        if sid not in sessions:
            sessions.append(sid)


def transcripts(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """{transcript path: {session_id, projects}} of every lead session seen"""
    out: dict[str, dict[str, Any]] = {}
    calls = data.get("lead_calls") or {}
    orders = data.get("orders") or {}

    def add(path: Any, sid: str, project: Any) -> None:
        if not isinstance(path, str) or not path or not isinstance(project, str):
            return
        t = out.setdefault(path, {"session_id": sid, "projects": []})
        if project not in t["projects"]:
            t["projects"].append(project)

    for oid, entry in (calls.get("orders") or {}).items():
        project = (orders.get(oid) or {}).get("project") or entry.get("project")
        for sid, s in (entry.get("sessions") or {}).items():
            add(s.get("transcript"), sid, project)
    for project, sessions in (calls.get("projects") or {}).items():
        for sid, s in sessions.items():
            add(s.get("transcript"), sid, project)
    for t in out.values():
        t["projects"].sort()
    return out


def _read_chunk(path: Path, offset: int) -> tuple[str, bytes, int, float]:
    """(status, complete lines from offset, file size, mtime); status `ok`, `capped` (the
    read stopped at `MAX_BYTES`), `missing` or `shrunk`"""
    try:
        with open(path, "rb") as f:
            st = os.fstat(f.fileno())
            if st.st_size < offset:
                return "shrunk", b"", st.st_size, st.st_mtime
            f.seek(offset)
            data = f.read(MAX_BYTES)
    except OSError:
        return "missing", b"", 0, 0.0
    end = data.rfind(b"\n")
    return ("capped" if len(data) >= MAX_BYTES else "ok", data[:end + 1] if end >= 0 else b"",
            st.st_size, st.st_mtime)


def _new_ids(state: dict[str, Any], turn: _Turn) -> list[tuple[str, str, dict[str, int]]]:
    recent = state.setdefault("recent_ids", [])
    out = []
    for mid, model, counts in turn.calls:
        if mid in recent:
            continue
        recent.append(mid)
        out.append((mid, model, counts))
    del recent[:-RECENT_IDS]
    return out


def _read_main(path: str, t: dict[str, Any], projects: list[str], data: dict[str, Any],
               usage: dict[str, Any], pats: list[tuple[re.Pattern[str], str]], now: float,
               settle_s: float) -> None:
    offset = int(t.get("offset") or 0)
    status, chunk, size, mtime = _read_chunk(Path(path), offset)
    t["missing"] = status == "missing"
    if status == "missing":
        return
    if status == "shrunk":
        t.update(offset=size, carry=None, resets=int(t.get("resets") or 0) + 1)
        return
    turns = parse(chunk, offset)
    if not turns:
        t["offset"] = offset + len(chunk)
        return
    capped = status == "capped"
    idle = now - mtime >= settle_s and offset + len(chunk) == size
    closed = turns if (idle or (capped and len(turns) == 1)) else turns[:-1]
    for i, turn in enumerate(closed):
        orders = mentions(turn.text, pats)
        if turn.continued and t.get("carry") is not None:
            orders = sorted(set(orders) | set(t["carry"]))
        for _mid, model, counts in _new_ids(t, turn):
            _add_call(usage, orders, projects, t["session_id"], model, counts, False, data)
        # its span runs to the next prompt (a subagent writes while the main file is quiet);
        # a turn counted while still the last stays open-ended until a prompt follows
        spans = t.setdefault("turns", [])
        if spans and spans[-1][1] is None and not turn.continued:
            spans[-1][1] = turn.ts
        nxt = turns[i + 1].ts if i + 1 < len(turns) else None
        spans.append([turn.ts, nxt, orders, _agent_ids(turn.text)])
        del spans[:-KEEP_TURNS]
        t["carry"] = orders
    if len(closed) == len(turns):
        t["offset"] = offset + len(chunk)
        t["open_since"] = None
    else:
        t["offset"] = turns[-1].start
        t["open_since"] = turns[-1].ts
        if closed:
            t["carry"] = None


_AGENT = re.compile(r"agent[-_ ]?[Ii]d[\"']?\s*[:=]\s*[\"']?([A-Za-z0-9_-]{6,64})")


def _agent_ids(text: str) -> list[str]:
    return sorted(set(_AGENT.findall(text)))


def _first_ts(path: Path) -> float | None:
    try:
        with open(path, "rb") as f:
            for _ in range(50):
                line = f.readline()
                if not line:
                    return None
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict) and _ts(obj) is not None:
                    return _ts(obj)
    except OSError:
        return None
    return None


def _spawned_by(sub: Path, t: dict[str, Any]) -> list[str] | bool:
    """The orders of the finalized turn that spawned subagent file `sub`; [] for one older
    than the turns kept; False while its turn is still open (read it later)"""
    agent = sub.stem.removeprefix("agent-")
    spans = t.get("turns") or []
    for span in spans:
        if agent and agent in (span[3] or []):
            return list(span[2])
    first = _first_ts(sub)
    if first is None:
        return False
    open_since = t.get("open_since")
    if open_since is not None and first >= open_since:
        return False
    for start, end, orders, _ in spans:
        if start is not None and start <= first and (end is None or first < end):
            return list(orders)
    return [] if spans else False


def _read_subagents(path: str, t: dict[str, Any], projects: list[str],
                    data: dict[str, Any], usage: dict[str, Any]) -> None:
    directory = Path(path).with_suffix("") / "subagents"
    try:
        files = sorted(directory.glob("*.jsonl"))
    except OSError:
        return
    subs = t.setdefault("subagents", {})
    for sub in files:
        s = subs.setdefault(sub.name, {"offset": 0, "orders": None, "recent_ids": []})
        if s["orders"] is None:
            spawned = _spawned_by(sub, t)
            if spawned is False:
                continue
            s["orders"] = spawned
        offset = int(s.get("offset") or 0)
        status, chunk, size, _ = _read_chunk(sub, offset)
        if status == "missing":
            continue
        if status == "shrunk":
            s.update(offset=size, resets=int(s.get("resets") or 0) + 1)
            continue
        for turn in parse(chunk, offset):
            for _mid, model, counts in _new_ids(s, turn):
                _add_call(usage, list(s["orders"]), projects, t["session_id"], model, counts,
                          True, data)
        s["offset"] = offset + len(chunk)


def read(data: dict[str, Any], now: float, settle_s: float = DEFAULT_SETTLE_S) -> None:
    """Read every lead transcript seen into `data["lead_usage"]`, in place (the caller holds
    the state's lock and writes it back)"""
    usage = data.setdefault("lead_usage", {})
    usage.setdefault("orders", {})
    usage.setdefault("unattributed", {})
    states = usage.setdefault("transcripts", {})
    for path, seen in sorted(transcripts(data).items()):
        t = states.setdefault(path, {"session_id": seen["session_id"], "offset": 0,
                                     "carry": None, "recent_ids": [], "turns": [],
                                     "subagents": {}, "missing": False, "resets": 0})
        t["projects"] = seen["projects"]
        pats = [p for project in seen["projects"] for p in aliases(data, project)]
        _read_main(path, t, seen["projects"], data, usage, pats, now, settle_s)
        _read_subagents(path, t, seen["projects"], data, usage)
    usage["read_at"] = now
