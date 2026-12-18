"""TEMPORARY diagnostic (t-fade8460), removed before the PR is delivered"""
import contextlib
import io
import os
import platform
import subprocess

import tfade_diag_helper as h


def test_tfade_diag(tmp_path):
    secs = float(os.environ.get("TFADE_SECS", "15"))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        print(platform.platform(), subprocess.run(["sh", "-c", "ls -l /bin/sh; df -T ."],
                                                  capture_output=True, text=True,
                                                  cwd=tmp_path).stdout)
        for mode in ("static-exec", "readlink", "openread", "exec", "shexec"):
            h.run(mode, secs, str(tmp_path))
    raise AssertionError("TFADE-DIAG\n" + buf.getvalue())
