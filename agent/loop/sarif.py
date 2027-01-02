"""The findings of a scan, as SARIF 2.1.0.

One result per dataflow path ( user input -> .. -> sink ) of an endpoint
the scan ended up calling ``suspicious``. The model decides which
endpoints those are, and writes the message. The path is never the
model's : it is the knowledge base's reply to ``SelectDataFlowPath``,
location by location, so two scans of the same code are comparable.

Lines only, no SARIF columns : a kb column is an offset from the start
of the file, so it moves with the checkout's line endings ( crlf / lf ).
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import typing


_SCHEMA_URI: typing.Final[str] = "https://json.schemastore.org/sarif-2.1.0.json"
_INFORMATION_URI: typing.Final[str] = "https://github.com/OrenGitHub/dhscanner.runner"

# A step of a path : ( filename, lineStart, lineEnd ).
Step = tuple[str, int, int]


@dataclasses.dataclass(frozen=True)
class Flow:
    """One dataflow path the kb found, from a user input to a sink."""

    sink_kind: str
    sink_name: str
    steps: tuple[Step, ...]


@dataclasses.dataclass(frozen=True)
class Finding:
    endpoint_id: str
    reason: str
    flow: Flow


def to_sarif(findings: typing.Iterable[Finding]) -> dict[str, typing.Any]:
    """Sorted, and each ( endpoint, path ) once : the order the agents
    finished in does not show."""
    unique = {(f.flow.sink_kind, f.flow.steps, f.endpoint_id): f for f in findings}
    ordered = [unique[key] for key in sorted(unique)]
    return {
        "$schema": _SCHEMA_URI,
        "version": "2.1.0",
        "runs": [{
            "tool": {"driver": {
                "name": "dhscanner",
                "informationUri": _INFORMATION_URI,
                "rules": [{"id": kind} for kind in sorted({f.flow.sink_kind for f in ordered})],
            }},
            "results": [_result(f) for f in ordered],
        }],
    }


def write_sarif(findings: typing.Iterable[Finding], path: pathlib.Path) -> int:
    """Write the SARIF file, return its number of results."""
    sarif = to_sarif(findings)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sarif, indent=2) + "\n", encoding="utf-8")
    return len(sarif["runs"][0]["results"])


def _result(finding: Finding) -> dict[str, typing.Any]:
    steps = finding.flow.steps
    return {
        "ruleId": finding.flow.sink_kind,
        "level": "warning",
        "message": {"text": finding.reason},
        "locations": [_location(steps[-1])],
        "codeFlows": [{"threadFlows": [{"locations": [{"location": _location(step)} for step in steps]}]}],
        "properties": {"endpoint": finding.endpoint_id, "sink": finding.flow.sink_name},
    }


def _location(step: Step) -> dict[str, typing.Any]:
    filename, line_start, line_end = step
    return {"physicalLocation": {
        "artifactLocation": {"uri": filename},
        "region": {"startLine": line_start, "endLine": line_end},
    }}
