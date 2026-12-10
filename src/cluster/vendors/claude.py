# cluster hook protocol 1
"""Claude Code (`claude`), the default vendor: today's behaviour behind the `Vendor` interface

Every method calls the code that did the job before vendors existed (`sessions`, `roster`,
`harness`, `trust`), so argv, settings files, trust writes and the roster reading are unchanged
(design 3.2 to 3.7). `sessions` and `trust` are imported inside the methods: `sessions` imports
this package.
"""

import shutil
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from .. import harness, roster
from . import Vendor

if TYPE_CHECKING:
    import sqlite3

VERSION_TIMEOUT_S = 3.0


class Claude(Vendor):
    name = "claude"
    cli = "claude"
    efforts = harness.EFFORTS

    def config_dirs(self, home: str, env: Mapping[str, str]) -> list[str]:
        """`~/.claude`, and the config dir the supervisor runs Claude with: its login
        (`.credentials.json`) and its transcripts (`projects/`)"""
        out = [f"{home.rstrip('/')}/.claude"]
        out += [env[k] for k in ("CLUSTER_CONFIG_DIR", "CLAUDE_CONFIG_DIR")
                if env.get(k, "").startswith("/")]
        return out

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
        from .. import sessions

        p = sessions._claude(sessions.spawn_argv(name, composed, prompt), cwd, env)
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
        from .. import sessions

        if full is None:
            argv = sessions.resume_argv(session_id, message)
        else:
            assert name is not None
            argv = sessions.resume_full_argv(session_id, name, full, message)
        p = sessions._claude(argv, cwd, env)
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
