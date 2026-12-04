"""Start one probe session exactly as the build will: `claude --bg -n <name>` plus the flags,
cwd and environment `step6_setup.py` composed (`harness.compose`, default bundle).

    uv run python scripts/probes/step6_spawn.py <launch.json> <name> <prompt> [options]

Options:
  --debug-file <path>   add `--debug-file` (a probe aid the build does not pass)
  --drop <flag>         leave a composed flag out (with its value), repeatable
  --add <arg>           append an extra argument before `--`, repeatable
  --settings <path>     use this settings file instead of the composed one
  --cwd <path>          start in this directory instead of the composed cwd
  --model <m>           replace the composed `--model` value
  --print-only          print the argv and stop

The spawn environment is the caller's, scrubbed by `harness.scrub_env`, plus the composed env.
"""

import argparse
import json
import os
import subprocess
import sys

from cluster import harness

VALUED = {"--agents", "--agent", "--setting-sources", "--settings", "--permission-mode",
          "--model", "--effort", "--autocompact"}


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("launch")
    p.add_argument("name")
    p.add_argument("prompt")
    p.add_argument("--debug-file")
    p.add_argument("--drop", action="append", default=[])
    p.add_argument("--add", action="append", default=[])
    p.add_argument("--settings")
    p.add_argument("--cwd")
    p.add_argument("--model")
    p.add_argument("--print-only", action="store_true")
    a = p.parse_args()
    launch = json.load(open(a.launch))
    flags, it = [], iter(launch["flags"])
    for f in it:
        value = next(it) if f in VALUED else None
        if f in a.drop:
            continue
        if f == "--settings" and a.settings:
            value = a.settings
        if f == "--model" and a.model:
            value = a.model
        flags += [f] if value is None else [f, value]
    argv = ["claude", "--bg", "-n", a.name, *flags]
    if a.debug_file:
        argv += ["--debug-file", a.debug_file]
    argv += [*a.add, "--", a.prompt]
    shown = [x if len(x) < 120 else x[:60] + "...(json)" for x in argv]
    print("argv:", json.dumps(shown))
    if a.print_only:
        return 0
    env = {**harness.scrub_env(os.environ), **launch["env"]}
    r = subprocess.run(argv, cwd=a.cwd or launch["cwd"], env=env, text=True,
                       capture_output=True)
    print("exit:", r.returncode)
    print(r.stdout.strip())
    print(r.stderr.strip(), file=sys.stderr)
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
