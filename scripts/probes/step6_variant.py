"""Write a variant of a composed settings file for one probe.

    uv run python scripts/probes/step6_variant.py <composed.json> <out.json> '<json patch>'

The patch is merged with `harness.deep_merge` (objects merge, lists concatenate without
duplicates, scalars replace); a top-level key whose patch value is null is removed.
"""

import json
import sys
from pathlib import Path

from cluster import harness


def main() -> None:
    src, out, patch = sys.argv[1], Path(sys.argv[2]), json.loads(sys.argv[3])
    settings = json.loads(Path(src).read_text())
    drop = [k for k, v in patch.items() if v is None]
    settings = harness.deep_merge(settings, {k: v for k, v in patch.items() if v is not None})
    for k in drop:
        settings.pop(k, None)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(settings, indent=2, sort_keys=True) + "\n")
    print(out)


if __name__ == "__main__":
    main()
