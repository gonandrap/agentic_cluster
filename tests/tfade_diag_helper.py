"""Temporary diagnostic (t-fade8460): why an exec of a flipping symlink prints nothing"""
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path


def point(link, target):
    tmp = f"{link}.upgrade-{os.getpid()}"
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    os.symlink(target, tmp)
    os.replace(tmp, link)


def run(mode, n, base):
    d = Path(tempfile.mkdtemp(dir=base))
    entries = []
    for v in ("v1", "v2"):
        e = d / v / "cluster"
        e.parent.mkdir()
        body = f"#!/bin/sh\necho {v}\n"
        if "diag" in mode:
            body += ('echo "argv0=$0" >&2\n'
                     'for f in /proc/$$/fd/*; do echo "$f -> $(readlink $f)" >&2; done\n')
        e.write_text(body)
        e.chmod(0o755)
        entries.append(str(e))
    link = d / "cluster"
    link.symlink_to(entries[0])
    stop = threading.Event()
    seen = []

    def runner():
        k = 0
        while not stop.is_set():
            k += 1
            argv = [str(link)]
            if "strace" in mode:
                argv = ["strace", "-f", "-tt", "-e",
                        "trace=execve,openat,open,read,readlink,newfstatat,statx,fstat",
                        "-o", str(d / f"st-{k}"), str(link)]
            p = subprocess.run(argv, capture_output=True, text=True)
            seen.append((k, p.returncode, p.stdout.strip(), p.stderr.strip()))
            if "strace" in mode and p.returncode == 0 and p.stdout.strip() in ("v1", "v2"):
                os.unlink(d / f"st-{k}")

    t = threading.Thread(target=runner)
    t.start()
    i = 0
    while len(seen) < n:
        if "static" in mode:
            time.sleep(0.001)
        else:
            point(str(link), entries[(i + 1) % 2])
        i += 1
    stop.set()
    t.join()
    bad = [s for s in seen if not (s[1] == 0 and s[2] in ("v1", "v2"))]
    print(f"== {mode}: {len(seen)} execs, {i} flips, {len(bad)} bad", flush=True)
    for k, rc, out, err in bad[:5]:
        print(f"-- bad #{k}: rc={rc} out={out!r}\n{err}", flush=True)
        st = d / f"st-{k}"
        if st.exists():
            print(st.read_text()[-6000:], flush=True)


if False and __name__ == "__main__":
    base = sys.argv[1]
    for mode in sys.argv[2:]:
        name, n = mode.split(":")
        run(name, int(n), base)
