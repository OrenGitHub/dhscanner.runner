"""The deterministic outer loop (\u00a74.6 ritual).

Main loop body, verbatim from the doc::

    1. endpoint = queue.pop_front()
    2. history  = findings_store.get(endpoint)
    3. bundle (endpoint, history) into slot #3 of the fresh-session seed
    4. fresh LLM session, up to the per-session budget
       ( none when the kb reports 0 reachable sinks: `safe` right away )
    5. parse guardrailed {verdict, reason_for_verdict, enqueue: [...]}
    6. APPEND a new record to findings_store[endpoint]  (never overwrite)
    7. reify enqueues; update ScanDigest; append to ScanTrace

The function :func:`run_scan` ties the queue, findings store, digest,
trace, kbapi client, and session together \u2014 and nothing else. All
the policy decisions (seeding, bucketing, pair-edge semantics,
inconclusive handling) live in the per-step helpers below, one
helper per \u00a74.6 bullet so the file reads top-down the same way
the doc does.
"""

from __future__ import annotations

import dataclasses
import datetime
import logging
import pathlib
import time
import typing

from agent.loop.digest import ScanDigest
from agent.loop.findings import FindingsStore
from agent.loop.kbapi import (
    DEFAULT_QUERY_TIMEOUT_SECONDS,
    DEFAULT_SEED_QUERY_TIMEOUT_SECONDS,
    KbapiClient,
)
from agent.loop.ledger import DataflowLedger
from agent.loop.llm import missing_credentials
from agent.loop.queue import TwoLaneDeque
from agent.loop.sarif import Finding
from agent.loop.seeder import seed_initial_queue, select_endpoints
from agent.loop.session import (
    DEFAULT_ENQUEUE_BUDGET,
    DEFAULT_KBAPI_QUERY_BUDGET,
    DEFAULT_MODEL,
    DEFAULT_LLM_TIMEOUT_SECONDS,
    DEFAULT_DATAFLOW_CHECK_MAX_NUM_PAIRS,
    DEFAULT_WALL_CLOCK_SECONDS,
    DEFAULT_ZERO_SINKS_MAX_NUM_HOPS,
    SessionResult,
    run_access_check,
    run_dataflow_check,
    run_item_session,
    run_zero_sinks_check,
)
from agent.loop.trace import ScanTrace, default_trace_root
from agent.loop.types import (
    EndpointRef,
    HistoryEntry,
    Hint,
    Provenance,
    ProvenanceArrival,
    SessionRecord,
    Verdict,
)


_log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Scan-level knobs. Keep the surface tiny: everything the CLI exposes is
# bundled on :class:`ScanConfig`. Session-level knobs live on
# :mod:`agent.loop.session` so they can be reused by any future caller
# that drives one session at a time (e.g. a REPL for post-mortem replay).
# ---------------------------------------------------------------------------


# pylint: disable=too-many-instance-attributes
@dataclasses.dataclass(frozen=True)
class ScanConfig:
    kb_location: str
    kbapi_url: str = "http://localhost:3000/api"
    model: str = DEFAULT_MODEL
    kbapi_query_budget: int = DEFAULT_KBAPI_QUERY_BUDGET
    enqueue_budget: int = DEFAULT_ENQUEUE_BUDGET
    wall_clock_per_session_s: float = DEFAULT_WALL_CLOCK_SECONDS
    llm_timeout_s: float = DEFAULT_LLM_TIMEOUT_SECONDS
    # Hard caps so even a runaway queue cannot burn forever. Set to
    # ``None`` to disable.
    max_items: typing.Optional[int] = None
    max_wall_clock_s: typing.Optional[float] = None
    # Initial queue order: lexicographic ( comparable runs ) or random.
    random_order: bool = False
    # Seed only these endpoints, in this order ( ``<filename>:<line>`` of
    # the handler ). ``None`` -> the whole seeded surface.
    endpoints: typing.Optional[tuple[str, ...]] = None
    # Already seeded : take these as the initial queue, as is, with no seed
    # query ( one agent's share, agent/loop/parallel.py ).
    seeded: typing.Optional[tuple[EndpointRef, ...]] = None
    # An `inconclusive` endpoint with untried input x sink pairs goes back
    # on the queue, up to this many sessions on it ( agent/loop/ledger.py ).
    max_sessions_per_endpoint: int = 10
    # Inter-procedural hops of the 0-sink pre-check ( no LLM when no
    # tracked sink is reachable within them ). 0 = the handler's own body.
    zero_sinks_max_num_hops: int = DEFAULT_ZERO_SINKS_MAX_NUM_HOPS
    # The dataflow pre-check asks every user input x sink pair itself, and
    # settles the endpoint without an LLM when no pair has a path. An
    # endpoint with more untried pairs than this goes to the LLM as is.
    # 0 = no dataflow pre-check.
    dataflow_check_max_num_pairs: int = DEFAULT_DATAFLOW_CHECK_MAX_NUM_PAIRS
    # Per-query bounds sent to the queryengine ( HTTP 504 past them ).
    query_timeout_s: int = DEFAULT_QUERY_TIMEOUT_SECONDS
    seed_query_timeout_s: int = DEFAULT_SEED_QUERY_TIMEOUT_SECONDS
    # Where the ScanTrace lands. ``None`` -> default under
    # ``agent/.scan_traces/<kb-basename>/<timestamp>/``.
    trace_root: typing.Optional[pathlib.Path] = None


@dataclasses.dataclass
class ScanResult:
    """Everything a caller might want to inspect after the loop ends."""

    items_processed: int
    queue_remaining: int
    trace_root: pathlib.Path
    verdict_counts: dict[Verdict, int]
    # Items settled `safe` with 0 sinks, without an LLM session.
    zero_sinks: int = 0
    # Items settled with no dataflow into their sinks, without an LLM session.
    no_dataflow: int = 0
    # Items settled access checked, without an LLM session.
    access_checked: int = 0
    # The dataflow paths of the endpoints whose last verdict is `suspicious`
    # ( written as SARIF, agent/loop/sarif.py ).
    findings: list[Finding] = dataclasses.field(default_factory=list)
    # Agents that crashed ( agent/loop/parallel.py ) : their items are missing.
    failed_agents: int = 0


# ---------------------------------------------------------------------------
# The public entry point.
# ---------------------------------------------------------------------------


def _retry_forced(
    queue: TwoLaneDeque,
    endpoint: EndpointRef,
    session_result: SessionResult,
    retried: set[str],
) -> None:
    """Re-enqueue a forced inconclusive once ; never a timeout."""
    if session_result.timed_out:
        _log.info("settled %s : wall-clock timeout, not re-enqueued", endpoint.endpoint_id)
    elif endpoint.endpoint_id in retried:
        _log.info("settled %s : forced inconclusive twice", endpoint.endpoint_id)
    else:
        retried.add(endpoint.endpoint_id)
        queue.requeue_back(endpoint)


def require_llm_credentials(model: str) -> None:
    """Refuse to start a scan whose LLM sessions would all fail."""
    missing = missing_credentials(model)
    if missing is not None:
        raise RuntimeError(f"cannot run fresh LLM sessions : {missing}")


def run_scan(config: ScanConfig) -> ScanResult:  # pylint: disable=too-many-locals
    """Drive the three-actor runtime end-to-end on one kb snapshot.

    The function is intentionally boring: every meaningful decision
    is isolated in a helper. The body reads as the \u00a74.6 ritual.
    """
    require_llm_credentials(config.model)

    kbapi = KbapiClient(
        config.kb_location,
        url=config.kbapi_url,
        query_timeout_seconds=config.query_timeout_s,
    )
    queue = TwoLaneDeque()
    findings = FindingsStore()
    digest = ScanDigest()

    trace_root = config.trace_root or default_trace_root(config.kb_location)
    trace = ScanTrace(
        root=trace_root,
        kb_location=config.kb_location,
        kb_pointer={"kb_location": config.kb_location},
    )

    try:
        trace.scan_started()
        _seed(
            queue=queue,
            digest=digest,
            trace=trace,
            seeded=seed_endpoints(kbapi, config),
            random_order=config.random_order,
        )
        return _drive(
            queue=queue,
            findings=findings,
            digest=digest,
            trace=trace,
            kbapi=kbapi,
            config=config,
        )
    finally:
        trace.close()


# ---------------------------------------------------------------------------
# Step 0 \u2014 seed the initial queue (\u00a72.2).
# ---------------------------------------------------------------------------


def seed_endpoints(kbapi: KbapiClient, config: ScanConfig) -> list[EndpointRef]:
    """The initial queue, in order : given as is, or from the seed query."""
    if config.seeded is not None:
        return list(config.seeded)
    seeded = seed_initial_queue(
        kbapi,
        random_order=config.random_order,
        timeout_seconds=config.seed_query_timeout_s,
    )
    if config.endpoints is not None:
        seeded = select_endpoints(seeded, config.endpoints)
    return seeded


def _seed(
    *,
    queue: TwoLaneDeque,
    digest: ScanDigest,
    trace: ScanTrace,
    seeded: list[EndpointRef],
    random_order: bool,
) -> None:
    # ``findings`` is intentionally absent here: seed-time entries live
    # on the queue + digest only; the per-endpoint history is populated
    # by the first fresh session on each endpoint (\u00a74.6 ritual).
    for ref in seeded:
        queue.push_back(ref)
    digest.bootstrap_from_seed(seeded)
    trace.queue_seeded(queue.snapshot_ids(), random_order=random_order)
    _log.info("seeded %d endpoints (A U B surface)", len(seeded))


# ---------------------------------------------------------------------------
# Step 1\u20137 \u2014 pop / bundle / fresh session / persist / reify enqueues.
# ---------------------------------------------------------------------------


def _drive(  # pylint: disable=too-many-arguments,too-many-locals,too-many-branches,too-many-positional-arguments
    *,
    queue: TwoLaneDeque,
    findings: FindingsStore,
    digest: ScanDigest,
    trace: ScanTrace,
    kbapi: KbapiClient,
    config: ScanConfig,
) -> ScanResult:
    started = time.monotonic()
    item_id = 0
    # endpoints already re-enqueued once after a forced inconclusive
    retried: set[str] = set()
    # items settled by a pre-check, without an LLM session
    prechecked = {"zero_sinks": 0, "no_dataflow": 0, "access_checked": 0}
    verdict_counts: dict[Verdict, int] = {v: 0 for v in Verdict}
    # by endpoint id : a later verdict on the same endpoint replaces it
    suspicious: dict[str, list[Finding]] = {}

    while True:
        if config.max_items is not None and item_id >= config.max_items:
            _log.info("hit --max-items=%d; stopping", config.max_items)
            break
        if (
            config.max_wall_clock_s is not None
            and (time.monotonic() - started) >= config.max_wall_clock_s
        ):
            _log.info(
                "hit --max-wall-clock-s=%.1f; stopping",
                config.max_wall_clock_s,
            )
            break

        endpoint = queue.pop_front()
        if endpoint is None:
            _log.info("queue drained after %d items; stopping", item_id)
            break

        item_id += 1
        trace.item_popped(item_id, endpoint)
        snapshot = digest.snapshot()
        trace.digest_snapshot(item_id, snapshot)

        history = findings.get(endpoint)
        ledger = findings.ledger(endpoint)
        hook = _TraceHook(trace, item_id)
        session_result = None
        if not ledger.has_sinks():
            # a re-popped endpoint has its sinks in the ledger already
            session_result = run_zero_sinks_check(
                endpoint=endpoint,
                kbapi_client=kbapi,
                trace_hook=hook,
                ledger=ledger,
                max_num_hops=config.zero_sinks_max_num_hops,
            )
            if (
                session_result is None
                and not history
                and ledger.has_sinks()
                and config.dataflow_check_max_num_pairs > 0
            ):
                # sinks, and a first visit : a stored-input reader or a
                # pair-edge target comes with history the pairs do not cover
                session_result = run_dataflow_check(
                    endpoint=endpoint,
                    kbapi_client=kbapi,
                    ledger=ledger,
                    trace_hook=hook,
                    max_num_pairs=config.dataflow_check_max_num_pairs,
                ) or run_access_check(
                    endpoint=endpoint,
                    kbapi_client=kbapi,
                    ledger=ledger,
                    trace_hook=hook,
                )
        if session_result is None:
            session_result = run_item_session(
                endpoint=endpoint,
                history=history,
                digest_snapshot=snapshot,
                kbapi_client=kbapi,
                model=config.model,
                kbapi_query_budget=config.kbapi_query_budget,
                enqueue_budget=config.enqueue_budget,
                wall_clock_seconds=config.wall_clock_per_session_s,
                llm_timeout_seconds=config.llm_timeout_s,
                trace_hook=hook,
                ledger=ledger,
            )
            trace.llm_verdict(item_id, session_result.response)
        else:
            prechecked[_trace_precheck_verdict(trace, item_id, session_result)] += 1
        record = _record_from_session(item_id, session_result)
        findings.append_session(endpoint, record)
        verdict_counts[session_result.response.verdict] += 1
        _log.info(
            "%s %s : %s",
            session_result.response.verdict.value, endpoint.endpoint_id,
            session_result.response.reason_for_verdict,
        )
        suspicious[endpoint.endpoint_id] = _findings_of(endpoint, session_result, ledger)

        _reify_enqueues(
            queue=queue,
            findings=findings,
            trace=trace,
            item_id=item_id,
            parent=endpoint,
            session_result=session_result,
        )

        digest.record_item(session_result.response, session_result.kb_responses)
        trace.item_completed(item_id, endpoint, record)

        # Forced inconclusive => re-enqueue at the back per \u00a72.4, once :
        # a timeout is settled as is ( a retry runs the same slow queries ),
        # any other forced inconclusive ( an invalid reply, a failed call )
        # gets one more session. ``requeue_back`` bypasses the pair-edge
        # dedup set; without it a pop-and-retry would be silently
        # swallowed as a duplicate.
        if session_result.forced_inconclusive:
            _retry_forced(queue, endpoint, session_result, retried)
        elif _search_goes_on(session_result, ledger, len(findings.get(endpoint)), config):
            # The model could not settle it, and pairs are left : another
            # session picks up where this one stopped ( the ledger ).
            _log.info(
                "requeue %s : %d untried dataflow pairs",
                endpoint.endpoint_id, len(ledger.untried_pairs()),
            )
            queue.requeue_back(endpoint)

    trace.scan_completed(
        items_processed=item_id,
        queue_remaining=len(queue),
    )
    return ScanResult(
        items_processed=item_id,
        queue_remaining=len(queue),
        trace_root=trace.root,
        verdict_counts=verdict_counts,
        zero_sinks=prechecked["zero_sinks"],
        no_dataflow=prechecked["no_dataflow"],
        access_checked=prechecked["access_checked"],
        findings=[finding for found in suspicious.values() for finding in found],
    )


def _findings_of(endpoint: EndpointRef, result: SessionResult, ledger: DataflowLedger) -> list[Finding]:
    """One finding per dataflow path of a ``suspicious`` endpoint."""
    if result.response.verdict is not Verdict.SUSPICIOUS:
        return []
    flows = ledger.found_flows()
    if not flows:
        _log.warning("%s is suspicious, with no dataflow path : not in the SARIF", endpoint.endpoint_id)
    return [
        Finding(endpoint_id=endpoint.endpoint_id, reason=result.response.reason_for_verdict, flow=flow)
        for flow in flows
    ]


def _trace_precheck_verdict(trace: ScanTrace, item_id: int, result: SessionResult) -> str:
    """Trace the verdict of a pre-check ( no LLM session ), and name the pre-check."""
    if result.no_dataflow:
        trace.no_dataflow_verdict(item_id, result.response)
        return "no_dataflow"
    if result.access_checked:
        trace.access_checked_verdict(item_id, result.response)
        return "access_checked"
    trace.zero_sinks_verdict(item_id, result.response)
    return "zero_sinks"


def _search_goes_on(
    result: SessionResult,
    ledger: DataflowLedger,
    sessions_so_far: int,
    config: ScanConfig,
) -> bool:
    return (
        result.response.verdict is Verdict.INCONCLUSIVE
        and not result.zero_sinks
        and not result.no_dataflow
        and not result.access_checked
        and bool(ledger.untried_pairs())
        and sessions_so_far < config.max_sessions_per_endpoint
    )


# ---------------------------------------------------------------------------
# Enqueue reification (\u00a74.7: provenance on H2, not H1; H1 is not
# re-enqueued).
# ---------------------------------------------------------------------------


def _reify_enqueues(  # pylint: disable=too-many-arguments
    *,
    queue: TwoLaneDeque,
    findings: FindingsStore,
    trace: ScanTrace,
    item_id: int,
    parent: EndpointRef,
    session_result: SessionResult,
) -> None:
    """Apply each LlmResponse.enqueue proposal.

    Three outcomes are possible per proposal:

    * **Accepted** \u2014 the H2 is new to the queue. Push on the hinted
      lane; write a :class:`ProvenanceArrival` stub into H2's history
      so H2's eventual fresh session sees where it came from.
    * **Deduplicated** \u2014 the H2 was already queued or already
      processed earlier. Record the arrival (another H1 pointed at
      the same H2, that is itself a signal) but do not re-enqueue.
    * **Rejected** \u2014 the proposal is beyond the per-session enqueue
      budget. Logged in the trace with ``accepted=false``.
    """
    accepted = 0
    for proposal in session_result.response.enqueue:
        if accepted >= _enqueue_budget_for(session_result):
            trace.enqueue(item_id, proposal, accepted=False)
            continue
        child = proposal.item
        # Attach the parent's endpoint id automatically if the LLM
        # didn't bother to carry it explicitly \u2014 the outer loop
        # knows the parent, so we don't force the model to.
        if proposal.provenance is None:
            # No provenance means this isn't actually a pair-edge; we
            # still accept the enqueue so the loop stays general.
            synthesized_provenance = None
        elif not proposal.provenance.parent:
            synthesized_provenance = proposal.provenance.model_copy(
                update={"parent": parent.endpoint_id},
            )
        else:
            synthesized_provenance = proposal.provenance

        was_new = queue.push(child, proposal.hint)
        trace.enqueue(item_id, proposal, accepted=True)
        accepted += 1

        if (
            not was_new
            and proposal.hint is Hint.FRONT
            and synthesized_provenance is not None
            and not _arrived_before(findings.get(child), synthesized_provenance)
        ):
            # a known target with NEW evidence ( eg a stored input ) :
            # look at it again, first ( once per parent + mechanism )
            queue.promote_front(child)

        if synthesized_provenance is not None:
            arrival = ProvenanceArrival(
                recorded_at=_now_iso(),
                provenance=synthesized_provenance,
                announced_by_session=item_id,
                hint_used=proposal.hint,
                cause=proposal.cause,
            )
            findings.append_provenance(child, arrival)
            _log.debug(
                "pair-edge: %s -> %s via %s (new=%s)",
                parent.endpoint_id,
                child.endpoint_id,
                synthesized_provenance.mechanism,
                was_new,
            )


def _arrived_before(history: list[HistoryEntry], provenance: Provenance) -> bool:
    return any(
        isinstance(entry, ProvenanceArrival) and entry.provenance == provenance
        for entry in history
    )


def _enqueue_budget_for(_session_result: SessionResult) -> int:
    """Future hook for a dynamic enqueue budget. For now, use the
    static session default; the session-level budget already lives
    on the OpenAI-side system prompt."""
    return DEFAULT_ENQUEUE_BUDGET


# ---------------------------------------------------------------------------
# tiny helpers
# ---------------------------------------------------------------------------


class _TraceHook:
    """Adapter between :mod:`agent.loop.session`'s hook protocol and
    the full :class:`ScanTrace` writer. Keeps the session module
    unaware of the trace's event vocabulary."""

    def __init__(self, trace: ScanTrace, item_id: int) -> None:
        self._trace = trace
        self._item_id = item_id

    def llm_round(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        round_index: int,
        *,
        content: str,
        finish_reason: typing.Optional[str],
        tool_calls: list[dict[str, typing.Any]],
        usage: dict[str, int],
    ) -> None:
        self._trace.llm_round(
            self._item_id,
            round_index,
            content=content,
            finish_reason=finish_reason,
            tool_calls=tool_calls,
            usage=usage,
        )

    def kbapi_call(self, call_index: int, query: dict[str, typing.Any]) -> None:
        self._trace.kbapi_call(self._item_id, call_index, query)

    def kbapi_reply(self, call_index: int, reply: dict[str, typing.Any]) -> None:
        self._trace.kbapi_reply(self._item_id, call_index, reply)


def _record_from_session(item_id: int, result: SessionResult) -> SessionRecord:
    return SessionRecord(
        session_id=item_id,
        popped_at=_now_iso(),
        verdict=result.response.verdict,
        reason_for_verdict=result.response.reason_for_verdict,
        kb_queries=result.kb_queries,
        kb_responses=result.kb_responses,
        enqueued_out=list(result.response.enqueue),
        kb_query_budget_used=result.kb_query_budget_used,
        wall_clock_seconds=result.wall_clock_seconds,
        forced_inconclusive=result.forced_inconclusive,
    )


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()
