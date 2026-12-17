# cluster hook protocol 1
"""Estimated dollars from token counts per model (design 2.5 "Estimated dollars")

The table is `prices.toml` next to this module (multi-vendor first-party API list prices, dated,
with sources). When `$CLUSTER_HOME/prices.toml` exists, it replaces the shipped table as a whole
by default, or overlays individual `[models.*]` entries on top of the shipped table when
`[meta] merge = true`. A price is USD per million tokens per token class: `input` (uncached),
`output`, `cache_read`, and optional `cache_write_5m`, `cache_write_1h` (defaulting to `0.0` when
omitted for vendors without separate cache-write fees).

`estimate(by_model)` is null, never a guess, when a model is not in the table, or when cache
writes were counted without their 5m/1h split (their price is not known). A model id is looked
up as written, then without a trailing date (`-20251001`) or bracketed suffix (`[1m]`).
Everything here is an estimate at list prices: usage under a plan is not billed this way.
"""

import math
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import home

FILE = "prices.toml"
SHIPPED = Path(__file__).with_name(FILE)
CLASSES = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")
REQUIRED_CLASSES = ("input", "output", "cache_read")
_SUFFIX = re.compile(r"(\[[^\]]*\])$|(-\d{8})$")


@dataclass(frozen=True)
class Table:
    models: dict[str, dict[str, float]] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    #: Where the table came from (the shipped file or `$CLUSTER_HOME/prices.toml`), or why
    #: none could be read
    source: str = ""

    def price(self, model: str) -> dict[str, float] | None:
        name = model
        for _ in range(3):
            if name in self.models:
                return self.models[name]
            stripped = _SUFFIX.sub("", name)
            if stripped == name:
                return None
            name = stripped
        return None

    def describe(self) -> dict[str, Any]:
        """What a reader of an estimate needs: the table's date, source and note"""
        out: dict[str, Any] = {"as_of": self.meta.get("as_of"), "source": self.meta.get("source"),
                               "note": self.meta.get("note"), "file": self.source}
        if isinstance(self.meta.get("sources"), dict):
            out["sources"] = self.meta["sources"]
        return out


def _valid_price(v: Any) -> bool:
    return (isinstance(v, int | float) and not isinstance(v, bool)
            and math.isfinite(v) and v >= 0)


def parse(raw: dict[str, Any], source: str = "") -> Table:
    models: dict[str, dict[str, float]] = {}
    raw_models = raw.get("models")
    for name, row in (raw_models.items() if isinstance(raw_models, dict) else ()):
        if not isinstance(row, dict):
            continue
        parsed: dict[str, float] = {}
        ok = True
        for k in CLASSES:
            if k in row and row[k] is not None:
                v = row[k]
                if not _valid_price(v):
                    ok = False
                    break
                parsed[k] = float(v)
            elif k in REQUIRED_CLASSES:
                ok = False
                break
            else:
                parsed[k] = 0.0
        if ok:
            models[str(name)] = parsed
    meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
    return Table(models, dict(meta or {}), source)


def _read(path: Path) -> tuple[dict[str, Any] | None, str]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8")), str(path)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        return None, f"{path}: unreadable ({exc})"


def load(base: Path | None = None) -> Table:
    """The price table: `$CLUSTER_HOME/prices.toml` if present (replacing the shipped table by
    default, or overlaying individual `[models.*]` entries on top of it when `[meta] merge = true`),
    else the shipped one. A file that cannot be read gives an empty table (every estimate null),
    never an error"""
    override = (base or home.cluster_home()) / FILE
    if not override.exists():
        raw, source = _read(SHIPPED)
        return Table({}, {}, source) if raw is None else parse(raw, source)
    raw, source = _read(override)
    if raw is None:
        return Table({}, {}, source)
    user = parse(raw, source)
    if user.meta.get("merge") is not True:
        return user
    shipped_raw, shipped_source = _read(SHIPPED)
    if shipped_raw is None:
        return Table({}, {}, shipped_source)
    shipped = parse(shipped_raw, shipped_source)
    models = {**shipped.models, **user.models}
    meta = {**shipped.meta, **user.meta}
    return Table(models, meta, f"{override} (merged over {SHIPPED})")


def model_cost(counts: dict[str, Any], price: dict[str, float]) -> float | None:
    """USD of one model's counts; null when cache writes lack their lifetime split"""
    write = float(counts.get("cache_write") or 0)
    unsplit = float(counts.get("cache_write_unsplit") or 0)
    w5, w1 = counts.get("cache_write_5m"), counts.get("cache_write_1h")
    if unsplit > 0 or (write > 0 and (w5 is None or w1 is None)):
        return None
    total = (float(counts.get("input") or 0) * price["input"]
             + float(counts.get("output") or 0) * price["output"]
             + float(counts.get("cache_read") or 0) * price["cache_read"]
             + float(w5 or 0) * price["cache_write_5m"]
             + float(w1 or 0) * price["cache_write_1h"])
    return total / 1_000_000


def estimate(by_model: dict[str, dict[str, Any]] | None, table: Table) -> float | None:
    """USD of counts per model at the table's list prices (rounded to cents/100); null when
    `by_model` is null or a model or a split is unknown"""
    if by_model is None:
        return None
    total = 0.0
    for model, counts in by_model.items():
        if not any(int(counts.get(k) or 0) for k in ("input", "output", "cache_read",
                                                       "cache_write")):
            continue
        price = table.price(model)
        if price is None:
            return None
        cost = model_cost(counts, price)
        if cost is None:
            return None
        total += cost
    return round(total, 4)


def unpriced(by_model: dict[str, dict[str, Any]] | None, table: Table) -> list[str]:
    """The models of `by_model` the table has no price for (why an estimate is null)"""
    return sorted(m for m, c in (by_model or {}).items()
                  if table.price(m) is None and any(int(c.get(k) or 0) for k in (
                      "input", "output", "cache_read", "cache_write")))


def add(a: float | None, b: float | None) -> float | None:
    """A sum of estimates: null when either is"""
    return None if a is None or b is None else round(a + b, 4)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
