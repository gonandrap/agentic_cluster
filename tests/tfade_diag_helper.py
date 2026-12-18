"""Temporary diagnostic (t-fade8460): why an exec of a flipping symlink prints nothing"""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

READER = r'''
import os, subprocess, sys, time, collections
link, mode, secs = sys.argv[1], sys.argv[2], float(sys.argv[3])
end = time.monotonic() + secs
n, bad = 0, collections.Counter()
samples = []
while time.monotonic() < end:
    n += 1
    if mode == "readlink":
        try:
            r = os.readlink(link)
        except OSError as e:
            r = "ERR " + type(e).__name__
        if not r.endswith(("/v1/cluster", "/v2/cluster")):
            bad[r] += 1
    elif mode == "openread":
        try:
            fd = os.open(link, os.O_RDONLY)
            try:
                r = os.read(fd, 100).decode()
            except OSError as e:
                r = "READERR " + type(e).__name__
            os.close(fd)
        except OSError as e:
            r = "OPENERR " + type(e).__name__
        if r not in ("#!/bin/sh\necho v1\n", "#!/bin/sh\necho v2\n"):
            bad[repr(r)] += 1
    else:
        argv = [link] if mode == "exec" else ["/bin/sh", link]
        p = subprocess.run(argv, capture_output=True, text=True)
        if not (p.returncode == 0 and p.stdout.strip() in ("v1", "v2")):
            bad[repr((p.returncode, p.stdout, p.stderr))] += 1
print(f"{mode}: {n} tries, {sum(bad.values())} bad: {dict(bad.most_common(5))}")
'''


def point(link, target):
    tmp = f"{link}.upgrade-{os.getpid()}"
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    os.symlink(target, tmp)
    os.replace(tmp, link)


def run(mode, secs, base):
    d = Path(tempfile.mkdtemp(dir=base))
    entries = []
    for v in ("v1", "v2"):
        e = d / v / "cluster"
        e.parent.mkdir()
        e.write_text(f"#!/bin/sh\necho {v}\n")
        e.chmod(0o755)
        entries.append(str(e))
    link = d / "cluster"
    link.symlink_to(entries[0])
    flip = not mode.startswith("static")
    rmode = mode.removeprefix("static-")
    p = subprocess.Popen([sys.executable, "-c", READER, str(link), rmode, str(secs)],
                         stdout=subprocess.PIPE, text=True)
    i = 0
    while p.poll() is None:
        if flip:
            point(str(link), entries[(i + 1) % 2])
        else:
            time.sleep(0.01)
        i += 1
    out = p.stdout.read() if p.stdout else ""
    print(f"== {mode} (link {len(str(entries[0]))} chars, {i} flips): {out.strip()}", flush=True)
