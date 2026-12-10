# cluster hook protocol 1
"""Codex as a vendor (docs/vendors.md 5): the adapter the core calls. Sessions run on the holder
(`codex_holder.py`); the facts it rests on are `codex.py`'s ASSUMPTIONS"""

import json
import re
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import harness, roster
from . import Vendor, codex, holder

if TYPE_CHECKING:
    import sqlite3

#: The version the facts were verified on (the probe and the smoke, docs/vendors.md 5.6)
VERIFIED_VERSION = "0.174.0"
#: `turn/start` `effort` values the catalog's models list
EFFORTS = ("low", "medium", "high", "xhigh", "max")
#: A model name Codex could be given (a pattern, not a lookup): OpenAI's model names. A role
#: whose bundle names a Claude model runs on Codex's own default (`DEFAULT_MODEL`, empty: no
#: model is sent; the transcript records the model Codex reports)
MODEL_NAME = re.compile(r"(gpt-|codex-|o[0-9])[a-z0-9][a-z0-9.-]{0,62}")
DEFAULT_MODEL = ""
VERSION_TIMEOUT_S = 10.0

#: The role prompt is the bundle's agent text plus this
ROLE_NOTE = """
## On this CLI (codex)
You cannot leave a command running in the background between turns: anything still running
when your turn ends is stopped. Wherever these instructions say to start `cluster wait` in the
background, end your turn instead: the cluster wakes you with a message when something is
waiting; then run `cluster wait --timeout 10` once in the foreground, handle what it prints and
end your turn again. Never run `cluster wait` in a loop. Every shell command and every patch is
checked before it runs; a refused one says why. Run commands without a terminal (no tty) and
never write to a running process's input. Commands already run in your working directory:
give no `workdir`, and use paths relative to it (`cd sub && ...` for a subdirectory); never
retype the working directory's absolute path. If the repository has an AGENTS.md, read it with
`cat AGENTS.md` before you start: it holds the project's notes for agents (the cluster does not
load it for you).
"""


class Codex(Vendor):
    name = "codex"
    cli = codex.CLI
    efforts = EFFORTS
    background_wait = False
    live_resume = True

    #: `.codex`: Codex loads a trusted project's configuration from it (the cluster runs no
    #: tree trusted; the user's own Codex may)
    tree_roots = (".codex",)

    def guarded_dirs(self, cluster_home: str, home: str, env: Mapping[str, str]) -> list[str]:
        return [f"{cluster_home.rstrip('/')}/{codex.STATE_DIR}", f"{home.rstrip('/')}/.codex"]

    def login_files(self, home: str, env: Mapping[str, str]) -> list[str]:
        return [f"{home.rstrip('/')}/.codex/{codex.LOGIN_FILE}"]

    def doctor(self, env: Mapping[str, str]) -> dict[str, Any]:
        """The verified version, the model catalog Codex fetched (`models_cache.json`: a
        session copies it; none: `codex_catalog_missing`), and the installed version's
        self-test: `passed`, `failed: <why>` (turns blocked), or `not run`"""
        from .. import home
        from .codex_selftest import state

        version, rec = state(env, home.cluster_home())
        verdict = ("not run" if not rec else "passed" if rec.get("passed")
                   else f"failed: {rec.get('detail')}")
        return {"verified_version": VERIFIED_VERSION, "selftest": verdict,
                "selftest_version": version, "models_cache": catalog_state(env)}

    def check_model(self, model: str) -> bool:
        return MODEL_NAME.fullmatch(model) is not None

    def role_model(self, bundle_model: str) -> str:
        return bundle_model if self.check_model(bundle_model) else DEFAULT_MODEL

    def available(self, env: Mapping[str, str]) -> bool:
        return shutil.which(self.cli, path=env.get("PATH")) is not None

    def version(self, env: Mapping[str, str]) -> str | None:
        try:
            p = subprocess.run([self.cli, "--version"], capture_output=True, text=True,
                               env=dict(env), timeout=VERSION_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired):
            return None
        m = codex.VERSION_TEXT.search(p.stdout)
        return m.group(1) if p.returncode == 0 and m else None

    def compose(self, bundle: harness.Bundle, role: str,
                ctx: harness.SessionContext) -> harness.Composed:
        """The holder's launch: written as the session's settings file and as `launch.json`"""
        from .. import guards

        if ctx.role != role:
            raise ValueError(f"context is for {ctx.role!r}, not {role!r}")
        ident = holder.identity_env(ctx.cluster_home, ctx.session_id, role, ctx.branch,
                                    ctx.home)
        g = guards.context(ident)
        effort = ctx.effort or bundle.roles[role]["effort"]
        model = ctx.model or self.role_model(bundle.roles[role]["model"])
        spec = {"vendor": self.name, "role": role, "session_id": ctx.session_id,
                "cluster_id": g.cluster_id, "cluster_home": ctx.cluster_home,
                "user_home": ctx.home, "branch": ctx.branch, "cwd": g.own[0],
                "cluster_bin": ctx.cluster_bin,
                "model": model if self.check_model(model) else DEFAULT_MODEL,
                "effort": effort if effort in EFFORTS else "high",
                "system_prompt": bundle.agents[role].prompt + ROLE_NOTE,
                "dir": str(codex.session_dir(ctx.cluster_home, g.cluster_id, ctx.session_id)),
                "transcript": str(codex.transcript_path(ctx.cluster_home, g.cluster_id,
                                                        ctx.session_id))}
        return harness.Composed(spec, [], {}, ctx.settings_path)

    # -- trust: the session's own CODEX_HOME runs the tree untrusted; nothing to record

    def trust(self, conn: "sqlite3.Connection", order_id: str, dirs: Sequence[Path | str], *,
              trust_store: Path | None = None, home: Path | None = None) -> list[str]:
        return []

    def untrust(self, conn: "sqlite3.Connection", order_id: str,
                dirs: Sequence[Path | str] | None = None, *, trust_store: Path | None = None,
                home: Path | None = None) -> list[str]:
        return []

    def ensure_trusted(self, conn: "sqlite3.Connection", order_id: str, *,
                       trust_store: Path | None = None, home: Path | None = None) -> list[str]:
        return []

    # -- the session's holder

    def start(self, name: str, composed: harness.Composed, prompt: str, *, cwd: str,
              env: Mapping[str, str]) -> str:
        spec = dict(composed.settings)
        d = Path(spec["dir"])
        self._call(codex.start_holder, d, {**spec, "name": name}, prompt, env)
        return d.name

    def resume(self, session_id: str, message: str, *, cwd: str, env: Mapping[str, str],
               name: str | None = None, full: harness.Composed | None = None
               ) -> tuple[str | None, str]:
        """A live holder takes the message in its inbox (a turn, or a steer of the running
        one). No live holder: one is started that resumes the thread (`thread/resume`)"""
        d = codex.find_by_conversation(session_id)
        launch = None
        if full is not None:
            spec = dict(full.settings)
            d = Path(spec["dir"])
            launch = {**spec, "name": name or spec.get("name")}
        if d is None:
            raise self._failed("resume_refused", f"no codex session directory for {session_id}")
        self._call(codex.deliver, d, message, env, launch=launch, conversation=session_id)
        return d.name, ""

    def settings_carried(self, short_id: str, settings_path: str,
                         env: Mapping[str, str]) -> bool:
        return True  # every holder start reads launch.json, which the cluster wrote

    def stop(self, short_id: str, env: Mapping[str, str], wait: float) -> bool:
        d = codex.find_by_short(short_id)
        return d is None or holder.stop_holder(d, wait)

    def remove(self, short_id: str, env: Mapping[str, str]) -> bool:
        d = codex.find_by_short(short_id)
        return d is None or holder.remove_holder(d)

    def roster(self, env: Mapping[str, str]) -> list[roster.Row]:
        rows = []
        for d in sorted(codex.codex_root().glob("k-*/s-*")):
            row = holder_row(d)
            if row is not None:
                rows.append(row)
        return rows

    def classify(self, text: str, returncode: int | None = None) -> Exception:
        if returncode == 127:
            return self._failed("cli_missing", text or "codex: command not found")
        return self._failed("start_failed", text or f"codex exited {returncode}")

    @staticmethod
    def _failed(code: str, detail: str) -> Exception:
        from .. import sessions

        known = {"usage_limit": sessions.UsageLimit, "auth_failed": sessions.AuthFailed,
                 "cli_missing": sessions.CliMissing, "resume_refused": sessions.ResumeRefused,
                 "start_failed": sessions.StartFailed}
        cls = known.get(code)
        if cls is not None:
            return cls(detail)
        e = sessions.StartFailed(detail)
        e.code = e.error = code  # the named failure is the lost reason
        return e

    def _call(self, fn: Any, *args: Any, **kwargs: Any) -> None:
        try:
            fn(*args, **kwargs)
        except holder.HolderError as e:
            raise self._failed(e.code, e.detail) from None


def catalog_state(env: Mapping[str, str]) -> str:
    """`~/.codex/models_cache.json` as a session would copy it: `<n> models`, or why not"""
    path = Path(env.get("HOME") or Path.home()) / ".codex" / codex.MODELS_CACHE
    try:
        models = json.loads(path.read_text())["models"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        return f"missing: {type(e).__name__} (run `codex` once so it writes its model catalog)"
    if not isinstance(models, list) or not models:
        return "missing: no model (run `codex` once so it writes its model catalog)"
    return f"{len(models)} models"


def holder_row(d: Path) -> roster.Row | None:
    """The canonical roster row of one session directory, once Codex gave its thread id"""
    state = holder.read_json(d / "state.json")
    conv = state.get("conversation_id")
    if not isinstance(conv, str) or not conv:
        return None
    live = holder.alive(d)
    pid = state.get("pid") if live and isinstance(state.get("pid"), int) else None
    launch = holder.read_json(d / "launch.json")
    return roster.Row(short_id=d.name, session_id=conv, name=str(launch.get("name") or ""),
                      cwd=str(launch.get("cwd") or ""), pid=pid,
                      status=str(state.get("status") or "") if pid else "", state="",
                      kind="background", raw=state)


VENDOR = Codex()


#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the hooks then allow nothing (`hook.complete`)
END_OF_MODULE = True
