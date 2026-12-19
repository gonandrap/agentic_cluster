# cluster hook protocol 1
"""`cluster ui`: the local, read-only status page (design 5)

Two routes, GET only: `/api/status` (the snapshot JSON, `snapshot.snapshot`, plus `build`: the
version and commit this server runs, `build.info`, on errors too) and `/` (one self-contained
HTML page that renders nothing but that JSON). Binds a loopback address; any
request whose `Host` is not `<bound host>:<port>`, `127.0.0.1:<port>` or `localhost:<port>`
gets 421 (DNS rebinding). No cookies, no request bodies read, no writes: the store is opened
read-only per request.
"""

import argparse
import ipaddress
import json
import signal
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any, NoReturn

from .. import CONTRACT, build, home, procs, registry, schema, units
from . import snapshot, store

DEFAULT_PORT = 8790
DEFAULT_HOST = "127.0.0.1"
STATUS_PATH = "/api/status"
PAGE_PATHS = ("/", "/index.html")

#: Strict: the page may talk only to its own origin, load nothing, be framed by nobody
CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline';"
       " connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none';"
       " frame-ancestors 'none'")


def page_html() -> bytes:
    return (resources.files(__package__) / "page.html").read_bytes()


def allowed_hosts(host: str, port: int) -> frozenset[str]:
    names = {"127.0.0.1", "localhost", host.lower()}
    out = set()
    for name in names:
        out.add(f"[{name}]:{port}" if ":" in name else f"{name}:{port}")
    return frozenset(out)


def is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Handler(BaseHTTPRequestHandler):
    server_version = "cluster-ui"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 30  # seconds: a stalled or idle client socket is dropped
    # set per server by `make_server`
    db_path: Path
    cluster_home: Path
    hosts: frozenset[str]
    build: dict[str, str | None]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib name
        pass

    def handle(self) -> None:
        try:
            super().handle()
        except (ConnectionError, TimeoutError):
            pass  # the client hung up or went silent past `timeout`: nothing to answer

    def _send(self, code: int, body: bytes, content_type: str,
              extra: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, obj: dict[str, Any], extra: dict[str, str] | None = None) -> None:
        body = json.dumps({**obj, "contract": CONTRACT}, sort_keys=True).encode()
        self._send(code, body, "application/json; charset=utf-8", extra)

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if host in self.hosts:
            return True
        self.close_connection = True
        self._json(421, {"ok": False, "error": "misdirected_request",
                         "detail": "Host must be this server's loopback address and port"})
        return False

    def _refuse(self) -> None:
        self.close_connection = True  # any body is left unread
        if self._host_ok():
            self._json(405, {"ok": False, "error": "method_not_allowed",
                             "detail": "read-only: GET only"}, {"Allow": "GET"})

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_HEAD = _refuse
    do_TRACE = do_CONNECT = do_PROPFIND = _refuse

    def do_GET(self) -> None:  # noqa: N802 - stdlib name
        if not self._host_ok():
            return
        path = self.path.split("?", 1)[0].split("#", 1)[0]
        if path == STATUS_PATH:
            code, obj = read_status(self.db_path, self.cluster_home)
            self._json(code, {**obj, "build": self.build})
        elif path in PAGE_PATHS:
            self._send(200, page_html(), "text/html; charset=utf-8")
        else:
            self._json(404, {"ok": False, "error": "not_found",
                             "detail": f"routes: GET / and GET {STATUS_PATH}"})


def read_status(db_path: Path, cluster_home: Path) -> tuple[int, dict[str, Any]]:
    """One snapshot as (HTTP code, object); errors are objects too, never a traceback"""
    try:
        conn = store.open_readonly(db_path)
    except schema.SchemaTooNew as exc:
        return 500, {"ok": False, "error": "schema_too_new", "detail": str(exc)}
    except sqlite3.Error as exc:
        return 503, {"ok": False, "error": "unavailable", "detail": type(exc).__name__}
    try:
        return 200, snapshot.snapshot(conn, time.time(), cluster_home)
    except sqlite3.OperationalError as exc:
        busy = "locked" in str(exc) or "busy" in str(exc)
        return 503, {"ok": False, "error": "busy" if busy else "internal",
                     "detail": type(exc).__name__}
    except Exception as exc:  # noqa: BLE001 - the page shows an error, the server stays up
        return 500, {"ok": False, "error": "internal", "detail": type(exc).__name__}
    finally:
        if conn is not None:
            conn.close()


def make_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                cluster_home: Path | None = None) -> ThreadingHTTPServer:
    """A server bound to `host:port` (port 0: any free port), not yet serving"""
    root = cluster_home or home.cluster_home()
    handler = type("BoundHandler", (Handler,), {
        "db_path": home.db_path(root), "cluster_home": root, "hosts": frozenset(),
        # read once: what this process runs, not what a later install put on disk
        "build": build.info()})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    handler.hosts = allowed_hosts(host, server.server_address[1])
    return server


class _Args(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise ValueError(message)


def _port(value: str) -> int:
    n = int(value)
    if not 0 <= n <= 65535:
        raise ValueError(value)
    return n


def _unit_main(argv: list[str]) -> int:
    p = _Args(prog="cluster ui unit",
              description="print a service unit (systemd or macOS LaunchAgent plist) for the"
                          " status page")
    p.add_argument("--port", type=_port, default=None,
                   help="pass --port N in the unit (default: omit --port, server uses 8790)")
    p.add_argument("--format", choices=units.UNIT_FORMATS, default=None,
                   help="unit format: systemd or launchd (default: launchd on macOS, systemd"
                        " otherwise)")
    p.add_argument("--launchd", action="store_true",
                   help="alias for --format launchd")
    p.add_argument("--json", action="store_true", help="print the unit as one JSON object")
    try:
        a = p.parse_args(argv)
        fmt = units.resolve_unit_format(a.format, launchd=a.launchd)
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": "bad_args", "detail": str(exc),
                          "contract": CONTRACT}))
        return 2
    except SystemExit as exc:  # --help
        return int(exc.code or 0)
    text = (units.launchd_plist(units.UI, port=a.port) if fmt == "launchd"
            else units.unit_text(units.UI, port=a.port))
    if a.json:
        print(json.dumps({"ok": True, "contract": CONTRACT, "unit": text}, sort_keys=True))
    else:
        print(text, end="")
    return 0


def main(verb: str, argv: list[str]) -> int:
    """`cluster ui [--port N] [--host 127.0.0.1] [--json]`: serve until interrupted
    (Ctrl-C, SIGTERM); `cluster ui unit [--port N] [--format {systemd,launchd}] [--launchd]
    [--json]` prints a systemd user unit or macOS LaunchAgent plist for it"""
    if argv[:1] == ["unit"]:
        return _unit_main(argv[1:])
    p = _Args(prog="cluster ui", description="the local, read-only status page")
    p.add_argument("--port", type=_port, default=DEFAULT_PORT, help="0: any free port")
    p.add_argument("--host", default=DEFAULT_HOST, help="a loopback address only")
    p.add_argument("--json", action="store_true", help="print the URL as one JSON object")
    try:
        a = p.parse_args(argv)
        if not is_loopback(a.host):
            raise ValueError(f"--host {a.host}: only a loopback address may be bound")
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": "bad_args", "detail": str(exc),
                          "contract": CONTRACT}))
        return 2
    except SystemExit as exc:  # --help
        return int(exc.code or 0)
    try:
        server = make_server(a.host, a.port)
    except OSError as exc:
        print(json.dumps({"ok": False, "error": "internal", "detail": str(exc),
                          "contract": CONTRACT}))
        return 4
    bound = server.server_address[1]
    shown = f"[{a.host}]" if ":" in a.host else a.host
    url = f"http://{shown}:{bound}/"
    if a.json:
        print(json.dumps({"ok": True, "url": url, "status": url.rstrip("/") + STATUS_PATH,
                          "contract": CONTRACT}), flush=True)
    else:
        print(f"cluster ui: {url} (read-only; Ctrl-C stops it)", flush=True)
    previous = None
    if threading.current_thread() is threading.main_thread():
        previous = signal.signal(signal.SIGTERM, _interrupted)
    try:
        registry.register_service("ui", home.cluster_home())
        with procs.running("ui"):
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
    return 0


def _interrupted(*_args: Any) -> None:
    """SIGTERM ends `serve_forever` as Ctrl-C does, so the process record is removed"""
    raise KeyboardInterrupt


def serve_in_thread(server: ThreadingHTTPServer) -> threading.Thread:
    """Tests: serve on a daemon thread; stop with `server.shutdown()`"""
    t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                         daemon=True)
    t.start()
    return t

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True


if __name__ == "__main__":
    sys.exit(main("ui", sys.argv[1:]))
