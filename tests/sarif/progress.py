"""Print how far a running agent loop is, once a minute : numbers only,
no endpoint names, so it is fine in a public CI log.

    python tests/sarif/progress.py <trace root> [--once]

Stdlib only.
"""

from __future__ import annotations

import collections
import json
import pathlib
import sys
import time


def progress(trace_root: str) -> str:
    counts: collections.Counter[str] = collections.Counter()
    for trace in pathlib.Path(trace_root).rglob("trace.jsonl"):
        for line in trace.read_text(encoding="utf-8").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue  # being written right now
            name = event["event"]
            if name.endswith("_verdict"):
                counts["settled"] += 1
                counts["llm"] += name == "llm_verdict"
                counts["suspicious"] += event["verdict"] == "suspicious"
            elif name == "llm_round":
                usage = event.get("usage") or {}
                counts["in"] += usage.get("prompt_tokens") or 0
                counts["out"] += usage.get("completion_tokens") or 0
    return (
        f"settled={counts['settled']} by_llm={counts['llm']} suspicious={counts['suspicious']} "
        f"tokens_in={counts['in']} tokens_out={counts['out']}"
    )


def main() -> None:
    while True:
        print(time.strftime("%H:%M:%S"), progress(sys.argv[1]), flush=True)
        if "--once" in sys.argv:
            return
        time.sleep(60)


if __name__ == "__main__":
    main()
