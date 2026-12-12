"""Unit and subprocess tests for the Codex JSON-RPC stdio transport (`Rpc`), bounded line
reader (`read_line`, `_too_deep`), shape validation (`malformed`, `uncaught`), `process_table`,
and standalone `Rpc` <-> `FakeCodex` round-trips"""

import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fakes.fake_codex import STATE_ENV, FakeCodex

from cluster.vendors import codex_holder

FAKE_CODEX_BIN = str(Path(__file__).resolve().parent / "fakes" / "codex")


def _wait_until(pred: Callable[[], Any], timeout: float = 30.0, desc: str = "condition") -> Any:
    deadline = time.monotonic() + timeout
    while True:
        val = pred()
        if val:
            return val
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {desc}")
        time.sleep(0.02)


def _rpc_python(tmp_path: Path, code: str, name: str = "child.py") -> tuple[codex_holder.Rpc, Any]:
    script = tmp_path / name
    script.write_text(code)
    err = open(tmp_path / f"{name}.err", "ab")
    rpc = codex_holder.Rpc([sys.executable, "-u", str(script)], str(tmp_path),
                           dict(os.environ), err)
    return rpc, err


# -- 1. malformed: closed-form message shape validation


@pytest.mark.parametrize("msg", [
    # non-string method
    {"method": 123, "params": {}},
    {"method": ["item/completed"], "params": {}},
    {"method": None, "params": {}},
    {"method": {"name": "x"}, "params": {}},
    {"method": True, "params": {}},
    # invalid id when present on a request
    {"id": True, "method": "item/commandExecution/requestApproval", "params": {}},
    {"id": False, "method": "item/commandExecution/requestApproval", "params": {}},
    {"id": 1.5, "method": "item/commandExecution/requestApproval", "params": {}},
    {"id": None, "method": "item/commandExecution/requestApproval", "params": {}},
    {"id": [7], "method": "item/commandExecution/requestApproval", "params": {}},
    {"id": {"n": 7}, "method": "item/commandExecution/requestApproval", "params": {}},
    # non-dict params
    {"method": "item/completed", "params": ["x"]},
    {"method": "item/completed", "params": "x"},
    {"method": "item/completed", "params": 42},
    {"method": "item/completed", "params": True},
    {"id": 7, "method": "item/commandExecution/requestApproval", "params": ["x"]},
    # non-dict OBJECT_PARAMS members (item, turn, tokenUsage)
    {"method": "item/completed", "params": {"item": ["commandExecution"]}},
    {"method": "item/started", "params": {"item": "x"}},
    {"method": "item/started", "params": {"item": 1}},
    {"method": "turn/completed", "params": {"turn": "done"}},
    {"method": "turn/completed", "params": {"turn": ["done"]}},
    {"method": "thread/tokenUsage/updated", "params": {"tokenUsage": [1]}},
    {"method": "thread/tokenUsage/updated", "params": {"tokenUsage": "high"}},
])
def test_malformed_rejects_wrong_shapes(msg: dict[str, Any]) -> None:
    why = codex_holder.malformed(msg)
    assert isinstance(why, str) and why != ""
    assert "codex_malformed_request" in codex_holder.PAUSING


@pytest.mark.parametrize("msg", [
    # valid requests (int and str id)
    {"id": 1, "method": "item/commandExecution/requestApproval", "params": {"itemId": "c1"}},
    {"id": "req_1", "method": "item/fileChange/requestApproval", "params": {}},
    {"id": 0, "method": "ping"},
    # valid notifications (absent params, None params, valid OBJECT_PARAMS dicts)
    {"method": "initialized"},
    {"method": "initialized", "params": None},
    {"method": "item/started", "params": {"item": {"id": "c1", "type": "commandExecution"}}},
    {"method": "turn/completed", "params": {"turn": {"id": "t1", "status": "completed"}}},
    {"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"last": {}}}},
    {"method": "item/completed", "params": {"item": None, "turn": None, "tokenUsage": None}},
    # valid responses (no method)
    {"id": 1, "result": {"ok": True}},
    {"id": "req_1", "error": {"code": -32600, "message": "bad"}},
])
def test_malformed_accepts_valid_messages(msg: dict[str, Any]) -> None:
    assert codex_holder.malformed(msg) is None


# -- 2. uncaught classification


def test_uncaught_classifies_before_and_after_start() -> None:
    code_before, detail_before = codex_holder.uncaught(RuntimeError("boom"), started=False)
    assert code_before == "start_failed"
    assert "RuntimeError: boom" in detail_before
    assert code_before not in codex_holder.PAUSING

    code_after, detail_after = codex_holder.uncaught(RuntimeError("boom"), started=True)
    assert code_after == "codex_holder_error"
    assert "RuntimeError: boom" in detail_after
    assert code_after in codex_holder.PAUSING


# -- 3. read_line and _too_deep


@pytest.mark.parametrize("raw", [
    b'{"method":"item/started","params":{"item":{"id":"\xff\xfe"}}}',
    b'{"method":"item/started","params":{"item":{"id":"\xc0\xaf"}}}',  # overlong UTF-8
    b'{"method":"\xc0\xaf"}',
    b"{not json",
    b'{"method":"item/started"\x00,"params":{}}',  # NUL inside JSON
    b"\x00",
    b"[]",
    b"[1,2,3]",
    b"1",
    b'"x"',
    b"true",
    b"null",
    b'{"method":"x","params":{"n":NaN}}',
    b'{"method":"x","params":{"n":Infinity}}',
    b'{"method":"x","params":{"n":-Infinity}}',
    b'{"id":' + b"9" * 5000 + b',"method":"x","params":{}}',
    b'{"method":"item/started","params":{"item":{"x":' + b"[" * 200000 + b"]" * 200000 + b"}}}",
    b'{"s":"' + b"A" * (codex_holder.MAX_LINE + 1) + b'"}',
])
def test_read_line_rejects_bad_bytes_and_shapes(raw: bytes) -> None:
    with pytest.raises(ValueError):
        codex_holder.read_line(raw)


def test_too_deep_counts_outside_strings_and_handles_escapes() -> None:
    limit = codex_holder.MAX_DEPTH
    # exactly at limit: accepted (outer object = 1, plus limit - 1 nested arrays)
    at_limit = '{"x":' + "[" * (limit - 1) + "]" * (limit - 1) + "}"
    assert not codex_holder._too_deep(at_limit, limit)
    assert isinstance(codex_holder.read_line(at_limit.encode()), dict)

    # one past limit: rejected
    over_limit = '{"x":' + "[" * limit + "]" * limit + "}"
    assert codex_holder._too_deep(over_limit, limit)
    with pytest.raises(ValueError, match="nested over"):
        codex_holder.read_line(over_limit.encode())

    # braces and brackets inside a string do not count toward depth
    in_string = json.dumps({"s": "{" * (limit + 20) + "[" * (limit + 20) + "}" * (limit + 20)})
    assert not codex_holder._too_deep(in_string, limit)
    assert codex_holder.read_line(in_string.encode())["s"].startswith("{")

    # escaped quote inside string stays inside string
    escaped_quote = r'{"s":"hello\"' + "[" * (limit + 10) + "]" * (limit + 10) + r'"}'
    assert not codex_holder._too_deep(escaped_quote, limit)
    assert isinstance(codex_holder.read_line(escaped_quote.encode()), dict)

    # escaped backslash before quote DOES end the string, so following nesting counts
    escaped_slash_then_deep = r'{"s":"end\\","x":' + "[" * limit + "]" * limit + "}"
    assert codex_holder._too_deep(escaped_slash_then_deep, limit)
    with pytest.raises(ValueError, match="nested over"):
        codex_holder.read_line(escaped_slash_then_deep.encode())


# -- 4. Rpc reader limits and lifecycle


def test_rpc_reads_long_line_in_chunks_larger_than_read_chunk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 12 MiB line (> READ_CHUNK) followed by a short line is read in READ_CHUNK chunks
    (not byte-by-byte) and arrives whole"""
    payload_len = 12 << 20
    assert payload_len > codex_holder.READ_CHUNK
    big = '{"method":"x","params":{"s":"' + "A" * payload_len + '"}}'
    (tmp_path / "big").write_text(big)
    code = (
        "import sys\n"
        f"sys.stdout.write(open({str(tmp_path / 'big')!r}).read() + '\\n' "
        "+ '{\"method\":\"y\"}\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.read()\n"
    )
    read_sizes: list[int] = []
    real_read = os.read

    def _counting_read(fd: int, n: int) -> bytes:
        chunk = real_read(fd, n)
        if n == codex_holder.READ_CHUNK:
            read_sizes.append(len(chunk))
        return chunk

    monkeypatch.setattr(codex_holder.os, "read", _counting_read)
    rpc, err = _rpc_python(tmp_path, code, "big.py")
    try:
        first = rpc.inbox.get(timeout=60)
        second = rpc.inbox.get(timeout=60)
        assert isinstance(first, dict) and len(first["params"]["s"]) == payload_len
        assert second == {"method": "y"}
        # Proves chunked reading (a 1-byte reader would take >12M reads)
        assert read_sizes and max(read_sizes) > 1
        assert len(read_sizes) < payload_len // 1024, len(read_sizes)
    finally:
        rpc.close()
        err.close()


@pytest.mark.parametrize("exact_with_newline", [False, True])
def test_rpc_refuses_line_over_max_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exact_with_newline: bool
) -> None:
    """Lines exceeding MAX_LINE fail closed with codex_malformed_request, whether the buffer
    crosses MAX_LINE before any newline or a final chunk containing the newline crosses it"""
    monkeypatch.setattr(codex_holder, "EXIT_WAIT_S", 0.2)
    monkeypatch.setattr(codex_holder, "TERM_WAIT_S", 1.0)
    if exact_with_newline:
        # Just over MAX_LINE with newline at the end: the chunk that crosses MAX_LINE holds '\n'
        code = (
            "import sys\n"
            f"n = {codex_holder.MAX_LINE}\n"
            "data = b'{\"s\":\"' + b'A' * n + b'\"}\\n'\n"
            "try:\n"
            "    sys.stdout.buffer.write(data)\n"
            "    sys.stdout.buffer.flush()\n"
            "except BrokenPipeError:\n"
            "    pass\n"
            "sys.stdin.read()\n"
        )
    else:
        code = (
            "import sys\n"
            "chunk = b'A' * (1 << 20)\n"
            "sys.stdout.buffer.write(b'{\"s\":\"')\n"
            "for _ in range(17):\n"
            "    try:\n"
            "        sys.stdout.buffer.write(chunk)\n"
            "        sys.stdout.buffer.flush()\n"
            "    except BrokenPipeError:\n"
            "        break\n"
            "sys.stdin.read()\n"
        )
    rpc, err = _rpc_python(tmp_path, code, f"over_{int(exact_with_newline)}.py")
    try:
        item = rpc.inbox.get(timeout=30)
        assert isinstance(item, codex_holder.ReaderFailure)
        assert item.code == "codex_malformed_request"
        assert str(codex_holder.MAX_LINE) in item.detail
    finally:
        rpc.close()
        err.close()


@pytest.mark.parametrize("raw", [
    b'{"method":"item/started","params":{"item":{"id":"\xff\xfe"}}}',
    b"{not json",
    b"[1,2,3]",
    b'{"method":"x","params":{"n":NaN}}',
])
def test_rpc_rejects_malformed_line_as_reader_failure(tmp_path: Path, raw: bytes) -> None:
    code = (
        "import sys\n"
        f"sys.stdout.buffer.write({raw!r} + b'\\n')\n"
        "sys.stdout.buffer.flush()\n"
        "sys.stdin.read()\n"
    )
    rpc, err = _rpc_python(tmp_path, code, "bad.py")
    try:
        item = rpc.inbox.get(timeout=15)
        assert isinstance(item, codex_holder.ReaderFailure)
        assert item.code == "codex_malformed_request"
    finally:
        rpc.close()
        err.close()


def test_rpc_eof_mid_line_fails_and_clean_eof_posts_none(tmp_path: Path) -> None:
    # EOF mid-line
    rpc, err = _rpc_python(
        tmp_path,
        "import sys\nsys.stdout.write('{\"method\":\"partial\"')\nsys.stdout.flush()\n",
        "mid.py",
    )
    try:
        item = rpc.inbox.get(timeout=15)
        assert isinstance(item, codex_holder.ReaderFailure)
        assert item.code == "codex_malformed_request"
        assert "ended inside a line" in item.detail
    finally:
        rpc.close()
        err.close()

    # Clean EOF after one valid line
    rpc2, err2 = _rpc_python(
        tmp_path,
        "import sys\nsys.stdout.write('{\"method\":\"ok\"}\\n')\nsys.stdout.flush()\n",
        "clean.py",
    )
    try:
        assert rpc2.inbox.get(timeout=15) == {"method": "ok"}
        assert rpc2.inbox.get(timeout=15) is None
    finally:
        rpc2.close()
        err2.close()


def test_rpc_tracks_partial_since_while_unended_line_is_buffered(tmp_path: Path) -> None:
    """`partial_since` is set while an unended line is buffered, cleared when completed, and
    kept set if a trailing partial line remains in the buffer"""
    code = (
        "import sys\n"
        "sys.stdout.write('{\"method\":\"first\"')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.readline()\n"
        "sys.stdout.write('}\\n{\"method\":\"second\"')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.readline()\n"
        "sys.stdout.write('}\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.read()\n"
    )
    rpc, err = _rpc_python(tmp_path, code, "partial.py")
    try:
        started_partial = _wait_until(lambda: rpc.partial_since, desc="partial_since set")
        assert isinstance(started_partial, float)

        # Complete first line AND immediately buffer start of second line
        rpc.send({"method": "step1"})
        assert rpc.inbox.get(timeout=15) == {"method": "first"}
        assert _wait_until(lambda: rpc.partial_since is not None, desc="partial_since stays set")

        # Complete second line with nothing trailing
        rpc.send({"method": "step2"})
        assert rpc.inbox.get(timeout=15) == {"method": "second"}
        _wait_until(lambda: rpc.partial_since is None, desc="partial_since cleared")
    finally:
        rpc.close()
        err.close()


def test_reader_posts_its_end_whatever_ends_it() -> None:
    """An unexpected error inside the reader still posts ReaderFailure(`codex_holder_error`)
    on `inbox`, never leaving a consumer hanging"""
    class Boom:
        def fileno(self) -> int:
            raise RuntimeError("boom")

    rpc = codex_holder.Rpc.__new__(codex_holder.Rpc)
    rpc.inbox = queue.Queue()
    setattr(rpc, "p", type("P", (), {"stdout": Boom()})())  # noqa: B010 - stand-in process
    rpc._read()
    end = rpc.inbox.get_nowait()
    assert isinstance(end, codex_holder.ReaderFailure)
    assert end.code == "codex_holder_error"
    assert "boom" in end.detail


def test_rpc_close_graceful_stdin_eof(tmp_path: Path) -> None:
    code = (
        "import sys\n"
        "sys.stdout.write('{\"method\":\"ready\"}\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.read()\n"
        "sys.exit(0)\n"
    )
    rpc, err = _rpc_python(tmp_path, code, "eof.py")
    try:
        assert rpc.inbox.get(timeout=15) == {"method": "ready"}
        rpc.close()
        assert not rpc.running()
        assert rpc.p.returncode == 0
    finally:
        rpc.close()
        err.close()


def test_rpc_close_escalates_to_sigterm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = tmp_path / "got_sigterm"
    code = (
        "import signal, sys, time\n"
        f"def on_term(*_):\n    open({str(marker)!r}, 'w').write('ok')\n    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, on_term)\n"
        "sys.stdout.write('{\"method\":\"ready\"}\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.read()\n"
        "while True:\n    time.sleep(0.1)\n"
    )
    monkeypatch.setattr(codex_holder, "EXIT_WAIT_S", 0.2)
    monkeypatch.setattr(codex_holder, "TERM_WAIT_S", 15.0)
    rpc, err = _rpc_python(tmp_path, code, "term.py")
    try:
        assert rpc.inbox.get(timeout=15) == {"method": "ready"}
        rpc.close()
        assert not rpc.running()
        assert marker.exists()
    finally:
        rpc.close()
        err.close()


def test_rpc_close_escalates_to_sigkill_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the child ignores stdin EOF and SIGTERM, close() SIGKILLs its whole process group"""
    child_pid_file = tmp_path / "grandchild.pid"
    code = (
        "import signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(child_pid_file)!r}, 'w').write(str(gc.pid))\n"
        "sys.stdout.write('{\"method\":\"ready\"}\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.read()\n"
        "while True:\n    time.sleep(0.1)\n"
    )
    monkeypatch.setattr(codex_holder, "EXIT_WAIT_S", 0.2)
    monkeypatch.setattr(codex_holder, "TERM_WAIT_S", 0.2)
    rpc, err = _rpc_python(tmp_path, code, "kill.py")
    try:
        assert rpc.inbox.get(timeout=15) == {"method": "ready"}
        gc_pid = int(_wait_until(
            lambda: child_pid_file.read_text().strip() if child_pid_file.exists() else "",
            desc="grandchild pid",
        ))
        rpc.close()
        assert not rpc.running()
        assert rpc.p.returncode == -signal.SIGKILL
        assert rpc.p.pid not in codex_holder.process_table()

        def _gc_dead() -> bool:
            try:
                os.kill(gc_pid, 0)
                return False
            except ProcessLookupError:
                return True

        _wait_until(_gc_dead, desc="grandchild killed by process-group SIGKILL")
    finally:
        rpc.close()
        err.close()


def test_rpc_send_raises_codex_exited_on_dead_child_or_closed_stdin(tmp_path: Path) -> None:
    """Writing to a dead child's broken pipe or a closed stdin raises Failure('codex_exited'),
    never a raw OSError/ValueError that uncaught(..., started=True) would treat as pausing"""
    rpc, err = _rpc_python(tmp_path, "import sys\nsys.exit(0)\n", "exited.py")
    try:
        assert rpc.inbox.get(timeout=15) is None
        rpc.p.wait(timeout=10)
        with pytest.raises(codex_holder.Failure) as exc_pipe:
            # write enough to trigger BrokenPipeError even if OS buffers a tiny write
            rpc.send({"method": "ping", "params": {"pad": "x" * 131072}})
        assert exc_pipe.value.code == "codex_exited"
        assert exc_pipe.value.code not in codex_holder.PAUSING

        assert rpc.p.stdin is not None
        rpc.p.stdin.close()
        with pytest.raises(codex_holder.Failure) as exc_closed:
            rpc.request("ping", {})
        assert exc_closed.value.code == "codex_exited"
    finally:
        rpc.close()
        err.close()


def test_rpc_send_handles_short_writes_and_zero_write() -> None:
    """Raw FileIO stdin can return partial counts on interrupted writes; Rpc.send loops over a
    memoryview until the full line is written, and treats 0/None as codex_exited"""
    class ShortWriter:
        def __init__(self, chunk: int) -> None:
            self.chunk = chunk
            self.buf = bytearray()
            self.flushed = False

        def write(self, data: memoryview) -> int:
            part = bytes(data[:self.chunk])
            self.buf.extend(part)
            return len(part)

        def flush(self) -> None:
            self.flushed = True

    rpc = codex_holder.Rpc.__new__(codex_holder.Rpc)
    rpc.lock = threading.Lock()
    writer = ShortWriter(chunk=17)
    setattr(rpc, "p", type("P", (), {"stdin": writer})())  # noqa: B010 - stand-in process
    payload = {"id": 1, "method": "turn/start", "params": {"text": "A" * 500}}
    rpc.send(payload)
    assert writer.flushed
    assert json.loads(writer.buf.decode()) == {"jsonrpc": "2.0", **payload}
    assert writer.buf.endswith(b"\n")

    for zero_ret in (0, None):
        class ZeroWriter:
            def write(self, _data: memoryview, _r: Any = zero_ret) -> Any:
                return _r

            def flush(self) -> None:
                pass

        setattr(rpc, "p", type("P", (), {"stdin": ZeroWriter()})())  # noqa: B010
        with pytest.raises(codex_holder.Failure) as exc:
            rpc.send({"method": "ping"})
        assert exc.value.code == "codex_exited"


def test_rpc_send_large_message_survives_sigalrm_short_write(tmp_path: Path) -> None:
    """A >64 KiB outbound line sent over unbuffered stdin while SIGALRM fires arrives intact,
    without corrupting the next message"""
    code = (
        "import json, sys, time\n"
        "time.sleep(0.05)\n"  # let parent fill the pipe buffer and hit a signal mid-write
        "for _ in range(2):\n"
        "    line = sys.stdin.readline()\n"
        "    msg = json.loads(line)\n"
        "    p = msg.get('params') or {}\n"
        "    sys.stdout.write(json.dumps({'method': msg['method'], 'n': len(p.get('s', ''))}) "
        "+ '\\n')\n"
        "    sys.stdout.flush()\n"
        "sys.stdin.read()\n"
    )
    rpc, err = _rpc_python(tmp_path, code, "large_in.py")
    old_handler = signal.signal(signal.SIGALRM, lambda *_: None)
    try:
        signal.setitimer(signal.ITIMER_REAL, 0.005, 0.005)
        big_len = 500_000
        rpc.send({"method": "big", "params": {"s": "B" * big_len}})
        rpc.send({"method": "after", "params": {"s": "ok"}})
        signal.setitimer(signal.ITIMER_REAL, 0)
        assert rpc.inbox.get(timeout=15) == {"method": "big", "n": big_len}
        assert rpc.inbox.get(timeout=15) == {"method": "after", "n": 2}
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)
        rpc.close()
        err.close()


def test_process_table_includes_current_process() -> None:
    table = codex_holder.process_table()
    me = os.getpid()
    assert me in table
    ppid, pgid, lstart = table[me]
    assert ppid == os.getppid()
    assert pgid == os.getpgrp()
    assert lstart != ""


# -- 5. Standalone Rpc <-> tests/fakes/codex (FakeCodex) round-trip


class _Inbox:
    """Buffered reader over `Rpc.inbox`: preserves notifications and other messages received
    while waiting for a specific JSON-RPC response id or predicate"""

    def __init__(self, rpc: codex_holder.Rpc) -> None:
        self.rpc = rpc
        self.buffered: list[dict[str, Any]] = []

    def _get(self, deadline: float, desc: str) -> dict[str, Any]:
        left = deadline - time.monotonic()
        if left <= 0:
            raise AssertionError(f"timed out waiting for {desc}; buffered={self.buffered!r}")
        try:
            msg = self.rpc.inbox.get(timeout=left)
        except queue.Empty:
            raise AssertionError(
                f"timed out waiting for {desc}; buffered={self.buffered!r}"
            ) from None
        assert isinstance(msg, dict), f"unexpected end before {desc}: {msg!r}"
        assert codex_holder.malformed(msg) is None
        return msg

    def wait_reply(self, req_id: int, timeout: float = 30.0) -> dict[str, Any]:
        for idx, msg in enumerate(self.buffered):
            if msg.get("id") == req_id and "method" not in msg:
                return self.buffered.pop(idx)
        deadline = time.monotonic() + timeout
        while True:
            msg = self._get(deadline, f"reply id={req_id}")
            if msg.get("id") == req_id and "method" not in msg:
                return msg
            self.buffered.append(msg)

    def next_msg(self, timeout: float = 30.0) -> dict[str, Any]:
        if self.buffered:
            return self.buffered.pop(0)
        return self._get(time.monotonic() + timeout, "next message")

    def wait_for(
        self,
        pred: Callable[[dict[str, Any]], bool],
        timeout: float = 30.0,
        desc: str = "message",
    ) -> dict[str, Any]:
        for idx, msg in enumerate(self.buffered):
            if pred(msg):
                return self.buffered.pop(idx)
        deadline = time.monotonic() + timeout
        while True:
            msg = self._get(deadline, desc)
            if pred(msg):
                return msg
            self.buffered.append(msg)


def test_inbox_wait_reply_preserves_interleaved_notifications() -> None:
    """Interleaved notifications arriving ahead of a reply id are buffered, never dropped"""
    rpc = codex_holder.Rpc.__new__(codex_holder.Rpc)
    rpc.inbox = queue.Queue()
    inbox = _Inbox(rpc)

    note1 = {"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"last": {}}}}
    note2 = {"method": "turn/completed", "params": {"turn": {"id": "t1", "status": "interrupted"}}}
    reply = {"id": 42, "result": {}}
    rpc.inbox.put(note1)
    rpc.inbox.put(note2)
    rpc.inbox.put(reply)

    assert inbox.wait_reply(42) == reply
    assert inbox.buffered == [note1, note2]
    assert inbox.wait_for(lambda m: m.get("method") == "turn/completed") == note2
    assert inbox.next_msg() == note1


def test_fake_codex_version_and_rpc_round_trip(tmp_path: Path) -> None:
    state = tmp_path / "state"
    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    fake = FakeCodex(state)
    env = {**os.environ, STATE_ENV: str(state), "CODEX_HOME": str(home)}

    # --version
    ver = subprocess.run([FAKE_CODEX_BIN, "--version"], capture_output=True, text=True,
                         env=env, timeout=15, check=True)
    assert ver.stdout.strip() == "codex-cli 0.174.0"

    # Script one turn before starting the app-server
    fake.script([{"text": "hello from fake codex"}])

    err = open(tmp_path / "fake.err", "ab")
    rpc = codex_holder.Rpc([FAKE_CODEX_BIN, "app-server"], str(work), env, err)
    inbox = _Inbox(rpc)
    try:
        # initialize + initialized
        init_id = rpc.request("initialize", {"clientInfo": {"name": "test", "version": "1"}})
        init_reply = inbox.wait_reply(init_id)
        assert "0.174.0" in init_reply["result"]["userAgent"]
        assert init_reply["result"]["codexHome"] == str(home)
        rpc.send({"method": "initialized"})

        # hooks/list before writing hooks.json -> empty
        h1_id = rpc.request("hooks/list", {})
        h1 = inbox.wait_reply(h1_id)
        assert h1["result"]["data"][0]["hooks"] == []

        # Write a PreToolUse hook -> listed as untrusted until hash is trusted in config.toml
        hook_cmd = "/bin/echo allow"
        (home / "hooks.json").write_text(json.dumps({
            "hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": hook_cmd}]}]}
        }))
        h2_id = rpc.request("hooks/list", {})
        h2 = inbox.wait_reply(h2_id)
        hook_entry = h2["result"]["data"][0]["hooks"][0]
        assert hook_entry["command"] == hook_cmd
        assert hook_entry["trustStatus"] == "untrusted"

        # Trust the hook in config.toml and verify hooks/list reports trusted
        (home / "config.toml").write_text(
            'default_permissions = "cluster"\n'
            "[hooks.state]\n"
            f"trusted_hash = {{ {json.dumps(hook_entry['key'])} = "
            f"{json.dumps(hook_entry['currentHash'])} }}\n"
        )
        h3_id = rpc.request("hooks/list", {})
        h3 = inbox.wait_reply(h3_id)
        assert h3["result"]["data"][0]["hooks"][0]["trustStatus"] == "trusted"

        # thread/start + scripted turn/start
        ts_id = rpc.request("thread/start", {"approvalPolicy": "untrusted",
                                             "developerInstructions": "test role"})
        ts = inbox.wait_reply(ts_id)
        thread_id = ts["result"]["thread"]["id"]
        assert ts["result"]["approvalPolicy"] == "untrusted"
        assert ts["result"]["activePermissionProfile"]["id"] == "cluster"

        turn_id = rpc.request("turn/start", {"threadId": thread_id,
                                             "input": [{"type": "text", "text": "go"}]})
        turn_reply = inbox.wait_reply(turn_id)
        assert turn_reply["result"]["turn"]["status"] == "inProgress"

        # Collect notifications until turn/completed
        notes: list[dict[str, Any]] = []
        deadline = time.monotonic() + 15.0
        while True:
            left = deadline - time.monotonic()
            assert left > 0, f"timed out waiting for turn/completed; got {notes}"
            msg = inbox.next_msg(timeout=left)
            notes.append(msg)
            if msg.get("method") == "turn/completed":
                break

        methods = [n.get("method") for n in notes]
        assert "item/completed" in methods
        assert "thread/tokenUsage/updated" in methods
        assert methods[-1] == "turn/completed"
        completed_items = [n["params"]["item"] for n in notes
                           if n.get("method") == "item/completed"]
        assert any(it.get("type") == "agentMessage" and it.get("text") == "hello from fake codex"
                   for it in completed_items)
        assert notes[-1]["params"]["turn"]["status"] == "completed"

        # Calls recorded by FakeCodex
        seen = [c.get("method") for c in fake.calls()]
        for expected in ("initialize", "initialized", "hooks/list", "thread/start", "turn/start"):
            assert expected in seen
    finally:
        rpc.close()
        err.close()
        fake.kill_all()

    assert fake.live() == []


def test_fake_codex_clean_during_running_exec_does_not_crash_turn_and_reaps_child(
    tmp_path: Path,
) -> None:
    """Sending turn/interrupt + thread/backgroundTerminals/clean while exec(run=True) waits on a
    running tool must neither crash run_turn nor leave FakeCodex.act hanging, self.turn stuck,
    or killed tool children unreaped as zombies"""
    state = tmp_path / "state"
    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    fake = FakeCodex(state)
    env = {**os.environ, STATE_ENV: str(state), "CODEX_HOME": str(home)}

    err = open(tmp_path / "fake_clean.err", "ab")
    rpc = codex_holder.Rpc([FAKE_CODEX_BIN, "app-server"], str(work), env, err)
    inbox = _Inbox(rpc)
    try:
        server_pid = rpc.p.pid
        inbox.wait_reply(rpc.request("initialize", {"clientInfo": {"name": "t", "version": "1"}}))
        rpc.send({"method": "initialized"})
        ts = inbox.wait_reply(rpc.request("thread/start", {"approvalPolicy": "untrusted"}))
        thread_id = ts["result"]["thread"]["id"]

        # Turn 1: foreground exec interrupted and cleaned back-to-back
        t1 = inbox.wait_reply(rpc.request("turn/start", {
            "threadId": thread_id, "input": [{"type": "text", "text": "t1"}],
        }))
        assert t1["result"]["turn"]["status"] == "inProgress"

        outcome: dict[str, Any] = {}

        def _run_exec() -> None:
            try:
                outcome["res"] = fake.exec(thread_id, "sleep 30", run=True, background=False,
                                           timeout=15.0)
            except BaseException as e:  # noqa: BLE001
                outcome["err"] = e

        worker = threading.Thread(target=_run_exec, daemon=True)
        worker.start()

        # Accept the commandExecution approval request
        req = inbox.wait_for(
            lambda m: m.get("method") == "item/commandExecution/requestApproval",
            desc="approval request",
        )
        rpc.send({"id": req["id"], "result": {"decision": "accept"}})

        # Wait until the tool child pid is live alongside the app-server
        tool_pids: list[int] = _wait_until(
            lambda: [p for p in fake.live() if p != server_pid],
            desc="running tool pid",
        )
        tool_pid = tool_pids[0]

        # Back-to-back interrupt + clean while exec() is waiting on proc
        int_id = rpc.request("turn/interrupt", {"threadId": thread_id})
        clean_id = rpc.request("thread/backgroundTerminals/clean", {"threadId": thread_id})

        inbox.wait_reply(int_id)
        inbox.wait_reply(clean_id)
        done = inbox.wait_for(
            lambda m: m.get("method") == "turn/completed",
            desc="turn 1 completion",
        )
        turn_status = done["params"]["turn"]["status"]

        worker.join(timeout=15.0)
        assert not worker.is_alive(), "FakeCodex.exec hung after interrupt+clean"
        assert "err" not in outcome, outcome.get("err")
        assert turn_status == "interrupted"
        assert tool_pid not in fake.live()
        assert tool_pid not in codex_holder.process_table()

        # Turn 2: self.turn is clear, and clean() also reaps background=True children
        t2 = inbox.wait_reply(rpc.request("turn/start", {
            "threadId": thread_id, "input": [{"type": "text", "text": "t2"}],
        }))
        assert t2["result"]["turn"]["status"] == "inProgress"

        bg_outcome: dict[str, Any] = {}

        def _run_bg() -> None:
            try:
                bg_outcome["res"] = fake.exec(thread_id, "sleep 30", run=True, background=True,
                                              timeout=15.0)
            except BaseException as e:  # noqa: BLE001
                bg_outcome["err"] = e

        bg_worker = threading.Thread(target=_run_bg, daemon=True)
        bg_worker.start()

        bg_req = inbox.wait_for(
            lambda m: m.get("method") == "item/commandExecution/requestApproval",
            desc="bg approval request",
        )
        rpc.send({"id": bg_req["id"], "result": {"decision": "accept"}})

        bg_worker.join(timeout=15.0)
        assert not bg_worker.is_alive() and "err" not in bg_outcome
        bg_pids: list[int] = _wait_until(
            lambda: [p for p in fake.live() if p != server_pid],
            desc="background tool pid",
        )
        bg_pid = bg_pids[0]

        inbox.wait_reply(rpc.request("thread/backgroundTerminals/clean", {"threadId": thread_id}))
        assert bg_pid not in fake.live()
        assert bg_pid not in codex_holder.process_table()

        fake.end_turn(thread_id)
        done2 = inbox.wait_for(
            lambda m: m.get("method") == "turn/completed",
            desc="turn 2 completion",
        )
        assert done2["params"]["turn"]["status"] == "completed"
    finally:
        rpc.close()
        err.close()
        fake.kill_all()

    assert fake.live() == []


def test_fake_codex_reports_result_before_notification_and_patch_options(tmp_path: Path) -> None:
    """FakeCodex writes .result before flushing notifications that may trigger immediate client
    teardown; patch creates nested parent dirs and sets asked=False when approval is skipped"""
    state = tmp_path / "state"
    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    fake = FakeCodex(state)
    fake.config(skip_approval=True, patch_unasked=True)
    env = {**os.environ, STATE_ENV: str(state), "CODEX_HOME": str(home)}

    err = open(tmp_path / "fake_patch.err", "ab")
    rpc = codex_holder.Rpc([FAKE_CODEX_BIN, "app-server"], str(work), env, err)
    inbox = _Inbox(rpc)
    try:
        inbox.wait_reply(rpc.request("initialize", {"clientInfo": {"name": "t", "version": "1"}}))
        rpc.send({"method": "initialized"})
        ts = inbox.wait_reply(rpc.request("thread/start", {"approvalPolicy": "untrusted"}))
        thread_id = ts["result"]["thread"]["id"]
        inbox.wait_reply(rpc.request("turn/start", {
            "threadId": thread_id, "input": [{"type": "text", "text": "go"}],
        }))

        # Patch into a brand-new nested directory with patch_unasked=True
        patch_res = fake.act(
            thread_id,
            {"patch": [{"path": "sub/dir/file.txt", "kind": "add"}],
             "run": True, "content": "hello"},
            timeout=15.0,
        )
        assert patch_res["blocked"] is False
        assert patch_res["asked"] is False
        assert (work / "sub" / "dir" / "file.txt").read_text() == "hello"

        # Action whose notification triggers immediate client stdin-EOF teardown must still
        # deliver its .result cleanly to a wait=True caller
        outcome: dict[str, Any] = {}

        def _do_exec() -> None:
            try:
                outcome["res"] = fake.exec(thread_id, "echo hi", run=False, timeout=15.0)
            except BaseException as e:  # noqa: BLE001
                outcome["err"] = e

        t = threading.Thread(target=_do_exec, daemon=True)
        t.start()

        inbox.wait_for(
            lambda m: (m.get("method") == "item/completed"
                       and m["params"]["item"].get("type") == "commandExecution"),
            desc="exec item/completed",
        )
        rpc.close()  # immediately tear down fake_codex on receipt

        t.join(timeout=15.0)
        assert not t.is_alive(), "FakeCodex.exec hung after client closed on item/completed"
        assert "err" not in outcome, outcome.get("err")
        assert outcome["res"]["blocked"] is False
        assert outcome["res"]["asked"] is False
    finally:
        rpc.close()
        err.close()
        fake.kill_all()

    assert fake.live() == []


def test_fake_codex_calls_records_after_clean_and_ignores_partial_line(tmp_path: Path) -> None:
    """calls.jsonl is written after state mutations (e.g. kill_procs on clean), and
    FakeCodex.calls() ignores a truncated trailing line from a concurrent append"""
    state = tmp_path / "state"
    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    fake = FakeCodex(state)
    fake.config(skip_approval=True)
    env = {**os.environ, STATE_ENV: str(state), "CODEX_HOME": str(home)}

    # Partial trailing line tolerance
    (state / "calls.jsonl").write_text('{"method":"initialize"}\n{"method":"trunc')
    assert fake.calls() == [{"method": "initialize"}]
    (state / "calls.jsonl").unlink()

    err = open(tmp_path / "fake_calls.err", "ab")
    rpc = codex_holder.Rpc([FAKE_CODEX_BIN, "app-server"], str(work), env, err)
    inbox = _Inbox(rpc)
    try:
        server_pid = rpc.p.pid
        inbox.wait_reply(rpc.request("initialize", {"clientInfo": {"name": "t", "version": "1"}}))
        rpc.send({"method": "initialized"})
        ts = inbox.wait_reply(rpc.request("thread/start", {"approvalPolicy": "untrusted"}))
        thread_id = ts["result"]["thread"]["id"]
        inbox.wait_reply(rpc.request("turn/start", {
            "threadId": thread_id, "input": [{"type": "text", "text": "go"}],
        }))

        fake.exec(thread_id, "sleep 30", run=True, background=True, timeout=15.0)
        bg_pids: list[int] = _wait_until(
            lambda: [p for p in fake.live() if p != server_pid],
            desc="bg tool pid",
        )
        bg_pid = bg_pids[0]

        rpc.request("thread/backgroundTerminals/clean", {"threadId": thread_id})
        _wait_until(
            lambda: fake.calls("thread/backgroundTerminals/clean"),
            desc="clean recorded in calls.jsonl",
        )
        # By the time clean appears in calls.jsonl, kill_procs() has already killed & reaped bg_pid
        assert bg_pid not in fake.live()
        assert bg_pid not in codex_holder.process_table()

        fake.end_turn(thread_id)
    finally:
        rpc.close()
        err.close()
        fake.kill_all()

    assert fake.live() == []


def test_fake_codex_interrupt_does_not_drop_queued_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Waking Server.actions() on turn/interrupt leaves any pending ctl action untouched rather
    than unlinking it and hanging FakeCodex.act, and replies before emitting turn/completed"""
    from fakes.fake_codex import Server

    state = tmp_path / "state"
    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    fake = FakeCodex(state)
    monkeypatch.setenv(STATE_ENV, str(state))

    # Deterministic check: if turn["status"] is set when actions() checks ctl/, it must not
    # unlink or yield the queued action
    srv = Server(home, str(work))
    srv.tid = "t-unit"
    srv.turn = {"id": "turn-1", "status": "interrupted"}
    ctl_dir = state / "ctl" / srv.tid
    ctl_dir.mkdir(parents=True)
    queued = ctl_dir / "00000000000000000001.json"
    queued.write_text('{"text":"pending"}')
    assert list(srv.actions()) == []
    assert queued.exists()

    env = {**os.environ, STATE_ENV: str(state), "CODEX_HOME": str(home)}
    err = open(tmp_path / "fake_int.err", "ab")
    rpc = codex_holder.Rpc([FAKE_CODEX_BIN, "app-server"], str(work), env, err)
    inbox = _Inbox(rpc)
    try:
        inbox.wait_reply(rpc.request("initialize", {"clientInfo": {"name": "t", "version": "1"}}))
        rpc.send({"method": "initialized"})
        ts = inbox.wait_reply(rpc.request("thread/start", {"approvalPolicy": "untrusted"}))
        thread_id = ts["result"]["thread"]["id"]
        inbox.wait_reply(rpc.request("turn/start", {
            "threadId": thread_id, "input": [{"type": "text", "text": "t1"}],
        }))

        inbox.wait_reply(rpc.request("turn/interrupt", {"threadId": thread_id}))
        # turn/interrupt replies before waking run_turn to emit turn/completed
        assert inbox.buffered == []
        done = inbox.wait_for(
            lambda m: m.get("method") == "turn/completed",
            desc="interrupted turn completion",
        )
        assert done["params"]["turn"]["status"] == "interrupted"

        inbox.wait_reply(rpc.request("turn/start", {
            "threadId": thread_id, "input": [{"type": "text", "text": "t2"}],
        }))
        assert fake.act(thread_id, {"text": "still works"}, timeout=15.0) == {}
        fake.end_turn(thread_id)
    finally:
        rpc.close()
        err.close()
        fake.kill_all()

    assert fake.live() == []
