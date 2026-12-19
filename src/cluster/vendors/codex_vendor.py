# cluster hook protocol 1
"""Codex as a vendor (docs/vendors.md 5): the adapter the core calls. Sessions run on the holder
(`codex_holder.py`); the facts it rests on are `codex.py`'s ASSUMPTIONS"""

import json
import os
import re
import shutil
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
MODEL_NAME = re.compile(
    r"(?:(?:gpt-|codex-)[a-z0-9][a-z0-9.-]{0,62}|o[0-9](?:[a-z0-9.-]{0,61}[a-z0-9])?)")
DEFAULT_MODEL = ""
#: A cold `codex --version` can take seconds; a timeout is transient (`version_status`)
VERSION_TIMEOUT_S = 30.0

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


def _home(env: Mapping[str, str]) -> str | None:
    """The cluster home `env` names (the adapter's every lookup is in it); None: this
    process's own (`home.cluster_home`)"""
    h = env.get("CLUSTER_HOME", "")
    return h if h.startswith("/") else None


def find_by_short(short_id: str, cluster_home: str | Path | None = None) -> Path | None:
    found = sorted(codex.codex_root(cluster_home).glob(f"k-*/{short_id}")) if short_id else []
    return found[0] if found else None


def find_by_conversation(thread_id: str, cluster_home: str | Path | None = None) -> Path | None:
    for d in sorted(codex.codex_root(cluster_home).glob("k-*/s-*")):
        if holder.read_json(d / "state.json").get("conversation_id") == thread_id:
            return d
    return None


def pending_pause(d: Path) -> tuple[str, str, str] | None:
    """(code, detail, failure id) of a pausing failure an ended holder recorded and did not get
    to pause the order for: its pause failed (`pause_pending`), or it ended between the record
    and the pause. None while the holder runs (it is still retrying), and once the pause is
    done"""
    from .codex_holder import PAUSING

    if holder.alive(d):
        return None
    state = holder.read_json(d / "state.json")
    if state.get("pause_done") or ("pause_pending" in state and state["pause_pending"] is None):
        return None
    recorded = state.get("failure")
    recorded = recorded if isinstance(recorded, dict) else {}
    for f in (state.get("pause_pending"), state.get("failure")):
        if isinstance(f, dict) and f.get("code") in PAUSING:
            return str(f["code"]), str(f.get("detail") or ""), holder.failure_id(recorded)
    return None


def pause_done(d: Path) -> None:
    """The order was paused for the holder's failure (`pending_pause`)"""
    state = holder.read_json(d / "state.json")
    state["pause_done"] = True
    holder.write_json(d / "state.json", state)


class Codex(Vendor):
    name = "codex"
    cli = codex.CLI
    efforts = EFFORTS
    background_wait = False
    live_resume = True
    reports_per_call_usage = False
    explicit_cache_write = False
    subagent_cost_mode = "thread_stream"

    # what the guard keeps every session from: `harness.VENDOR_FACTS["codex"]` (`facts`),
    # data on the guard's path; `codex.CLI`, `STATE_DIR` and `LOGIN_FILE` must agree with it
    # (test_codex_vendor)

    def doctor(self, env: Mapping[str, str]) -> dict[str, Any]:
        """The verified version, the model catalog Codex fetched (`models_cache.json`: a
        session copies it; none: `codex_catalog_missing`), and the installed version's
        self-test: `passed`, `failed: <why>` (turns blocked), or `not run`"""
        from .. import home
        from .codex_selftest import guard_hash, state

        ch = Path(_home(env) or home.cluster_home())
        version, rec = state(env, ch)
        verdict = ("not run" if not rec else "passed" if rec.get("passed")
                   else f"failed: {rec.get('detail')}")
        return {"verified_version": VERIFIED_VERSION, "selftest": verdict,
                "selftest_version": version, "selftest_guard": guard_hash(),
                "models_cache": catalog_state(env, version=version, cluster_home=ch)}

    def check_model(self, model: str) -> bool:
        return MODEL_NAME.fullmatch(model) is not None

    def role_model(self, bundle_model: str) -> str:
        return bundle_model if self.check_model(bundle_model) else DEFAULT_MODEL

    def available(self, env: Mapping[str, str]) -> bool:
        return shutil.which(self.cli, path=env.get("PATH")) is not None

    def version(self, env: Mapping[str, str]) -> str | None:
        return self.version_status(env)[0]

    def version_status(self, env: Mapping[str, str]) -> tuple[str | None, str | None, bool]:
        from . import read_version

        return read_version(self.name, self.cli, env, run_env=env,
                            timeout=VERSION_TIMEOUT_S, pattern=codex.VERSION_TEXT, group=1)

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
        role_spec = bundle.roles[role]
        note = ""
        if (ctx.validation_contract is not None or ctx.allow_subcluster is not None
                or ctx.worker_allow_subcluster is not None):
            effective_allow = harness.resolve_allow_subcluster(role_spec, ctx.allow_subcluster)
            worker_allow = (ctx.worker_allow_subcluster
                            if ctx.worker_allow_subcluster is not None
                            else harness.resolve_allow_subcluster(bundle.roles["worker"]))
            note = harness.validation_contract_note(
                role, ctx.validation_contract, effective_allow,
                worker_allow_subcluster=worker_allow)
        spec = {"vendor": self.name, "role": role, "session_id": ctx.session_id,
                "cluster_id": g.cluster_id, "cluster_home": ctx.cluster_home,
                "user_home": ctx.home, "branch": ctx.branch, "cwd": g.own[0],
                "cluster_bin": ctx.cluster_bin,
                # the supervisor's guard inputs, read once here (`harness.GUARD_FLAGS`): the
                # hook's command line and gate 2 both take them from the launch
                "guard": harness.guard_inputs(os.environ),
                "model": model if self.check_model(model) else DEFAULT_MODEL,
                "effort": effort if effort in EFFORTS else "high",
                "system_prompt": bundle.agents[role].prompt + note + ROLE_NOTE,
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
        self._call(holder.start_holder, d, {**spec, "name": name}, prompt, env,
                   cli=codex.CLI, verb=codex.HOLDER_VERB)
        return d.name

    def resume(self, session_id: str, message: str, *, cwd: str, env: Mapping[str, str],
               name: str | None = None, full: harness.Composed | None = None
               ) -> tuple[str | None, str]:
        """A live holder takes the message in its inbox (a turn, or a steer of the running
        one). No live holder: one is started that resumes the thread (`thread/resume`)"""
        d = find_by_conversation(session_id, _home(env))
        launch = None
        if full is not None:
            spec = dict(full.settings)
            d = Path(spec["dir"])
            launch = {**spec, "name": name or spec.get("name")}
        if d is None:
            raise self._failed("resume_refused", f"no codex session directory for {session_id}")
        self._call(holder.deliver, d, message, env, cli=codex.CLI, verb=codex.HOLDER_VERB,
                   launch=launch, conversation=session_id)
        return d.name, ""

    def settings_carried(self, short_id: str, settings_path: str,
                         env: Mapping[str, str]) -> bool:
        return True  # every holder start reads launch.json, which the cluster wrote

    def stop(self, short_id: str, env: Mapping[str, str], wait: float) -> bool:
        d = find_by_short(short_id, _home(env))
        return d is None or holder.stop_holder(d, wait)

    def remove(self, short_id: str, env: Mapping[str, str]) -> bool:
        d = find_by_short(short_id, _home(env))
        return d is None or holder.remove_holder(d)

    def roster(self, env: Mapping[str, str]) -> list[roster.Row]:
        rows = []
        for d in sorted(codex.codex_root(_home(env)).glob("k-*/s-*")):
            row = holder_row(d)
            if row is not None:
                rows.append(row)
        return rows

    def pending_pauses(self, env: Mapping[str, str]
                       ) -> list[tuple[str, str, str, str, str]]:
        out = []
        for d in sorted(codex.codex_root(_home(env)).glob("k-*/s-*")):
            p = pending_pause(d)
            if p is not None:
                sid = str(holder.read_json(d / "launch.json").get("session_id") or "")
                out.append((d.name, sid, p[0], p[1], p[2]))
        return out

    def pause_taken(self, short_id: str, env: Mapping[str, str]) -> None:
        d = find_by_short(short_id, _home(env))
        if d is not None:
            pause_done(d)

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


def catalog_state(env: Mapping[str, str], *, version: str | None = None,
                  cluster_home: Path | None = None) -> str:
    """The user's `models_cache.json` as a session would copy it (`CODEX_HOME` when an
    absolute path, else `~/.codex`): `<n> models`, or why not (including version mismatch
    against the installed CLI and cluster-cached status)"""
    user_home = env.get("HOME") or str(Path.home())
    users = codex.user_codex({"user_home": user_home, "guard": harness.guard_inputs(env)})
    path = users / codex.MODELS_CACHE
    try:
        cache = json.loads(path.read_text())
        raw = cache["models"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        return f"missing: {type(e).__name__} (run `codex` once so it writes its model catalog)"
    if not isinstance(raw, list):
        return "missing: no model (run `codex` once so it writes its model catalog)"
    models = [m for m in raw if isinstance(m, dict)]
    if not models:
        return "missing: no model (run `codex` once so it writes its model catalog)"
    cache_ver = cache.get("client_version") if isinstance(cache, Mapping) else None
    if version and isinstance(cache_ver, str) and cache_ver and cache_ver != version:
        root = codex.codex_root(cluster_home or _home(env))
        cached = codex.cached_catalog(root, users, version, env)
        if cached is not None:
            return f"{len(cached)} models (cached for {version}; user cache is {cache_ver})"
        return (f"{len(models)} models (version mismatch: cache is {cache_ver}, "
                f"cli is {version}; will refresh on start)")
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
