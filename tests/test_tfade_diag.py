"""TEMPORARY diagnostic (t-fade8460), removed before the PR is delivered"""
import contextlib
import io
import os
import shutil

import tfade_diag_helper as h


def test_tfade_diag(tmp_path):
    scale = float(os.environ.get("TFADE_SCALE", "0.5"))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        modes = [("static", 300), ("flip", 1500), ("flipdiag", 600)]
        if shutil.which("strace"):
            modes.append(("flipstrace", 300))
        for name, n in modes:
            h.run(name, max(1, int(n * scale)), str(tmp_path))
    raise AssertionError("TFADE-DIAG\n" + buf.getvalue())
