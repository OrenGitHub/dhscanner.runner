"""N agent loops side by side, one process each.

The endpoints are seeded once, here, and dealt round-robin to N agents.
Each agent is a plain :func:`agent.loop.loop.run_scan` on its own share :
its own queue, findings and trace ( ``<trace root>/agent-<k>/`` ), so
nothing is shared and nothing needs a lock. A follow-up an agent
enqueues stays with that agent.
"""

from __future__ import annotations

import concurrent.futures
import dataclasses
import logging
import sys
import typing

from agent.loop.kbapi import KbapiClient
from agent.loop.loop import ScanConfig, ScanResult, require_llm_credentials, run_scan, seed_endpoints
from agent.loop.trace import default_trace_root
from agent.loop.types import Verdict


DEFAULT_NUM_AGENTS: typing.Final[int] = 10

# ProcessPoolExecutor's own cap on Windows.
MAX_NUM_AGENTS: typing.Final[int] = 61

_log = logging.getLogger(__name__)


def run_parallel_scan(config: ScanConfig, num_agents: int = DEFAULT_NUM_AGENTS) -> ScanResult:
    """Seed once, run up to ``num_agents`` loops in parallel, add up their results.

    An agent that crashes does not stop the others : it is logged, and
    counted in ``failed_agents``.
    """
    if num_agents == 1:
        return run_scan(config)

    require_llm_credentials(config.model)
    kbapi = KbapiClient(
        config.kb_location,
        url=config.kbapi_url,
        query_timeout_seconds=config.query_timeout_s,
    )
    trace_root = config.trace_root or default_trace_root(config.kb_location)
    shares = _deal(
        dataclasses.replace(config, trace_root=trace_root, seeded=tuple(seed_endpoints(kbapi, config))),
        num_agents,
    )
    total = ScanResult(
        items_processed=0,
        queue_remaining=0,
        trace_root=trace_root,
        verdict_counts={v: 0 for v in Verdict},
    )
    if not shares:
        return total

    level = logging.getLogger().getEffectiveLevel()
    with concurrent.futures.ProcessPoolExecutor(max_workers=len(shares)) as pool:
        agents = {pool.submit(_run_agent, k, share, level): k for k, share in enumerate(shares)}
        for done in concurrent.futures.as_completed(agents):
            try:
                _add(total, done.result())
            except Exception as exc:  # pylint: disable=broad-exception-caught
                _log.error("agent %d failed : %s", agents[done], exc)
                total.failed_agents += 1
            else:
                _log.info("agent %d done", agents[done])
    return total


def _deal(config: ScanConfig, num_agents: int) -> list[ScanConfig]:
    """One config per agent that has something to do.

    ``max_items`` caps the whole scan, so it is dealt too.
    """
    assert config.seeded is not None and config.trace_root is not None
    shares = []
    for k in range(num_agents):
        seeded = config.seeded[k::num_agents]
        max_items = config.max_items
        if max_items is not None:
            max_items = len(range(k, max_items, num_agents))
        if seeded and max_items != 0:
            shares.append(dataclasses.replace(
                config,
                seeded=seeded,
                max_items=max_items,
                trace_root=config.trace_root / f"agent-{k}",
            ))
    return shares


def _run_agent(k: int, config: ScanConfig, level: int) -> ScanResult:
    """The body of one agent process."""
    logging.basicConfig(
        level=level,
        format=f"[%(asctime)s] [%(levelname)s] [agent {k}] [%(name)s]: %(message)s",
        datefmt="%d/%m/%Y ( %H:%M:%S )",
        stream=sys.stdout,
    )
    return run_scan(config)


def _add(total: ScanResult, result: ScanResult) -> None:
    total.items_processed += result.items_processed
    total.queue_remaining += result.queue_remaining
    total.zero_sinks += result.zero_sinks
    total.no_dataflow += result.no_dataflow
    total.access_checked += result.access_checked
    total.findings += result.findings
    for verdict, count in result.verdict_counts.items():
        total.verdict_counts[verdict] += count
