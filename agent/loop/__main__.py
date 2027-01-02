"""``python -m agent.loop`` CLI entry point.

Minimal argparse surface. We intentionally keep this *not* wired into
``cli/argparse_wrapper.py`` for the first pass \u2014 mirrors how
``agent/explore.py`` and ``agent/test.py`` are driven today, keeps
the first PR small, and preserves the top-of-``agent/explore.py`` TODO
about eventually promoting the whole trio into one ``python -m cli``
subcommand surface.
"""

from __future__ import annotations

import argparse
import logging
import os
import pathlib
import sys

from agent.loop.kbapi import DEFAULT_QUERY_TIMEOUT_SECONDS, DEFAULT_SEED_QUERY_TIMEOUT_SECONDS
from agent.loop.loop import ScanConfig
from agent.loop.parallel import DEFAULT_NUM_AGENTS, MAX_NUM_AGENTS, run_parallel_scan
from agent.loop.sarif import write_sarif
from agent.loop.session import (
    DEFAULT_DATAFLOW_CHECK_MAX_NUM_PAIRS,
    DEFAULT_ENQUEUE_BUDGET,
    DEFAULT_KBAPI_QUERY_BUDGET,
    DEFAULT_LLM_TIMEOUT_SECONDS,
    DEFAULT_WALL_CLOCK_SECONDS,
    DEFAULT_ZERO_SINKS_MAX_NUM_HOPS,
)

_DEFAULT_KBAPI_URL = "http://localhost:3000/api"
_DEFAULT_MODEL_FALLBACK = "gpt-5"


def _load_dotenv_if_available() -> None:
    """Best-effort: load the repo-root ``.env`` into ``os.environ``.

    ``override=True``: the ``.env`` is the single source of config
    (same as ``python -m cli``), so a stale shell export of
    ``OPENAI_API_KEY`` must NOT win over it. Importing is wrapped so
    a missing extra never breaks a run that has the key exported.
    """
    try:
        from dotenv import load_dotenv  # pylint: disable=import-outside-toplevel
    except ImportError:
        return
    # Walk up from this file's dir until we hit a ``.env`` or run
    # out of parents. Avoids ``cwd``-sensitivity.
    here = pathlib.Path(__file__).resolve()
    for ancestor in [here, *here.parents]:
        candidate = ancestor.parent / ".env" if ancestor.is_file() else ancestor / ".env"
        if candidate.is_file():
            load_dotenv(dotenv_path=candidate, override=True)
            return


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agent.loop",
        description=(
            "Deterministic LLM<->KB outer loop (OWASP-IL 2026 driver script). "
            "Seeds the work queue from the kb's A-union-B endpoint surface, "
            "spawns one fresh LLM session per popped item, persists a "
            "ScanTrace + ScanDigest counts snapshots on disk."
        ),
    )
    parser.add_argument(
        "--use_kb",
        required=True,
        metavar="kb_filename",
        help=(
            "kb filename as returned by `python -m cli run --create_knowledge_base_from` "
            "(forwarded verbatim to the queryengine as ?kb_location=...)"
        ),
    )
    parser.add_argument(
        "--kbapi-url",
        default=_DEFAULT_KBAPI_URL,
        metavar="URL",
        help=f"queryengine kbapi endpoint (default: {_DEFAULT_KBAPI_URL})",
    )
    parser.add_argument(
        "--model",
        default=None,
        metavar="MODEL",
        help=(
            "chat model of every fresh session : a claude-* name runs on "
            "Claude, any other on OpenAI (default: $OPENAI_MODEL or "
            f"{_DEFAULT_MODEL_FALLBACK!r})"
        ),
    )
    parser.add_argument(
        "--kbapi-query-budget",
        type=_positive_int,
        default=DEFAULT_KBAPI_QUERY_BUDGET,
        metavar="N",
        help=(
            f"max kbapi calls per fresh session (default: "
            f"{DEFAULT_KBAPI_QUERY_BUDGET})"
        ),
    )
    parser.add_argument(
        "--enqueue-budget",
        type=_positive_int,
        default=DEFAULT_ENQUEUE_BUDGET,
        metavar="M",
        help=(
            f"max pair-edge enqueues the LLM may propose per session "
            f"(default: {DEFAULT_ENQUEUE_BUDGET})"
        ),
    )
    parser.add_argument(
        "--wall-clock-per-session-s",
        type=_positive_float,
        default=DEFAULT_WALL_CLOCK_SECONDS,
        metavar="SECONDS",
        help=(
            f"per-session wall-clock bound (default: "
            f"{DEFAULT_WALL_CLOCK_SECONDS:.0f})"
        ),
    )
    parser.add_argument(
        "--llm-timeout-s",
        "--openai-timeout-s",
        type=_positive_float,
        default=DEFAULT_LLM_TIMEOUT_SECONDS,
        metavar="SECONDS",
        help="per-LLM-call timeout, within the per-session wall clock",
    )
    parser.add_argument(
        "--num-agents",
        type=_num_agents,
        default=DEFAULT_NUM_AGENTS,
        metavar="N",
        help=(
            "agents running in parallel, one process each : the endpoints are "
            f"dealt between them ( 1 .. {MAX_NUM_AGENTS}, default: {DEFAULT_NUM_AGENTS} )"
        ),
    )
    parser.add_argument(
        "--max-items",
        type=_positive_int,
        default=None,
        metavar="N",
        help="hard cap on items processed (default: run until queue drains)",
    )
    parser.add_argument(
        "--use-random-endpoints-order",
        action="store_true",
        help=(
            "seed the queue in random order, so every --max-items N run "
            "faces N different endpoints (default: lexicographic order)"
        ),
    )
    parser.add_argument(
        "--endpoints",
        nargs="+",
        default=None,
        metavar="FILE:LINE",
        help=(
            "seed only these endpoints, in this order : the handler's file "
            "( as the kb names it ) and the line it starts on, eg "
            "app/controllers/tiktok/callbacks_controller.rb:4"
        ),
    )
    parser.add_argument(
        "--max-sessions-per-endpoint",
        type=_positive_int,
        default=10,
        metavar="N",
        help=(
            "an `inconclusive` endpoint with untried input x sink dataflow "
            "pairs goes back on the queue, up to N sessions on it (default: 10)"
        ),
    )
    parser.add_argument(
        "--zero-sinks-max-num-hops",
        type=_non_negative_int,
        default=DEFAULT_ZERO_SINKS_MAX_NUM_HOPS,
        metavar="N",
        help=(
            "inter-procedural hops of the 0-sink pre-check : an endpoint with "
            "no tracked sink reachable within N hops is `safe` without an LLM "
            f"session ( 0 = the handler's own body; default: {DEFAULT_ZERO_SINKS_MAX_NUM_HOPS} )"
        ),
    )
    parser.add_argument(
        "--dataflow-check-max-num-pairs",
        type=_non_negative_int,
        default=DEFAULT_DATAFLOW_CHECK_MAX_NUM_PAIRS,
        metavar="N",
        help=(
            "the dataflow pre-check asks every user input x sink pair of an "
            "endpoint with sinks, and settles it without an LLM session when "
            "no pair has a path ( `inconclusive` when a pair times out ) ; an "
            "endpoint with more than N pairs goes to the LLM as is "
            f"( 0 = no dataflow pre-check; default: {DEFAULT_DATAFLOW_CHECK_MAX_NUM_PAIRS} )"
        ),
    )
    parser.add_argument(
        "--query-timeout-s",
        type=_timeout_seconds,
        default=DEFAULT_QUERY_TIMEOUT_SECONDS,
        metavar="SECONDS",
        help=(
            "per-query bound sent to the queryengine, which answers HTTP 504 "
            "past it ( a tool error, never an empty answer; 1 .. 600, "
            f"default: {DEFAULT_QUERY_TIMEOUT_SECONDS} )"
        ),
    )
    parser.add_argument(
        "--seed-query-timeout-s",
        type=_timeout_seconds,
        default=DEFAULT_SEED_QUERY_TIMEOUT_SECONDS,
        metavar="SECONDS",
        help=(
            "bound for the one seed query ( the endpoints collection ), "
            f"1 .. 600 ( default: {DEFAULT_SEED_QUERY_TIMEOUT_SECONDS} )"
        ),
    )
    parser.add_argument(
        "--max-wall-clock-s",
        type=_positive_float,
        default=None,
        metavar="SECONDS",
        help="hard cap on total scan wall clock (default: unbounded)",
    )
    parser.add_argument(
        "--trace-root",
        type=pathlib.Path,
        default=None,
        metavar="DIR",
        help=(
            "where to write the ScanTrace (default: "
            "agent/.scan_traces/<kb-basename>/<timestamp>/), "
            "one agent-<k>/ inside per agent when there are several"
        ),
    )
    parser.add_argument(
        "--save_sarif_to",
        type=pathlib.Path,
        default=None,
        metavar="FILE",
        help=(
            "write every dataflow path of a `suspicious` endpoint to this "
            "SARIF file (default: <trace root>/findings.sarif)"
        ),
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="count",
        default=0,
        help="increase log verbosity (-v = INFO, -vv = DEBUG)",
    )
    return parser


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not an int: {raw}") from exc
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1, got {value}")
    return value


def _num_agents(raw: str) -> int:
    value = _positive_int(raw)
    if value > MAX_NUM_AGENTS:
        raise argparse.ArgumentTypeError(f"must be <= {MAX_NUM_AGENTS}, got {value}")
    return value


def _non_negative_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not an int: {raw}") from exc
    if value < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0, got {value}")
    return value


def _timeout_seconds(raw: str) -> int:
    value = _positive_int(raw)
    if value > 600:
        raise argparse.ArgumentTypeError(f"must be <= 600 ( the queryengine's cap ), got {value}")
    return value


def _positive_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a number: {raw}") from exc
    if value <= 0.0:
        raise argparse.ArgumentTypeError(f"must be > 0, got {value}")
    return value


def _configure_logging(verbosity: int) -> None:
    level = logging.WARNING
    if verbosity == 1:
        level = logging.INFO
    elif verbosity >= 2:
        level = logging.DEBUG
    logging.basicConfig(
        level=level,
        format="[%(asctime)s] [%(levelname)s] [%(name)s]: %(message)s",
        datefmt="%d/%m/%Y ( %H:%M:%S )",
        stream=sys.stdout,
    )


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    _configure_logging(args.verbose)
    _load_dotenv_if_available()

    model = args.model or os.environ.get("OPENAI_MODEL") or _DEFAULT_MODEL_FALLBACK

    config = ScanConfig(
        kb_location=args.use_kb,
        kbapi_url=args.kbapi_url,
        model=model,
        kbapi_query_budget=args.kbapi_query_budget,
        enqueue_budget=args.enqueue_budget,
        wall_clock_per_session_s=args.wall_clock_per_session_s,
        llm_timeout_s=args.llm_timeout_s,
        max_items=args.max_items,
        max_wall_clock_s=args.max_wall_clock_s,
        random_order=args.use_random_endpoints_order,
        endpoints=tuple(args.endpoints) if args.endpoints else None,
        max_sessions_per_endpoint=args.max_sessions_per_endpoint,
        zero_sinks_max_num_hops=args.zero_sinks_max_num_hops,
        dataflow_check_max_num_pairs=args.dataflow_check_max_num_pairs,
        query_timeout_s=args.query_timeout_s,
        seed_query_timeout_s=args.seed_query_timeout_s,
        trace_root=args.trace_root,
    )

    try:
        result = run_parallel_scan(config, args.num_agents)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    sarif_path = args.save_sarif_to or result.trace_root / "findings.sarif"
    num_results = write_sarif(result.findings, sarif_path)

    print("scan complete")
    print(f"  items processed    : {result.items_processed}")
    print(f"  0 sinks ( no LLM ) : {result.zero_sinks}")
    print(f"  no flow ( no LLM ) : {result.no_dataflow}")
    print(f"  checked ( no LLM ) : {result.access_checked}")
    print(f"  queue remaining    : {result.queue_remaining}")
    print(f"  trace root         : {result.trace_root}")
    print(f"  sarif results      : {num_results} ( {sarif_path} )")
    for verdict, count in sorted(result.verdict_counts.items(), key=lambda kv: kv[0].value):
        print(f"  verdict[{verdict.value:<13}]: {count}")
    if result.failed_agents:
        print(f"error: {result.failed_agents} agent(s) failed, their endpoints are missing above", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
