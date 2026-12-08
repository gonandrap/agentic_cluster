"""Claude Code (`claude`), the default vendor: today's behaviour behind the `Vendor` interface

Every method calls the code that did the job before vendors existed (`sessions`, `roster`,
`harness`, `trust`), so argv, settings files, trust writes and the roster reading are unchanged
(design 3.2 to 3.7). `sessions` and `trust` are imported inside the methods: `sessions` imports
this package, and `cluster hook` loads this module on every tool call without needing either.
"""

import shutil
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from .. import harness, roster
from . import Ref, Vendor

if TYPE_CHECKING:  # the hook's allow path loads this module, never sqlite3
    import sqlite3

#: Untracked files the cluster writes into a tree, kept out of every commit
EXCLUDES = ("/.claude/agents/cluster-*.md",)
VERSION_TIMEOUT_S = 10.0


class Claude(Vendor):
    name = "claude"
    cli = "claude"
    efforts = harness.EFFORTS
    background_wait = True
    mid_turn_mail = True
    child_programs = ("claude",)
    canonical_hooks = True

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

    def prepare_tree(self, tree: Path | str, bundle: harness.Bundle,
                     roles: Iterable[str] = harness.ROLES) -> list[Path]:
        return harness.install_agents(bundle, tree, roles)

    def tree_excludes(self) -> tuple[str, ...]:
        return EXCLUDES

    def guarded_paths(self, home: str) -> tuple[str, ...]:
        h = home.rstrip("/")
        return (f"{h}/.claude", f"{h}/.claude.json")

    def trust(self, conn: "sqlite3.Connection", order_id: str, dirs: Sequence[Path | str], *,
              config: Path | None = None, home: Path | None = None) -> list[str]:
        from .. import trust

        return trust.trust_dirs(conn, order_id, dirs, config=config, home=home)

    def untrust(self, conn: "sqlite3.Connection", order_id: str,
                dirs: Sequence[Path | str] | None = None, *, config: Path | None = None,
                home: Path | None = None) -> list[str]:
        from .. import trust

        return trust.untrust(conn, order_id, dirs, config=config, home=home)

    def ensure_trusted(self, conn: "sqlite3.Connection", order_id: str, *,
                       config: Path | None = None, home: Path | None = None) -> list[str]:
        from .. import trust

        return trust.ensure_trusted(conn, order_id, config=config, home=home)

    def start(self, ref: Ref, composed: harness.Composed, prompt: str, *, cwd: str,
              env: Mapping[str, str]) -> str:
        from .. import sessions

        assert ref.name is not None
        p = sessions._claude(sessions.spawn_argv(ref.name, composed, prompt), cwd, env)
        if p.returncode != 0:
            raise self.classify((p.stderr + "\n" + p.stdout).strip(), p.returncode)
        short = sessions.short_id_of(p.stdout)
        if short is None:
            raise sessions.StartFailed(
                f"claude --bg printed no session id: {p.stdout.strip()[:300]}")
        return short

    def resume(self, ref: Ref, session_id: str, message: str, *, cwd: str,
               env: Mapping[str, str], full: harness.Composed | None = None
               ) -> tuple[str | None, str]:
        from .. import sessions

        if full is not None:
            assert ref.name is not None
        argv = (sessions.resume_argv(session_id, message) if full is None
                else sessions.resume_full_argv(session_id, str(ref.name), full, message))
        p = sessions._claude(argv, cwd, env)
        if p.returncode != 0:
            raise self.classify((p.stderr + "\n" + p.stdout).strip(), p.returncode)
        return sessions.short_id_of(p.stdout), p.stderr

    def settings_carried(self, ref: Ref, short_id: str, settings_path: str,
                         env: Mapping[str, str]) -> bool:
        from .. import sessions

        return sessions.carries_settings(sessions.saved_flags(short_id, env), settings_path)

    def stop(self, ref: Ref, short_id: str, env: Mapping[str, str], wait: float) -> bool:
        from .. import sessions

        return sessions.stop_process(short_id, env, wait)

    def remove(self, ref: Ref, short_id: str, env: Mapping[str, str]) -> bool:
        from .. import sessions

        return sessions.remove_process(short_id, env)

    def roster(self, home: Path, env: Mapping[str, str]) -> list[roster.Row]:
        return roster.list_all(env)

    def classify(self, text: str, returncode: int | None = None) -> Exception:
        from .. import sessions

        return sessions.classify(text, returncode)


VENDOR = Claude()
