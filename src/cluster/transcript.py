# cluster hook protocol 1
"""Usage read from a session transcript, incrementally (design 3.4 "Usage", 3.5)

Definitions (3.4): an API call is a distinct assistant `message.id`; a call's reads are
`input + cache_read + cache_write`; `start_context` is the first call's reads in the session's
first turn. Facts (step 6, CLI 2.1.337): the transcript writes one line per content block, each
repeating the message id and the same `usage`, so usage is summed once per id; an assistant entry
whose model is `<synthetic>` (an interrupted call, or an API error) is not an API call.

A turn starts at a user entry that carries a prompt: the first prompt, a resume's message, a
task notification (a wake) or the CLI's own restart message. Tool results and Stop-hook feedback
continue the current turn. Reading from a stored offset, lines before the first prompt continue
a turn that started earlier (`Turn.continued`).

Reading is bounded (`MAX_BYTES` per call) and stops after the last complete line, so the
returned `offset` is always a line boundary to store and resume from. Exact resumption: one
message's lines can fall on both sides of a stored offset, so the caller also stores
`last_message_id` (the last call counted; `sessions.record_usage` keeps it in the `usage` JSON)
and passes it back; lines of that id are not counted again (every line of a call repeats the
same usage, step 6). A file now shorter than the stored offset is not re-read from 0 (that
would add everything again): the read counts nothing, returns the file's size as the new offset
and sets `reset`. A compaction summary entry (`isCompactSummary`) continues the current turn;
the probes did not measure a compaction's effect on the file (compaction is expected to append
to it), so a shrink is handled as above whatever its cause.
"""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

MAX_BYTES = 64 * 1024 * 1024
SYNTHETIC = "<synthetic>"
STOP_FEEDBACK = "Stop hook feedback:"


@dataclass(frozen=True)
class Call:
    message_id: str
    model: str
    input: int
    output: int
    cache_read: int
    cache_write: int
    #: The cache write split by lifetime (`usage.cache_creation`); None when the entry has none
    cache_write_5m: int | None = None
    cache_write_1h: int | None = None
    #: The entry's `timestamp` (Unix seconds), None when it has none or it does not parse
    ts: float | None = None

    @property
    def reads(self) -> int:
        return self.input + self.cache_read + self.cache_write


@dataclass
class Turn:
    #: `prompt` (the first or a resume's), `notification` (a background command's wake),
    #: `restart` (the CLI's own crash restart), `continued` (began before the offset)
    started_by: str
    calls: list[Call] = field(default_factory=list)

    @property
    def api_calls(self) -> int:
        return len(self.calls)

    @property
    def first_call_reads(self) -> int:
        return self.calls[0].reads if self.calls else 0

    @property
    def last_call_reads(self) -> int:
        return self.calls[-1].reads if self.calls else 0

    def totals(self) -> dict[str, int]:
        return _totals(self.calls)


@dataclass
class Usage:
    #: Where this read began and where the next one should
    from_offset: int
    offset: int
    turns: list[Turn]
    #: The last call counted (this read's, else the one passed in): store it with `offset`
    last_message_id: str | None = None
    #: The file was shorter than `from_offset`: nothing was counted
    reset: bool = False

    @property
    def calls(self) -> list[Call]:
        return [c for t in self.turns for c in t.calls]

    @property
    def api_calls(self) -> int:
        return len(self.calls)

    def totals(self) -> dict[str, int]:
        return {**_totals(self.calls), "api_calls": self.api_calls}

    def cache_split(self) -> dict[str, int | None]:
        """The cache writes by lifetime, `cache_write_5m` and `cache_write_1h`; both None when a
        call's entry does not split them (nothing is estimated)"""
        calls = self.calls
        if any(c.cache_write_5m is None or c.cache_write_1h is None for c in calls):
            return {"cache_write_5m": None, "cache_write_1h": None}
        return {"cache_write_5m": sum(c.cache_write_5m or 0 for c in calls),
                "cache_write_1h": sum(c.cache_write_1h or 0 for c in calls)}

    def by_model(self) -> dict[str, dict[str, int]]:
        """The counts per model (`Call.model`), for a price estimate: `input, output,
        cache_read, cache_write, cache_write_5m, cache_write_1h, api_calls` and
        `cache_write_unsplit` (cache writes whose entry did not split them by lifetime)"""
        return by_model(self.calls)

    def resume_cache_writes(self, *, session_start: bool) -> list[int]:
        """The cache-write tokens of the first call of each turn a new prompt started, but the
        session's first turn (`session_start`: this read began at the transcript's start): a
        cluster session gets a new prompt only by a resume, so this is what each cold resume
        cost. Task notifications, the CLI's restarts and continued turns are not counted."""
        return [t.calls[0].cache_write for i, t in enumerate(self.turns)
                if t.started_by == "prompt" and t.calls and not (session_start and i == 0)]

    @property
    def start_context(self) -> int | None:
        """The first call's reads in this read (the session's start context when nothing was
        counted before: the caller keeps the first value it gets)"""
        first = next((t for t in self.turns if t.calls), None)
        return first.first_call_reads if first else None

    @property
    def last_wake(self) -> Turn | None:
        """The last turn with calls (the latest wake, or the first turn if it is the only)"""
        return next((t for t in reversed(self.turns) if t.calls), None)

    def call_span(self) -> tuple[float | None, float | None]:
        """The first and last timestamp of this read's calls (None when none had one)"""
        times = [c.ts for c in self.calls if c.ts is not None]
        return (min(times), max(times)) if times else (None, None)

    @property
    def context_now(self) -> int | None:
        """The context the next call starts from: the last call's reads plus its output"""
        calls = self.calls
        return calls[-1].reads + calls[-1].output if calls else None


def _totals(calls: list[Call]) -> dict[str, int]:
    return {"input": sum(c.input for c in calls), "output": sum(c.output for c in calls),
            "cache_read": sum(c.cache_read for c in calls),
            "cache_write": sum(c.cache_write for c in calls)}


#: The counts `by_model` keeps per model
MODEL_KEYS = ("input", "output", "cache_read", "cache_write", "cache_write_5m",
              "cache_write_1h", "cache_write_unsplit", "api_calls")


def by_model(calls: list[Call]) -> dict[str, dict[str, int]]:
    """`Usage.by_model` of any calls"""
    out: dict[str, dict[str, int]] = {}
    for c in calls:
        m = out.setdefault(c.model or "unknown", dict.fromkeys(MODEL_KEYS, 0))
        m["input"] += c.input
        m["output"] += c.output
        m["cache_read"] += c.cache_read
        m["cache_write"] += c.cache_write
        if c.cache_write_5m is None or c.cache_write_1h is None:
            m["cache_write_unsplit"] += c.cache_write
        else:
            m["cache_write_5m"] += c.cache_write_5m
            m["cache_write_1h"] += c.cache_write_1h
        m["api_calls"] += 1
    return out


def add_by_model(into: dict[str, dict[str, Any]], more: dict[str, dict[str, Any]]) -> None:
    """Add one `by_model` into another, in place"""
    for model, counts in more.items():
        acc = into.setdefault(model, dict.fromkeys(MODEL_KEYS, 0))
        for k in MODEL_KEYS:
            acc[k] = acc.get(k, 0) + counts.get(k, 0)


def _int(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def _timestamp(obj: dict[str, Any]) -> float | None:
    raw = obj.get("timestamp")
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _prompt_kind(obj: dict[str, Any]) -> str | None:
    """The kind of turn a user entry starts, or None if it continues the current one"""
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
    if "<task-notification>" in text:
        return "notification"
    if "automatically restarted after its process exited unexpectedly" in text:
        return "restart"
    return "prompt"


def usage(path: Path | str, from_offset: int = 0, *, last_message_id: str | None = None,
          max_bytes: int = MAX_BYTES) -> Usage:
    """Usage in the transcript at `path` past `from_offset` (a line boundary a previous call
    returned), not counting `last_message_id` again. A missing file reads as nothing."""
    offset = max(0, int(from_offset))
    try:
        with open(path, "rb") as f:
            size = f.seek(0, 2)
            if size < offset:
                return Usage(offset, size, [], last_message_id, reset=True)
            f.seek(offset)
            data = f.read(max_bytes)
    except OSError:
        return Usage(offset, offset, [], last_message_id)
    end = data.rfind(b"\n")
    if end < 0:
        return Usage(offset, offset, [], last_message_id)
    turns: list[Turn] = []
    seen: set[str] = {last_message_id} if last_message_id else set()
    last = last_message_id
    for line in data[:end + 1].splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        kind = obj.get("type")
        if kind == "user":
            started = _prompt_kind(obj)
            if started is not None:
                turns.append(Turn(started))
            continue
        if kind != "assistant" or obj.get("isApiErrorMessage"):
            continue
        msg = obj.get("message")
        if not isinstance(msg, dict):
            continue
        mid, model, u = msg.get("id"), msg.get("model"), msg.get("usage")
        if model == SYNTHETIC or not isinstance(mid, str) or not mid or mid in seen:
            continue
        if not isinstance(u, dict):
            continue
        seen.add(mid)
        last = mid
        if not turns:
            turns.append(Turn("continued" if offset else "prompt"))
        split = u.get("cache_creation")
        turns[-1].calls.append(Call(
            mid, str(model or ""), _int(u.get("input_tokens")), _int(u.get("output_tokens")),
            _int(u.get("cache_read_input_tokens")), _int(u.get("cache_creation_input_tokens")),
            _int(split.get("ephemeral_5m_input_tokens")) if isinstance(split, dict) else None,
            _int(split.get("ephemeral_1h_input_tokens")) if isinstance(split, dict) else None,
            _timestamp(obj)))
    return Usage(offset, offset + end + 1, turns, last)


#: How much of a transcript's end `background_pending` reads
BACKGROUND_TAIL_BYTES = 1024 * 1024


def background_pending(path: Path | str | None, *,
                       tail_bytes: int = BACKGROUND_TAIL_BYTES) -> int:
    """Background tool calls (`run_in_background: true`) in the last `tail_bytes` of the
    transcript at `path` that no task notification has answered yet. Each launch whose tool
    result is not an error counts one; each task-notification turn after it answers the oldest
    (the notification carries the CLI's task id, not the tool-use id, so they are matched by
    count). A notification with no launch before it in the window is ignored. 0 when the file
    is missing or unreadable"""
    if not path:
        return 0
    try:
        with open(path, "rb") as f:
            size = f.seek(0, 2)
            f.seek(max(0, size - tail_bytes))
            data = f.read()
    except OSError:
        return 0
    launched: list[str] = []
    for line in data.splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        msg = obj.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if obj.get("type") == "assistant" and isinstance(content, list):
            for b in content:
                if (isinstance(b, dict) and b.get("type") == "tool_use"
                        and isinstance(b.get("input"), dict)
                        and b["input"].get("run_in_background") is True):
                    launched.append(str(b.get("id") or ""))
        elif obj.get("type") == "user":
            if isinstance(content, list):
                for b in content:
                    if (isinstance(b, dict) and b.get("type") == "tool_result"
                            and b.get("is_error") and b.get("tool_use_id") in launched):
                        launched.remove(b["tool_use_id"])  # refused: it never started
            if _prompt_kind(obj) == "notification" and launched:
                launched.pop(0)
    return len(launched)


#: Claude Code's result for a call its permission check refused. The auto mode classifier, a
#: hook, a user's refusal and an interrupt each word theirs otherwise
_DENIED = re.compile(r"Permission to use \S+ (?:with command\b.*?)?has been denied", re.DOTALL)


def _result_text(content: Any) -> str:
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
    return content if isinstance(content, str) else ""


def denied_calls(path: Path | str, calls: Mapping[str, str], *, tail_bytes: int) -> set[str]:
    """Which of `calls` (tool_use_id -> its command) the last `tail_bytes` of the transcript at
    `path` show refused by the permission check: a tool result of that id, an error, whose text
    is the refusal. The command is taken out of the text first, so its own words never count.
    A missing or unreadable file, a line cut short, or any other result: not refused"""
    try:
        with open(path, "rb") as f:
            size = f.seek(0, 2)
            f.seek(max(0, size - tail_bytes))
            data = f.read(tail_bytes)
    except OSError:
        return set()
    ids = [use_id.encode() for use_id in calls]
    found: set[str] = set()
    for line in data.splitlines():
        if not any(raw in line for raw in ids):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        msg = obj.get("message") if isinstance(obj, dict) else None
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list) or obj.get("type") != "user":
            continue
        for b in content:
            if not isinstance(b, dict) or b.get("type") != "tool_result":
                continue
            use_id = b.get("tool_use_id")
            if isinstance(use_id, str) and use_id in calls and b.get("is_error") is True and (
                    _DENIED.match(_result_text(b.get("content")).replace(calls[use_id], ""))):
                found.add(use_id)
    return found

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
