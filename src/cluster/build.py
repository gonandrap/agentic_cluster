# cluster hook protocol 1
"""Which code is installed: the package's version and the git commit it came from.

Store-free on purpose (the thin client and `procs` import it): only `importlib.metadata`.
"""

import json
from importlib import metadata

from . import __version__

DIST = "agentic-cluster"


def _direct_url() -> dict:
    try:
        raw = metadata.distribution(DIST).read_text("direct_url.json")
        info = json.loads(raw) if raw else {}
    except (metadata.PackageNotFoundError, OSError, ValueError):
        return {}
    return info if isinstance(info, dict) else {}


def installed() -> tuple[str, str | None]:
    """(version, commit or None) of the installed package; this code's version when the
    package metadata is not there (a source checkout)"""
    try:
        dist = metadata.distribution(DIST)
    except metadata.PackageNotFoundError:
        return __version__, None
    vcs = _direct_url().get("vcs_info")
    commit = vcs["commit_id"] if isinstance(vcs, dict) and isinstance(
        vcs.get("commit_id"), str) else None
    return dist.version or __version__, commit


def source_url() -> str | None:
    """The repository the installed package was installed from (`direct_url.json`)"""
    url = _direct_url().get("url")
    if not isinstance(url, str) or not url:
        return None
    return url[4:] if url.startswith("git+") else url


def label(version: str, commit: str | None) -> str:
    """`agentic_cluster 0.2.0 (abc1234)`; the version alone when the install recorded no
    commit (an editable or source install)"""
    return f"agentic_cluster {version}" + (f" ({commit[:7]})" if commit else "")


def info() -> dict[str, str | None]:
    """`{version, commit, label}` of the installed package, as the UI shows it"""
    version, commit = installed()
    return {"version": version, "commit": commit, "label": label(version, commit)}

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
