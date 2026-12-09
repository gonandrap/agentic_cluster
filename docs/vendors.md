# Vendors: the session CLI of an order

The decisions and their reasons are in [decisions/vendor-agnostic.md](decisions/vendor-agnostic.md).
`docs/design.md` stays the source of truth for the contract and the Claude behaviour; this document
specifies what the `vendor` option adds.

## 1. The option

An order names the CLI its sessions run on. Every session of the order (lead, workers, reviewers,
integrators) runs on that vendor. Today only `claude` (Claude Code, the default) can run; `codex`
and `agy` are known names that are refused until their adapters land. Nothing changes for an order
that names no vendor.

| Where | What |
|---|---|
| Order file (`docs/client.md`) | optional key `vendor` |
| `cluster push` | optional flag `--vendor <name>`; default `claude`; part of `args_hash` only when it is not `claude`, so a replay of an older push keeps its hash |
| Refusals at push | `unknown_vendor` (a name this install cannot run; for `codex` and `agy` the detail says "not available yet"); `bad_effort` (an `effort` the vendor does not take); a blank name is `bad_args` |
| `task new --effort`, a session's start | the effort is checked against the order's vendor (`bad_args`, as before) |
| `status`, `status --order`, `report --order`, UI | the order's `vendor`; each session's `vendor` |
| `cluster doctor` | per known vendor: whether this install can run it, its CLI, whether `PATH` has it and where; the `--version` line only for a vendor this install runs (scrubbed environment, 3 s timeout); `--no-vendors` leaves it out (`cluster upgrade`'s polls) |
| Store | schema version 2: `orders.vendor` and `sessions.vendor`, `TEXT NOT NULL DEFAULT 'claude'`; a version-1 store migrates in place |

The contract number stays 1: the flag is optional and its default is today's behaviour.

## 2. The interface

`src/cluster/vendors/__init__.py` holds the `Vendor` interface and the registry;
`src/cluster/vendors/claude.py` is today's behaviour behind it. The core picks the adapter by the
row's vendor (`vendors.of(row)`); teardown paths (stop, remove, untrust, an abandoned row's retry,
cleanup) use `vendors.for_teardown(row)`, which never raises: a row whose vendor this install
cannot run has nothing running here, so that step is skipped and the row still ends.

The interface holds only what the core calls and Claude does now:

| Member | Meaning | Claude |
|---|---|---|
| `name`, `cli` | registry name; the executable | `claude` |
| `efforts`, `check_model(m)` | what `effort` and `model` may be | `harness.EFFORTS`, `sessions.MODEL_NAME` |
| `available(env)`, `version(env)` | CLI on `PATH`; its version line (`doctor`) | `shutil.which`, `claude --version` |
| `compose(bundle, role, ctx)` | the session's settings file, launch flags and environment | `harness.compose` |
| `trust`, `untrust`, `ensure_trusted` | the CLI's trust store, passed as a neutral `trust_store` the adapter resolves (None: the CLI's default) | `trust.py`; the store is `~/.claude.json` |
| `start(name, composed, prompt, cwd, env)` | start a session; its short id | `claude --bg -n ...` |
| `resume(session_id, message, cwd, env, name, full)` | bare resume, or with the full launch set for a session the roster lost | `claude --bg --resume` |
| `settings_carried(short_id, settings_path, env)` | resume guard 2 | the saved `respawnFlags` |
| `stop`, `remove` | end and forget a session by short id | `claude stop`, `claude rm` |
| `roster(env)` | every session the CLI knows, as `roster.Row` | `claude agents --json --all` |
| `classify(text, rc)` | the start-failure error for the CLI's output | `sessions.classify` |

Claude's shapes stay the internal formats: the roster row, the hook payload and exit protocol, the
transcript. The Claude goldens (`tests/golden/launch-*.json`, `settings-*.json`) are unchanged.

## 3. Later phases

- Phase 2, agy: an adapter on agy's own long-lived mode (`agy acp`, or one `--input-format
  stream-json` process per session), with its hook translation and guards.
- Phase 3, Codex: an adapter on `codex app-server` / `codex queue`, with its hook translation and
  guards.
- Each adds to the interface only the members it needs, and registers its name.
