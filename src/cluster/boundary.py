# cluster hook protocol 1
"""The CLI boundary: one printed object per verb and distinct exit codes (design 2)

| Exit | Meaning | Printed |
|---|---|---|
| 0 | ok | `{ok: true, ...}` |
| 1 | refused: the contract's own error (`state_changed`, `no_ci`, ...) | `{ok: false, error}` |
| 2 | bad arguments (`bad_args`) | `{ok: false, error: "bad_args"}` |
| 3 | busy: the store stayed locked past `busy_deadline` (db.py) | `{ok: false, error: "busy"}` |
| 4 | internal: a crash or an unusable store (`internal`, `schema_too_new`) | `{ok: false, error}` |

A crash never looks like a refusal: every exception reaching the boundary prints `internal`
(the traceback goes to stderr) and exits 4.
"""

import json
import sqlite3
import sys
import traceback
from collections.abc import Callable
from typing import Any

from . import CONTRACT
from .db import is_busy
from .errors import VerbError
from .schema import SchemaTooNew

OK, REFUSED, BAD_ARGS, BUSY, INTERNAL = 0, 1, 2, 3, 4


def emit(result: dict[str, Any], as_json: bool) -> None:
    result = {**result, "contract": CONTRACT}
    print(json.dumps(result, sort_keys=True) if as_json
          else json.dumps(result, indent=2, sort_keys=True))


def code_for(result: dict[str, Any]) -> int:
    if result.get("ok"):
        return OK
    return {"bad_args": BAD_ARGS, "busy": BUSY, "internal": INTERNAL,
            "schema_too_new": INTERNAL}.get(str(result.get("error")), REFUSED)


def guarded(fn: Callable[[], dict[str, Any]], as_json: bool,
            render: Callable[[dict[str, Any]], str] | None = None) -> int:
    """Run a verb body, print its one object, return its exit code; nothing escapes.
    `render`: a verb's human-readable form of a successful result, printed instead of the
    indented object when `--json` is not given (a refusal is always the object)"""
    try:
        result = fn()
    except VerbError as exc:
        result = exc.payload()
    except SchemaTooNew as exc:
        result = {"ok": False, "error": "schema_too_new", "detail": str(exc)}
    except sqlite3.OperationalError as exc:
        if is_busy(exc):  # SQLITE_LOCKED and every other error is internal
            result = {"ok": False, "error": "busy", "detail": str(exc)}
        else:
            result = _internal(exc)
    except Exception as exc:  # noqa: BLE001 - the boundary: a crash is reported, not raised
        result = _internal(exc)
    if render is not None and not as_json and result.get("ok"):
        try:
            text = render(result)
        except Exception as exc:  # noqa: BLE001 - the boundary: a crash is reported
            result = _internal(exc)
        else:
            print(text)
            return OK
    emit(result, as_json)
    return code_for(result)


def _internal(exc: BaseException) -> dict[str, Any]:
    traceback.print_exception(exc, file=sys.stderr)
    return {"ok": False, "error": "internal", "exception": type(exc).__name__}

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
