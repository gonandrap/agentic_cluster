"""TEMPORARY diagnostic (t-fade8460), removed before the PR is delivered"""
import contextlib
import io
import shutil

import tfade_diag_helper as h


def test_tfade_diag(tmp_path):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        modes = ["static:3000", "flip:20000", "flipdiag:20000"]
        if shutil.which("strace"):
            modes.append("flipstrace:3000")
        for m in modes:
            name, n = m.split(":")
            h.run(name, int(n), str(tmp_path))
    raise AssertionError("TFADE-DIAG\n" + buf.getvalue())
