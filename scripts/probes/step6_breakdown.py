"""What fills a session's first API call, from its transcript (CLI 2.1.337 records the request).

    uv run python scripts/probes/step6_breakdown.py <transcript.jsonl> [measured_first_call_reads]

Sources in the transcript: the first `api-request-shape` (system blocks and tool definitions as
sent) and the `attachment` entries written before the first `api-request` (what the first user
message carries: CLAUDE.md, agent and skill listings, deferred tool names, environment...).
Sizes are characters of the JSON as sent; with the measured reads of the first call the script
also prints an estimate in tokens, each part scaled by its share of the characters. Prints
names and sizes only, never content.
"""

import json
import sys


def main() -> None:
    parts: list[tuple[str, int]] = []
    shape_seen = request_seen = False
    for line in open(sys.argv[1]):
        e = json.loads(line)
        t = e.get("type")
        if t == "api-request-shape" and not shape_seen:
            shape_seen = True
            for i, block in enumerate(e["shape"].get("system", [])):
                text = block.get("text", "")
                parts.append((f"system[{i}] {text[:40]!r}", len(text)))
            for tool in e["shape"].get("tools", []):
                parts.append((f"tool {tool.get('name')}", len(json.dumps(tool))))
        elif t == "api-request":
            request_seen = True
        elif t == "attachment" and not request_seen:
            a = e.get("attachment", {})
            rendered = e.get("rendered") or []
            size = sum(len(r.get("content", "")) if isinstance(r.get("content"), str)
                       else len(json.dumps(r.get("content"))) for r in rendered)
            kind = a.get("type")
            if kind == "instructions":
                kind += " " + ",".join(f"{f.get('type')}:{f.get('path', '').rsplit('/', 1)[-1]}"
                                       for f in a.get("files", []))
            if kind == "agent_listing_delta":
                kind += f" ({len(a.get('addedTypes', []))} agents)"
            if kind == "deferred_tools_delta":
                kind += f" ({len(a.get('addedNames', []))} names)"
            parts.append((f"attachment {kind}", size))
        elif t == "user" and not request_seen:
            content = e.get("message", {}).get("content")
            parts.append(("user prompt", len(content if isinstance(content, str)
                                             else json.dumps(content))))
    total = sum(n for _, n in parts) or 1
    measured = int(sys.argv[2]) if len(sys.argv) > 2 else None
    for name, n in sorted(parts, key=lambda p: -p[1]):
        est = f"  ~{round(n / total * measured):>6} tok" if measured else ""
        print(f"{n:>7} chars{est}  {name}")
    print(f"{total:>7} chars total" + (f", measured {measured} tokens" if measured else ""))


if __name__ == "__main__":
    main()
