"""Per-turn API calls and tokens from one session transcript (design 3.4 "Usage").

    uv run python scripts/probes/step6_usage.py <transcript.jsonl>

A turn starts at a `user` entry that is not only tool results (the prompt, a
`<task-notification>`, a resumed message). An API call is a distinct assistant `message.id`;
its usage is taken from the last entry carrying that id; entries with model `<synthetic>` are
skipped. Reads = input + cache_read +
cache_write. Prints one line per call and a total per turn; nothing of the content.
"""

import json
import sys


def is_turn_start(entry: dict) -> bool:
    if entry.get("type") != "user" or entry.get("isMeta"):
        return False
    content = entry.get("message", {}).get("content")
    if isinstance(content, str):
        return True
    return any(isinstance(b, dict) and b.get("type") != "tool_result" for b in content or [])


def label(entry: dict) -> str:
    content = entry.get("message", {}).get("content")
    text = content if isinstance(content, str) else " ".join(
        b.get("text", "") for b in content if isinstance(b, dict))
    for tag in ("<task-notification>", "<system-reminder>"):
        if text.lstrip().startswith(tag):
            return tag
    return "prompt"


def main() -> None:
    turns: list[dict] = []
    for line in open(sys.argv[1]):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if is_turn_start(e):
            turns.append({"start": e.get("timestamp"), "kind": label(e), "calls": {}})
        elif e.get("type") == "assistant" and turns:
            msg = e.get("message", {})
            mid, usage = msg.get("id"), msg.get("usage")
            # `<synthetic>` entries close an interrupted call; they are not API calls
            if mid and usage and msg.get("model") != "<synthetic>":
                turns[-1]["calls"][mid] = (usage, msg.get("model"))
    for i, t in enumerate(turns):
        print(f"turn {i} {t['kind']} {t['start']} calls={len(t['calls'])}")
        tot = [0, 0, 0, 0]
        for n, (u, model) in enumerate(t["calls"].values()):
            vals = [u.get("input_tokens", 0), u.get("cache_read_input_tokens", 0),
                    u.get("cache_creation_input_tokens", 0), u.get("output_tokens", 0)]
            tot = [a + b for a, b in zip(tot, vals, strict=True)]
            print(f"  call {n + 1} {model} input={vals[0]} cache_read={vals[1]} "
                  f"cache_write={vals[2]} output={vals[3]} reads={sum(vals[:3])}")
        print(f"  total input={tot[0]} cache_read={tot[1]} cache_write={tot[2]} "
              f"output={tot[3]} reads={sum(tot[:3])}")


if __name__ == "__main__":
    main()
