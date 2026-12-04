#!/usr/bin/python3 -I
"""Stand-in for `cluster hook` in step 6 probes (the real hook is step 7).

Registered by `harness.compose(..., cluster_bin=<this file>)`, so the settings file runs
`<this file> hook` on PreToolUse, PostToolUse, Stop and StopFailure. It appends one JSON line per
call to `$CLUSTER_HOME/../hook.log`: the payload as received plus the CLUSTER_* environment.

Test behaviours, keyed on the tool input text:
- PreToolUse on a tool whose input contains `BLOCKME`: reason on stderr, exit 2.
- PostToolUse on a tool whose input contains `MAILME`: prints a `hookSpecificOutput` object with
  `additionalContext` (shape A). `MAILME_B` prints a top-level `additionalContext` instead
  (shape B), `MAILME_C` a plain stdout line (shape C).
"""

import json
import os
import sys
import time
from pathlib import Path


def main() -> int:
    if sys.argv[1:2] != ["hook"]:
        print("stub: only `hook` is implemented", file=sys.stderr)
        return 1
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = {"_raw": raw}
    env = {k: v for k, v in os.environ.items() if k.startswith("CLUSTER_")}
    log = Path(os.environ.get("CLUSTER_HOME", "/nonexistent")).parent / "hook.log"
    with open(log, "a") as f:
        f.write(json.dumps({"ts": time.time(), "env": env, "payload": payload}) + "\n")
    event = payload.get("hook_event_name")
    text = json.dumps(payload.get("tool_input", ""))
    if event == "PreToolUse" and "BLOCKME" in text:
        print("cluster stub: refused, the command contains BLOCKME (probe 9)", file=sys.stderr)
        return 2
    if event == "PostToolUse":
        if "MAILME_B" in text:
            print(json.dumps({"additionalContext": "MAIL B: the word is HERON"}))
        elif "MAILME_C" in text:
            print("MAIL C: the word is OTTER")
        elif "MAILME" in text:
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": "MAIL A: the word is PELICAN"}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
