# cluster hook protocol 1
"""Claude Code (`claude`), the default vendor: today's behaviour behind the `Vendor` interface

Every method calls the code that did the job before vendors existed (`sessions`, `roster`,
`harness`, `trust`), so argv, settings files, trust writes and the roster reading are unchanged
(design 3.2 to 3.7). `sessions` and `trust` are imported inside the methods: `sessions` imports
this package.
"""

import os
import re
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import harness, roster
from . import Vendor

if TYPE_CHECKING:
    import sqlite3

VERSION_TIMEOUT_S = 3.0
_CLUSTER_ID = re.compile(r"k-[0-9a-f]{8}")


def _cluster_home_from_cwd(cwd: str | None) -> str | None:
    """Derive `cluster_home` from a session cwd (`<cluster_home>/clusters/<k-xxxxxxxx>/...`),
    matching the innermost `clusters/<cluster_id>` segment and never returning `/`."""
    if not cwd or not os.path.isabs(cwd):
        return None
    parts = Path(os.path.normpath(cwd)).parts
    for idx in range(len(parts) - 2, 1, -1):
        if parts[idx] == "clusters" and _CLUSTER_ID.fullmatch(parts[idx + 1]):
            return str(Path(*parts[:idx]))
    return None


def session_env(base: Mapping[str, str], cluster_home: str | Path,
                guard: Any = None) -> dict[str, str]:
    """The environment a `claude` process (and any daemon it starts) runs with: scrubbed of
    `harness.SCRUB_ENV` (no `CLUSTER_*`, `BASH_ENV`, ...) and with `PATH` filtered by
    `harness.safe_path` so no writable, relative, cluster-home, temp-root, or world-writable
    directory reaches the session or daemon."""
    env = harness.scrub_env(base)
    env["PATH"] = os.pathsep.join(harness.safe_path(
        env.get("PATH", os.defpath), guard, cluster_home, harness.tmp_roots(base)))
    return env


def _guard_for(composed: harness.Composed, env: Mapping[str, str], cwd: str) -> Any:
    from .. import guards

    if not ({"CLUSTER_HOME", "CLUSTER_SESSION", "CLUSTER_ROLE", "CLUSTER_BRANCH"}
            <= set(composed.env)):
        return None
    home_dir = env.get("HOME") or str(Path.home())
    ident = {**harness.guard_inputs(env), **composed.env,
             "HOME": home_dir, "CLUSTER_USER_HOME": home_dir}
    return guards.context(ident, cwd)


class Claude(Vendor):
    name = "claude"
    cli = "claude"
    efforts = harness.EFFORTS
    explicit_cache_write = True
    supports_subcluster = True
    subagent_cost_mode = "separate_jsonl"

    def check_model(self, model: str) -> bool:
        from .. import sessions

        return sessions.MODEL_NAME.fullmatch(model) is not None

    def available(self, env: Mapping[str, str]) -> bool:
        return shutil.which(self.cli, path=env.get("PATH")) is not None

    def version(self, env: Mapping[str, str]) -> str | None:
        try:
            p = subprocess.run([self.cli, "--version"], capture_output=True, text=True,
                               env=dict(env), timeout=VERSION_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired):
            return None
        line = p.stdout.strip().splitlines()[:1]
        return line[0] if p.returncode == 0 and line else None

    def compose(self, bundle: harness.Bundle, role: str,
                ctx: harness.SessionContext) -> harness.Composed:
        return harness.compose(bundle, role, ctx)

    # the trust store is Claude's `~/.claude.json` (`trust.py` resolves None to it)

    def trust(self, conn: "sqlite3.Connection", order_id: str, dirs: Sequence[Path | str], *,
              trust_store: Path | None = None, home: Path | None = None) -> list[str]:
        from .. import trust

        return trust.trust_dirs(conn, order_id, dirs, config=trust_store, home=home)

    def untrust(self, conn: "sqlite3.Connection", order_id: str,
                dirs: Sequence[Path | str] | None = None, *, trust_store: Path | None = None,
                home: Path | None = None) -> list[str]:
        from .. import trust

        return trust.untrust(conn, order_id, dirs, config=trust_store, home=home)

    def ensure_trusted(self, conn: "sqlite3.Connection", order_id: str, *,
                       trust_store: Path | None = None, home: Path | None = None) -> list[str]:
        from .. import trust

        return trust.ensure_trusted(conn, order_id, config=trust_store, home=home)

    def start(self, name: str, composed: harness.Composed, prompt: str, *, cwd: str,
              env: Mapping[str, str]) -> str:
        from .. import layout, sessions

        ch = composed.env.get("CLUSTER_HOME") or _cluster_home_from_cwd(cwd) or str(
            layout.home_dir())
        guard = _guard_for(composed, env, cwd)
        run_env = session_env(env, ch, guard)
        cli = harness.resolve_cli(self.cli, env.get("PATH", os.defpath), run_env["PATH"])
        p = sessions._claude(sessions.spawn_argv(name, composed, prompt), cwd, run_env,
                             cli=cli, cluster_home=ch, guard=guard)
        if p.returncode != 0:
            raise self.classify((p.stderr + "\n" + p.stdout).strip(), p.returncode)
        short = sessions.short_id_of(p.stdout)
        if short is None:
            raise sessions.StartFailed(
                f"claude --bg printed no session id: {p.stdout.strip()[:300]}")
        return short

    def resume(self, session_id: str, message: str, *, cwd: str, env: Mapping[str, str],
               name: str | None = None, full: harness.Composed | None = None
               ) -> tuple[str | None, str]:
        from .. import layout, sessions

        if full is None:
            argv = sessions.resume_argv(session_id, message)
            ch = _cluster_home_from_cwd(cwd) or str(layout.home_dir())
            guard = None
        else:
            assert name is not None
            argv = sessions.resume_full_argv(session_id, name, full, message)
            ch = full.env.get("CLUSTER_HOME") or _cluster_home_from_cwd(cwd) or str(
                layout.home_dir())
            guard = _guard_for(full, env, cwd)
        run_env = session_env(env, ch, guard)
        cli = harness.resolve_cli(self.cli, env.get("PATH", os.defpath), run_env["PATH"])
        p = sessions._claude(argv, cwd, run_env, cli=cli, cluster_home=ch, guard=guard)
        if p.returncode != 0:
            raise self.classify((p.stderr + "\n" + p.stdout).strip(), p.returncode)
        return sessions.short_id_of(p.stdout), p.stderr

    def settings_carried(self, short_id: str, settings_path: str,
                         env: Mapping[str, str]) -> bool:
        from .. import sessions

        return sessions.carries_settings(sessions.saved_flags(short_id, env), settings_path)

    def stop(self, short_id: str, env: Mapping[str, str], wait: float) -> bool:
        from .. import sessions

        return sessions.stop_process(short_id, env, wait)

    def remove(self, short_id: str, env: Mapping[str, str]) -> bool:
        from .. import sessions

        return sessions.remove_process(short_id, env)

    def roster(self, env: Mapping[str, str]) -> list[roster.Row]:
        return roster.list_all(env)

    def classify(self, text: str, returncode: int | None = None) -> Exception:
        from .. import sessions

        return sessions.classify(text, returncode)


VENDOR = Claude()

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
