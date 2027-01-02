"""Assert that a scan's SARIF holds every result of an expected SARIF.

    python tests/sarif/assert_contains.py <expected.sarif> <actual.sarif>

A result is its rule id and its whole dataflow path, step by step ( file,
first line, last line ). The message is the model's wording, so it is not
compared. Results the scan found on top of the expected ones are fine.
Stdlib only.
"""

from __future__ import annotations

import json
import pathlib
import sys
import typing

Step = tuple[str, int, int]
Result = tuple[str, tuple[Step, ...]]


def results(path: str) -> list[Result]:
    sarif = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    return [
        (result["ruleId"], tuple(step(s["location"]) for s in thread_flow["locations"]))
        for run in sarif["runs"]
        for result in run["results"]
        for code_flow in result["codeFlows"]
        for thread_flow in code_flow["threadFlows"]
    ]


def step(location: dict[str, typing.Any]) -> Step:
    physical = location["physicalLocation"]
    region = physical["region"]
    return (physical["artifactLocation"]["uri"], region["startLine"], region["endLine"])


def show(result: Result) -> str:
    rule, steps = result
    return "\n".join([f"  {rule}"] + [f"    {name}:{start}-{end}" for name, start, end in steps])


def main(expected_path: str, actual_path: str) -> int:
    expected, actual = results(expected_path), results(actual_path)
    if not expected:
        print(f"FAIL: {expected_path} has no results, nothing to compare")
        return 1
    missing = [e for e in expected if e not in actual]
    for result in expected:
        print(("MISS" if result in missing else "OK  ") + show(result))
    for rule, steps in missing:
        # same input and sink, another way between them : a different failure
        ends = [a for a in actual if a[0] == rule and (a[1][0], a[1][-1]) == (steps[0], steps[-1])]
        for other in ends:
            print("same input and sink, by another path :\n" + show(other))
    print(f"expected={len(expected)} missing={len(missing)} actual={len(actual)}")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
