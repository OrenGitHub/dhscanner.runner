"""Fresh LLM session for one popped queue item (\u00a72.3 + \u00a72.4).

Discipline:

* **One session per item.** Spawned by the outer loop every time a
  new item is popped. No context carries across sessions \u2014 that
  invariant is enforced here by never caching an :class:`openai.OpenAI`
  conversation across calls to :func:`run_item_session`.
* **LLM has no queue visibility** (\u00a72.3). The system+user prompts
  bundle exactly four slots: static system prompt, KB pointer,
  the popped item + its findings history, the frozen digest snapshot.
* **Hard budgets:** at most ``kbapi_query_budget`` kbapi queries per
  session + a wall-clock bound (\u00a72.4). Hitting either returns a
  synthetic ``inconclusive`` so the outer loop can re-enqueue the
  item at the back.
* **Guardrailed output.** The model's reply is parsed through the
  :class:`LlmResponse` Pydantic model with ``extra='forbid'``;
  anything else collapses to ``inconclusive``.

The ping-pong exchange with the KB (one of the SHIPPED artefacts per
\u00a74 point 3) is captured by invoking an optional :class:`Trace`
hook per kbapi call/reply, so the outer loop can keep the trace writer
as the single source of persistence truth.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import logging
import os
import time
import typing

import pydantic

from agent.loop.kbapi import KbapiClient, KbapiError
from agent.loop.ledger import DataflowLedger, LocationKey, first_location, location_key
from agent.loop.types import (
    EndpointBucket,
    EndpointRef,
    HistoryEntry,
    LlmResponse,
    ScanDigestSnapshot,
    Verdict,
)


_log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Defaults (configurable through the CLI). Values picked to match the doc
# literally: \u00a72.4 names \"\u2264 5 kbapi queries\" + \"wall-clock bound\"
# + \"0..M enqueues per session, M ~5-10\".
# ---------------------------------------------------------------------------


DEFAULT_MODEL: typing.Final[str] = "gpt-5"
DEFAULT_KBAPI_QUERY_BUDGET: typing.Final[int] = 5
DEFAULT_WALL_CLOCK_SECONDS: typing.Final[float] = 180.0
DEFAULT_OPENAI_TIMEOUT_SECONDS: typing.Final[float] = 60.0
DEFAULT_ENQUEUE_BUDGET: typing.Final[int] = 10
# How many history records to show the LLM in the user prompt. Older
# records are summarised to keep the prompt bounded; the full
# transcript always lives in the ScanTrace on disk.
_MAX_HISTORY_SHOWN: typing.Final[int] = 10


# ---------------------------------------------------------------------------
# Static system prompt. Owns the \"one job per session\" contract.
# ---------------------------------------------------------------------------


SYSTEM_PROMPT: typing.Final[str] = """\
You are a security analyst session inside the dhscanner outer loop. One
endpoint is on your desk right now. Your single job is to decide, with
evidence, whether this endpoint is `safe`, `suspicious`, `defer`, or
`inconclusive`, and (if relevant) to propose cross-endpoint pair-edges
to enqueue for later sessions.

Division of labor:

* The knowledge base knows the code. You query it through the
  `kbapi_query` tool. Each call reports *structural evidence*
  (locations, FQNs, sink kinds, constness, dataflow paths) \u2014 you
  interpret that evidence into verdicts.
* The outer loop knows the plan. It owns the queue, the per-endpoint
  findings history (shown in your user prompt), and the ScanDigest
  counts snapshot (also shown). You never see the queue itself.
* You do the judgment. One item, this session.

Hard constraints:

* You may invoke `kbapi_query` at most {kbapi_budget} times this
  session. Spend them on evidence that bears on this specific
  endpoint's verdict.
* You have a wall-clock bound. Prioritise cheap structural queries
  before expensive dataflow queries.
* Your final reply MUST be a JSON object matching the required schema
  exactly (`verdict`, `reason_for_verdict`, `enqueue`). Do not add
  prose outside that schema.
* You may propose up to {enqueue_budget} pair-edge enqueues. Each
  must point at an in-codebase handler you have reason to believe is
  reachable from THIS endpoint (e.g. its response URL resolves to
  another handler). Attach the parent's endpoint id and the
  mechanism (e.g. `url_signing`, `oauth_state`, `jwt_capability`,
  `email_token`). Pair-edges go to the front of the queue by default.
* Narrating the counts snapshot in `reason_for_verdict` is encouraged
  (base rates, anomalies) \u2014 but you cannot mutate it.
* A sink reached by user input is not a finding yet: check whether the
  input is checked before it (`SelectSanitizers` on the sink call and
  the user input). A `TopLevelIfThenElse` match means an `if` whose
  condition takes the user input holds the sink in one part \u2014 judge
  from the condition's fqn, the `userInputFlow` steps and the calls in
  the OTHER part (eg an error response) whether the check really
  restricts the input (eg exact host match vs prefix match), and cite
  the condition and the other part's calls in `reason_for_verdict`.
* A `DBWriteDataFlowPath` means user input is STORED in each of its
  `dbColumns` ( a model and a column ; several when the written model is
  itself a value, eg an importer that writes many models through one call ) :
  the danger is in the endpoints that read it back ( stored, or second
  order, input ). Find them BEFORE your verdict, even when another sink
  already looks suspicious : ask `SelectStoredInputReaders` with the
  path's `dbColumns` as reported ; each match is an endpoint that reads
  one of them back into a sink ( `dbRead` -> `sink` ). Enqueue each
  matched endpoint : hint `front`, provenance mechanism `stored_input`,
  and a `cause` that names the model and column, the writing endpoint,
  the `dbRead` and the `sink` locations as JSON ( the reader's session
  then checks `SelectDataFlowPath` from the `dbRead` to the `sink` ).
  `SelectDBReads` asks the same of one endpoint you already suspect.
* A `CommandExecution` sink runs a shell command ( php `exec` /
  `proc_open` / laravel `Process::run`, go `exec.Command` ; a command a
  helper sends over ssh ends in one too ). The path reaches the command
  text itself : it is injection unless every user value in it is quoted
  for the shell ( `escapeshellarg` ) or checked against an allowlist /
  a strict pattern before it is joined in ( `SelectSanitizers` on the
  sink and the user input ).
* A `DBRead` sink is a database read ( an ORM get / find ). Reached by
  user input, the input is the KEY the record is selected by : the
  danger is missing authorization ( IDOR ), not injection. In a
  `pre_auth` endpoint, or one whose auth does not cover that record, a
  caller picks which record is read : unless a check of the caller
  against the record ( owner, membership, visibility ) sits between the
  read and the response ( `SelectSanitizers` on the read and the user
  input ), it is `suspicious`. Cite the key's `userInputFlow` and what the
  record is ( the read's qualified name, the 1st party store method ).
* A `provenance_arrival` with mechanism `stored_input` in your history
  means a column this endpoint reads holds user input stored by another
  endpoint : use its `dbRead` location as a user input ( the `from` of
  `SelectDataFlowPath` to this endpoint's sinks ). A path found from it is
  a finding with both halves : cite the writing endpoint and the read.
"""


# ---------------------------------------------------------------------------
# kbapi tool exposed to the model. One function, one dispatcher.
# ---------------------------------------------------------------------------


KBAPI_TOOL_NAME: typing.Final[str] = "kbapi_query"

# These are the tags the LLM is allowed to invoke directly. Mirrors
# `Kbapi.Query` constructors in dhscanner.packages/dhscanner.kbapi/src/Kbapi.hs.
# Adding a tag here is a leaf-add: no caller churn.
_ALLOWED_TAGS: tuple[str, ...] = (
    "SelectHttpHandlers",
    "SelectControlFlowReachableSinks",
    "SelectDataFlowPath",
    "SelectSanitizers",
    "SelectConstStrings",
    "SelectComments",
    "SelectDBReads",
    "SelectStoredInputReaders",
)


# Per-tag `contents` schemas. The JSON keys are the Haskell record
# selectors of each `With<X>.Features` verbatim. The LLM previously
# guessed shorter names and got HTTP 400 on every call, so we bake the
# real schemas straight into the tool description.
#
# `Location` is a nested object with exactly these fields:
#   {filename: string, lineStart: int, lineEnd: int, colStart: int, colEnd: int}
_TAG_CONTENTS_DOC: typing.Final[str] = (
    "contents MUST use the exact field names below (Haskell record "
    "selectors of `With<X>.Features`). A `Location` object is "
    "{filename, lineStart, lineEnd, colStart, colEnd}. Every reply is "
    "{ total, matches } unless noted. Per-tag schema:\n"
    "\n"
    "  SelectHttpHandlers:\n"
    "    { verbs: [ \"Get\" | \"Post\" | \"Put\" | \"Delete\" | \"Patch\" | \"Unknown\" ],\n"
    "      authentications: [ \"Unauthenticated\" | \"Authenticated\" ],\n"
    "      routeContainsUrlParts: null | [ string ],\n"
    "      maxNumHttpHandlers: int,\n"
    "      orderEndpointsLexicographically: bool }\n"
    "    -> each match carries its verb, url, location, user inputs and auth.\n"
    "\n"
    "  SelectControlFlowReachableSinks:\n"
    "    { from: Location,\n"
    "      sinks: [ \"FileOperationRead\" | \"FileOperationWrite\" |\n"
    "               \"FileOperationDelete\" | \"OpenRedirect\" | \"SSRF\" | \"SQL\" |\n"
    "               \"DBWrite\" | \"DBRead\" | \"CommandExecution\" ],\n"
    "      maxNumHops: int,\n"
    "      maxNumSinks: int }\n"
    "    -> each match's `location` is the sink CALL SITE, with its\n"
    "       `qualifiedName` and `kind`. Only the listed sink kinds are\n"
    "       returned.\n"
    "\n"
    "  SelectDataFlowPath:\n"
    "    { from: Location,\n"
    "      to: Location,\n"
    "      maxNumIntraProceduralEdges: int,\n"
    "      maxNumInterProceduralEdges: int }\n"
    "    -> { tag: \"NoDataFlowPath\" }\n"
    "     | { tag: \"PlainDataFlowPath\", contents: { plainDataFlowPath: [ Location ] } }\n"
    "     | { tag: \"DBWriteDataFlowPath\",\n"
    "         contents: { dbColumns: [ { model: string, column: string } ],\n"
    "                     dbWriteDataFlowPath: [ Location ] } }.\n"
    "       Use a user input's location as `from` and a sink call site as\n"
    "       `to`. A `DBWriteDataFlowPath` stores the input in each of its\n"
    "       `dbColumns` ( the `to` is a `DBWrite` sink ).\n"
    "\n"
    "  SelectSanitizers:\n"
    "    { userInput: Location,\n"
    "      sink: Location,\n"
    "      maxNumSanitizers: int }\n"
    "    -> every top level if-then-else ( tag `TopLevelIfThenElse` )\n"
    "       holding the sink in its then or else part, whose condition\n"
    "       `cond` is a call the user input flows into ( arg\n"
    "       `userInputArgIndex`, along `userInputFlow`, each step with its\n"
    "       fqn ). `thenPart` / `elsePart` list the calls of each part with\n"
    "       their const-string args. When the sink reads or writes the db,\n"
    "       also every access check ( tag `AccessCheck` ) the user input\n"
    "       flows into : `check` is a call that verifies the caller may use\n"
    "       the records whose ids are in its args, or a lookup scoped by a\n"
    "       field of the caller ( arg `checkArgIndex`,\n"
    "       along `checkFlow` ). It is reached, not proven to run before\n"
    "       the sink. No matches means no such check.\n"
    "\n"
    "  SelectConstStrings:\n"
    "    { matchingRegex: string,\n"
    "      maxNumConstStrings: int }\n"
    "\n"
    "  SelectComments:\n"
    "    { inFunction: Location,\n"
    "      maxNumComments: int }\n"
    "\n"
    "  SelectDBReads:\n"
    "    { endpoint: Location,\n"
    "      model: string,\n"
    "      column: string,\n"
    "      maxNumInterProceduralHops: int,\n"
    "      maxNumMatches: int }\n"
    "    -> each match is a read of that column of that model which the\n"
    "       endpoint ( a handler location ) reaches : `dbRead` ( a Location,\n"
    "       the `from` of a SelectDataFlowPath ) and `endpointToDBRead`, the\n"
    "       call sites from the endpoint down to it. Spell `model` /\n"
    "       `column` as a `DBWriteDataFlowPath` reports them ( one of its\n"
    "       `dbColumns` ).\n"
    "\n"
    "  SelectStoredInputReaders:\n"
    "    { dbColumns: [ { model: string, column: string } ],\n"
    "      maxNumInterProceduralHops: int,\n"
    "      maxNumMatches: int }\n"
    "    -> each match is an endpoint that reads one of the columns back\n"
    "       and passes the read value to a sink : `endpoint` ( a handler\n"
    "       Location ), `dbColumn` ( the column read ), `dbRead` ( the\n"
    "       `from` of a SelectDataFlowPath ), `sink`, `sinkKind` and\n"
    "       `endpointToDBRead` ( the call sites from the endpoint down ).\n"
    "       Pass a `DBWriteDataFlowPath`'s `dbColumns` verbatim ; a column\n"
    "       `*` matches a read of any column of its model. Use about 12\n"
    "       hops ( readers are often deep : event listeners, jobs ).\n"
    "\n"
    "The endpoint on your desk carries its `handler_location` ( the `from` "
    "of SelectControlFlowReachableSinks / the `inFunction` of "
    "SelectComments ) and its `user_inputs` ( each with the location to "
    "use as the `from` of SelectDataFlowPath / the `userInput` of "
    "SelectSanitizers ). Typical values: 10 for hops / edges, 50-100 for "
    "match limits."
)


def _kbapi_tool_schema(allowed_tags: tuple[str, ...]) -> dict[str, typing.Any]:
    return {
        "type": "function",
        "function": {
            "name": KBAPI_TOOL_NAME,
            "description": (
                "Fire one query against the dhscanner knowledge base. Returns "
                "the queryengine's JSON reply verbatim. Use evidence-level "
                "queries (SelectControlFlowReachableSinks, SelectDataFlowPath, ...) \u2014 "
                "the KB does not pre-bake verdicts.\n\n"
                + _TAG_CONTENTS_DOC
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "tag": {
                        "type": "string",
                        "enum": list(allowed_tags),
                        "description": "The kbapi Query tag.",
                    },
                    "contents": {
                        "type": "object",
                        "description": (
                            "Tag-specific payload. Field names are Haskell "
                            "record selectors verbatim \u2014 see the main "
                            "tool description for the per-tag schema."
                        ),
                    },
                },
                "required": ["tag", "contents"],
            },
        },
    }


# ---------------------------------------------------------------------------
# Session result.
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class SessionResult:  # pylint: disable=too-many-instance-attributes
    """Everything the outer loop needs to persist from one session."""

    response: LlmResponse
    kb_queries: list[dict[str, typing.Any]]
    kb_responses: list[dict[str, typing.Any]]
    kb_query_budget_used: int
    wall_clock_seconds: float
    # True iff the session returned a *synthetic* inconclusive because
    # one of the hard budgets fired. The outer loop uses this to decide
    # whether to re-enqueue at the back (\u00a72.4).
    forced_inconclusive: bool = False
    # True iff the forced inconclusive is the wall-clock bound firing. A
    # retry would run the same slow queries again, so the outer loop
    # settles it instead of re-enqueueing it.
    timed_out: bool = False
    # True iff the verdict came from :func:`run_zero_sinks_check`, with
    # no LLM session at all.
    zero_sinks: bool = False
    # True iff the verdict came from :func:`run_dataflow_check`, with no
    # LLM session at all.
    no_dataflow: bool = False
    # True iff the verdict came from :func:`run_access_check`, with no LLM
    # session at all.
    access_checked: bool = False


# ---------------------------------------------------------------------------
# Trace hook interface. Kept tiny so session.py doesn't depend on
# the full trace module directly.
# ---------------------------------------------------------------------------


class SessionTraceHook(typing.Protocol):
    def llm_round(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        round_index: int,
        *,
        content: str,
        finish_reason: typing.Optional[str],
        tool_calls: list[dict[str, typing.Any]],
        usage: dict[str, int],
    ) -> None: ...
    def kbapi_call(self, call_index: int, query: dict[str, typing.Any]) -> None: ...
    def kbapi_reply(self, call_index: int, reply: dict[str, typing.Any]) -> None: ...


class _NullHook:
    # pylint: disable=unused-argument
    def llm_round(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        round_index: int,
        *,
        content: str,
        finish_reason: typing.Optional[str],
        tool_calls: list[dict[str, typing.Any]],
        usage: dict[str, int],
    ) -> None:
        return

    def kbapi_call(self, call_index: int, query: dict[str, typing.Any]) -> None:
        return

    def kbapi_reply(self, call_index: int, reply: dict[str, typing.Any]) -> None:
        return


# ---------------------------------------------------------------------------
# Public entry point.
# ---------------------------------------------------------------------------


def run_item_session(  # pylint: disable=too-many-arguments,too-many-locals,too-many-branches,too-many-statements,too-many-positional-arguments
    *,
    endpoint: EndpointRef,
    history: list[HistoryEntry],
    digest_snapshot: ScanDigestSnapshot,
    kbapi_client: KbapiClient,
    model: str = DEFAULT_MODEL,
    kbapi_query_budget: int = DEFAULT_KBAPI_QUERY_BUDGET,
    enqueue_budget: int = DEFAULT_ENQUEUE_BUDGET,
    wall_clock_seconds: float = DEFAULT_WALL_CLOCK_SECONDS,
    openai_timeout_seconds: float = DEFAULT_OPENAI_TIMEOUT_SECONDS,
    trace_hook: typing.Optional[SessionTraceHook] = None,
    ledger: typing.Optional[DataflowLedger] = None,
) -> SessionResult:
    """Run exactly one fresh LLM session on exactly one endpoint.

    See the module docstring for the contract. Return value is
    always a :class:`SessionResult` \u2014 we never raise out of this
    function. A broken OpenAI reply, a kbapi failure mid-session, a
    budget overrun: all collapse to a synthetic ``inconclusive``.
    """
    # Lazy import so `import agent.loop` stays cheap and so the
    # package is tolerant of a missing `openai` extra (same style
    # launcher.py uses).
    # pylint: disable=import-outside-toplevel
    try:
        from openai import OpenAI
    except ImportError:
        return _synthetic_inconclusive(
            reason=(
                "openai SDK not installed; cannot run a fresh LLM session. "
                "Run: pip install -r requirements.txt"
            ),
        )

    hook: SessionTraceHook = trace_hook or _NullHook()
    client = OpenAI(timeout=openai_timeout_seconds)

    system = SYSTEM_PROMPT.format(
        kbapi_budget=kbapi_query_budget,
        enqueue_budget=enqueue_budget,
    )
    user = _build_user_prompt(endpoint, history, digest_snapshot, ledger)
    messages: list[dict[str, typing.Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]

    kb_queries: list[dict[str, typing.Any]] = []
    kb_responses: list[dict[str, typing.Any]] = []
    budget_used = 0
    # Trace index of the next kbapi call ( a ledger hit is traced too, but
    # costs no budget, so the two counters part ).
    call_seq = 0
    # Every location the session has seen, by ( file, colStart, colEnd ),
    # to undo a retyped line in a query ( see _snap_locations ).
    known_locations: dict[LocationKey, dict[str, typing.Any]] = {}
    _collect_locations(endpoint.model_dump(), known_locations)
    _collect_locations([rec.model_dump(mode="json") for rec in history], known_locations)
    # The sinks of the 0-sink pre-check reach the model through the ledger
    # only : without them a retyped sink line is never snapped back ( the
    # model sent ImageIO.read 428-429 as 429-429, twice -> "no path" ).
    if ledger is not None:
        _collect_locations(ledger.replies(), known_locations)

    response_format = _llm_response_format()
    tool_schema = _kbapi_tool_schema(_ALLOWED_TAGS)
    started = time.monotonic()

    # Hard cap on OpenAI rounds. Each tool-emitting round advances by
    # one; add +2 for the eventual budget-exhausted no-tools round
    # plus a safety margin. If OpenAI starts spinning on tool calls
    # forever (shouldn't happen under structured output + budget),
    # we land here instead of looping.
    max_rounds = kbapi_query_budget + 3

    for round_index in range(max_rounds):
        elapsed = time.monotonic() - started
        if elapsed >= wall_clock_seconds:
            return dataclasses.replace(
                _finalize_forced(
                    kb_queries, kb_responses, budget_used, started,
                    reason=(
                        f"wall-clock bound of {wall_clock_seconds:.1f}s exceeded "
                        f"after {round_index} rounds; settled, not re-enqueued."
                    ),
                ),
                timed_out=True,
            )

        budget_exhausted = budget_used >= kbapi_query_budget
        kwargs: dict[str, typing.Any] = {
            "model": model,
            "messages": messages,
            "response_format": response_format,
        }
        if not budget_exhausted:
            kwargs["tools"] = [tool_schema]

        try:
            resp = client.chat.completions.create(  # type: ignore[call-overload]
                **kwargs,
            )
        except Exception as exc:  # pylint: disable=broad-except
            _log.warning("openai call failed round=%d: %s", round_index, exc)
            return _finalize_forced(
                kb_queries, kb_responses, budget_used, started,
                reason=f"openai call failed: {exc}",
            )

        msg = resp.choices[0].message
        tool_calls = getattr(msg, "tool_calls", None) or []

        # Emit the per-round trace event BEFORE any tool-call processing
        # so an auditor reads: `llm_round` (what the model said / asked
        # for this turn) -> `kbapi_call`/`kbapi_reply` pairs (the KB
        # ping-pong) -> next `llm_round` or final `llm_verdict`. The
        # token counts price the run ( cached prompt tokens cost 1/10 ).
        usage = _usage_counts(getattr(resp, "usage", None))
        hook.llm_round(
            round_index + 1,
            content=msg.content or "",
            finish_reason=getattr(resp.choices[0], "finish_reason", None),
            # Raw arguments string (NOT json.loads'd) so malformed-JSON
            # tool_calls are visible in the trace even when the session
            # rejects them below without a matching `kbapi_call` event.
            tool_calls=[
                {
                    "id": tc.id,
                    "name": tc.function.name,
                    "arguments": tc.function.arguments,
                }
                for tc in tool_calls
            ],
            usage=usage,
        )

        if not tool_calls:
            parsed = _parse_llm_response(msg.content or "{}")
            if parsed is None:
                return _finalize_forced(
                    kb_queries, kb_responses, budget_used, started,
                    reason=(
                        "LLM reply did not validate against the LlmResponse "
                        "schema; re-enqueue at back."
                    ),
                )
            return SessionResult(
                response=parsed,
                kb_queries=kb_queries,
                kb_responses=kb_responses,
                kb_query_budget_used=budget_used,
                wall_clock_seconds=time.monotonic() - started,
            )

        # Replay the assistant turn before issuing tool replies \u2014 OpenAI
        # requires each `role=tool` message to point back at a prior
        # assistant tool_call id.
        messages.append({
            "role": "assistant",
            "content": msg.content or "",
            "tool_calls": [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for tc in tool_calls
            ],
        })

        for tc in tool_calls:
            if budget_used >= kbapi_query_budget:
                # Model tried to overrun its budget. Report the
                # rejection as a tool-side error and keep going so
                # the model can commit a verdict with what it has.
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps({
                        "error": "kbapi query budget exhausted; commit a verdict now",
                    }),
                })
                continue

            name = tc.function.name
            raw_args = tc.function.arguments or "{}"
            if name != KBAPI_TOOL_NAME:
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps({
                        "error": f"unknown tool: {name!r}",
                    }),
                })
                continue
            try:
                args = json.loads(raw_args)
            except json.JSONDecodeError as exc:
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps({
                        "error": f"malformed JSON arguments: {exc}",
                    }),
                })
                continue
            tag = args.get("tag")
            contents = args.get("contents") or {}
            if tag not in _ALLOWED_TAGS or not isinstance(contents, dict):
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps({
                        "error": "tag must be in the allowed set + contents must be a JSON object",
                    }),
                })
                continue

            contents = _snap_locations(contents, known_locations)
            cached = ledger.cached_reply(tag, contents) if ledger is not None else None
            if cached is None and time.monotonic() - started >= wall_clock_seconds:
                # The wall clock is checked per kbapi call, not only per
                # round : one round asked 6 dataflow queries, each one a
                # qe timeout, and the "180 s" session ran ~10 min.
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps({
                        "error": "session wall clock exhausted; query not run",
                    }),
                })
                continue
            query_payload = {"tag": tag, "contents": contents}
            call_seq += 1
            hook.kbapi_call(call_seq, query_payload)
            kb_queries.append(query_payload)
            if cached is not None:
                # Asked before ( this session or an earlier one ) : the
                # ledger answers, no budget spent.
                reply = {**cached, "fromLedger": True}
            else:
                try:
                    reply = kbapi_client.query(tag, contents)
                except KbapiError as exc:
                    reply = {"tag": "KbapiError", "contents": {"error": str(exc)}}
                budget_used += 1
                if ledger is not None:
                    ledger.observe(tag, contents, reply)
            _collect_locations(reply, known_locations)
            hook.kbapi_reply(call_seq, reply)
            kb_responses.append(reply)
            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": json.dumps(reply),
            })

    # Fell out of the loop without a final reply \u2014 force inconclusive.
    return _finalize_forced(
        kb_queries, kb_responses, budget_used, started,
        reason=(
            f"OpenAI session exceeded {max_rounds} rounds without a verdict; "
            "re-enqueue at back."
        ),
    )


# ---------------------------------------------------------------------------
# Locations the model retypes.
#
# A query names its `from` / `to` by a kb location, and the model copies
# it by hand from an earlier reply. It gets lines wrong : a sink at lines
# 94-99 came back as `lineStart: 99` ( Chatwoot instagram callbacks ), and
# the dataflow query missed a path the kb has. A kb column is an offset
# from the start of the file, so ( filename, colStart, colEnd ) pins a
# location by itself : a query location with a known file and columns
# gets the known lines back.
# ---------------------------------------------------------------------------


def _collect_locations(
    node: typing.Any, known: dict[LocationKey, dict[str, typing.Any]]
) -> None:
    if isinstance(node, dict):
        loc = first_location(node) if location_key(node) is not None else None
        if loc is not None:
            known.setdefault(typing.cast(LocationKey, location_key(node)), loc)
        for value in node.values():
            _collect_locations(value, known)
    elif isinstance(node, list):
        for value in node:
            _collect_locations(value, known)


def _snap_locations(
    node: typing.Any, known: dict[LocationKey, dict[str, typing.Any]]
) -> typing.Any:
    if isinstance(node, list):
        return [_snap_locations(value, known) for value in node]
    if not isinstance(node, dict):
        return node
    key = location_key(node)
    if key is not None and key in known and _near_line(node, known[key]):
        return {**node, **known[key]}
    return {k: _snap_locations(v, known) for k, v in node.items()}


def _near_line(typed: dict[str, typing.Any], known: dict[str, typing.Any]) -> bool:
    """A retyped line is off by one at most. A handler location's columns
    are not file offsets ( every method of a class spans cols 5 .. 5 ), so
    the key alone would snap one handler onto another."""
    line, known_line = typed.get("lineStart"), known.get("lineStart")
    return isinstance(line, int) and isinstance(known_line, int) and abs(line - known_line) <= 1


# ---------------------------------------------------------------------------
# Zero sinks : no LLM session at all.
#
# Most handlers reach no tracked sink, and there the LLM only restates
# the one kb fact ( 9 of 10 sampled DSpace endpoints, docs/status.md ).
# So the loop asks the kb first, and settles 0 sinks as `safe` itself.
# The pre-check is traced as kbapi call 0, so the LLM's own calls stay
# 1..N when a sink is found and the session runs as usual.
# ---------------------------------------------------------------------------


_SINK_KINDS: typing.Final[tuple[str, ...]] = (
    "FileOperationRead",
    "FileOperationWrite",
    "FileOperationDelete",
    "OpenRedirect",
    "SSRF",
    "SQL",
    "DBWrite",
    "DBRead",
    "CommandExecution",
)
DEFAULT_ZERO_SINKS_MAX_NUM_HOPS: typing.Final[int] = 10
_ZERO_SINKS_MAX_NUM_SINKS: typing.Final[int] = 50


def run_zero_sinks_check(
    *,
    endpoint: EndpointRef,
    kbapi_client: KbapiClient,
    trace_hook: typing.Optional[SessionTraceHook] = None,
    ledger: typing.Optional[DataflowLedger] = None,
    max_num_hops: int = DEFAULT_ZERO_SINKS_MAX_NUM_HOPS,
) -> typing.Optional[SessionResult]:
    """A ``safe`` verdict when no tracked sink is control-flow reachable
    from the handler, else ``None`` ( a sink, or a kbapi failure ) and
    the caller runs a fresh LLM session."""
    hook: SessionTraceHook = trace_hook or _NullHook()
    started = time.monotonic()
    tag = "SelectControlFlowReachableSinks"
    contents: dict[str, typing.Any] = {
        "from": endpoint.handler_location.model_dump(),
        "sinks": list(_SINK_KINDS),
        "maxNumHops": max_num_hops,
        "maxNumSinks": _ZERO_SINKS_MAX_NUM_SINKS,
    }
    query = {"tag": tag, "contents": contents}
    hook.kbapi_call(0, query)
    try:
        reply = kbapi_client.query(tag, contents)
    except KbapiError as exc:
        reply = {"tag": "KbapiError", "contents": {"error": str(exc)}}
    hook.kbapi_reply(0, reply)
    if ledger is not None:
        ledger.observe(tag, contents, reply)

    found = reply.get("contents") or {}
    if reply.get("tag") != "FoundControlFlowReachableSinks" or found.get("total") != 0:
        return None

    loc = endpoint.handler_location
    return SessionResult(
        response=LlmResponse(
            verdict=Verdict.SAFE,
            reason_for_verdict=(
                "no tracked sink reachable: SelectControlFlowReachableSinks from "
                f"{loc.filename}:{loc.lineStart}-{loc.lineEnd} returned 0 matches "
                f"for {', '.join(_SINK_KINDS)} within {max_num_hops} hops "
                "( settled by the outer loop, no LLM session )"
            ),
            enqueue=[],
        ),
        kb_queries=[query],
        kb_responses=[reply],
        kb_query_budget_used=1,
        wall_clock_seconds=time.monotonic() - started,
        zero_sinks=True,
    )


# ---------------------------------------------------------------------------
# No dataflow : no LLM session either.
#
# A sink is not a finding without user input flowing into it, and the
# loop knows both ends : the endpoint's user inputs ( the seed ) and its
# sinks ( the 0-sink pre-check, in the ledger ). So it asks every input x
# sink pair itself, before any session. 71% of the LLM sessions of a
# par10 run on an 883 endpoint C# repo asked those pairs only to conclude "no path ->
# safe". Only a found path ( plain, or into a DBWrite ) is the model's
# business, and its session sees the paths in the ledger section.
#
# The pre-check's dataflow queries are traced as kbapi calls -1, -2, ...
# ( the 0-sink query is call 0, the model's own calls stay 1..N ).
# ---------------------------------------------------------------------------


DEFAULT_DATAFLOW_CHECK_MAX_NUM_PAIRS: typing.Final[int] = 64
# The limits the model sent in 2,422 of its 2,525 dataflow queries.
_DATAFLOW_CHECK_MAX_NUM_EDGES: typing.Final[int] = 10


def run_dataflow_check(  # pylint: disable=too-many-locals
    *,
    endpoint: EndpointRef,
    kbapi_client: KbapiClient,
    ledger: DataflowLedger,
    trace_hook: typing.Optional[SessionTraceHook] = None,
    max_num_pairs: int = DEFAULT_DATAFLOW_CHECK_MAX_NUM_PAIRS,
) -> typing.Optional[SessionResult]:
    """A verdict without an LLM session when no user input reaches a
    sink : ``safe`` when every pair has no path, ``inconclusive`` when
    some pair timed out ( the model cannot ask it any better ). ``None``
    when a path is found, or when more than ``max_num_pairs`` pairs are
    left untried : the caller runs a fresh LLM session."""
    hook: SessionTraceHook = trace_hook or _NullHook()
    started = time.monotonic()
    loc = endpoint.handler_location
    where = f"{loc.filename}:{loc.lineStart}-{loc.lineEnd}"
    queries: list[dict[str, typing.Any]] = []
    replies: list[dict[str, typing.Any]] = []
    failed: list[str] = []

    if not ledger.has_inputs():
        return _no_dataflow_result(
            Verdict.SAFE,
            f"no user input in {where} ( the seed lists none ), so no "
            "dataflow into its sinks ( settled by the outer loop, no LLM session )",
            queries, replies, started,
        )

    untried = ledger.untried_pairs()
    if len(untried) > max_num_pairs or ledger.sinks_capped():
        # too many pairs, or sinks the ledger does not know : not ours to settle
        return None

    tag = "SelectDataFlowPath"
    for index, (src, dst) in enumerate(untried, start=1):
        contents: dict[str, typing.Any] = {
            "from": src,
            "to": dst,
            "maxNumIntraProceduralEdges": _DATAFLOW_CHECK_MAX_NUM_EDGES,
            "maxNumInterProceduralEdges": _DATAFLOW_CHECK_MAX_NUM_EDGES,
        }
        query = {"tag": tag, "contents": contents}
        hook.kbapi_call(-index, query)
        try:
            reply = kbapi_client.query(tag, contents)
        except KbapiError as exc:
            reply = {"tag": "KbapiError", "contents": {"error": str(exc)}}
            failed.append(f"{src['filename']}:{src['lineStart']} -> {dst['filename']}:{dst['lineStart']}")
        hook.kbapi_reply(-index, reply)
        ledger.observe(tag, contents, reply)
        queries.append(query)
        replies.append(reply)

    if ledger.found_paths() > 0:
        return None
    num_pairs = len(untried)
    if failed:
        return _no_dataflow_result(
            Verdict.INCONCLUSIVE,
            f"no dataflow path found in {where}, but {len(failed)} of {num_pairs} "
            f"input x sink pairs failed ( kbapi error or timeout ) : {'; '.join(failed)} "
            "( settled by the outer loop, no LLM session )",
            queries, replies, started,
        )
    return _no_dataflow_result(
        Verdict.SAFE,
        f"no user input reaches a sink in {where} : SelectDataFlowPath returned "
        f"NoDataFlowPath for every one of its {num_pairs} input x sink pairs within "
        f"{_DATAFLOW_CHECK_MAX_NUM_EDGES} intra / inter procedural edges "
        "( settled by the outer loop, no LLM session )",
        queries, replies, started,
    )


def _no_dataflow_result(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    verdict: Verdict,
    reason: str,
    queries: list[dict[str, typing.Any]],
    replies: list[dict[str, typing.Any]],
    started: float,
) -> SessionResult:
    return SessionResult(
        response=LlmResponse(verdict=verdict, reason_for_verdict=reason, enqueue=[]),
        kb_queries=queries,
        kb_responses=replies,
        kb_query_budget_used=len(queries),
        wall_clock_seconds=time.monotonic() - started,
        no_dataflow=True,
    )


# ---------------------------------------------------------------------------
# Access checked : no LLM session either.
#
# An authenticated endpoint whose every found path ends in a db read or
# write, by an input that also reaches an access check ( a call that
# checks the caller may use the records of those ids, from the predicates
# access check catalogs ), picks only records the caller may use. 27 of 27
# LLM sessions on a NestJS repo flagged such endpoints as IDOR, the check
# being one call away from the path the model was shown.
#
# An access check is a catalog check ( `requireAccess( { ids: [ id ] } )` )
# or an owner scoped lookup : a call the input and a field of the caller
# ( `auth.user.id` ) both flow into ( `getById( auth.user.id, id )` ). One
# checked input per db sink is enough ( the others pick within the checked
# record, eg a metadata key of an asset the caller may update ).
#
# An over approximation, on purpose : the input reaches the check, not
# necessarily before the sink nor on the path into it. Any other sink
# kind, or a pre-auth endpoint, and the model takes it from there.
#
# An admin only endpoint ( an `admin` option on its auth annotation )
# whose found paths all end in db or file read / delete sinks is settled
# the same way : an admin acting on records by id is by design. Injection
# sinks ( SQL text, commands, urls ) and file writes still go to the model.
#
# The queries are traced as kbapi calls -101, -102, ... ( after the
# dataflow pre-check's ).
# ---------------------------------------------------------------------------


_ACCESS_CHECKED_SINK_KINDS: typing.Final[frozenset[str]] = frozenset({"DBRead", "DBWrite"})
# an admin acting on records ( or their files ) by id : not on injection
# sinks ( SQL text, commands, urls ) nor on writes of files
_ADMIN_ONLY_SINK_KINDS: typing.Final[frozenset[str]] = frozenset({"DBRead", "DBWrite", "FileOperationRead", "FileOperationDelete"})
_ACCESS_CHECK_MAX_NUM_SANITIZERS: typing.Final[int] = 4
_ACCESS_CHECK_TRACE_OFFSET: typing.Final[int] = 100


def run_access_check(
    *,
    endpoint: EndpointRef,
    kbapi_client: KbapiClient,
    ledger: DataflowLedger,
    trace_hook: typing.Optional[SessionTraceHook] = None,
) -> typing.Optional[SessionResult]:
    """A ``safe`` verdict without an LLM session when every found path of
    an authenticated endpoint ends in a db sink reached by at least one
    input that also reaches an access check, or when an admin only
    endpoint's found paths all end in db or file read / delete sinks.
    ``None`` otherwise : the caller runs a fresh LLM session."""
    pairs = ledger.found_pairs()
    if endpoint.bucket is EndpointBucket.PRE_AUTH or not pairs or len(pairs) != ledger.found_paths():
        return None
    started = time.monotonic()
    where = _short_location(endpoint.handler_location.model_dump())
    if _admin_only(endpoint) and all(sink.get("kind") in _ADMIN_ONLY_SINK_KINDS for _, sink in pairs):
        return _access_checked_result(
            f"admin only: {where} is guarded by an admin only annotation and every found path "
            f"ends in a {', '.join(sorted({str(sink.get('kind')) for _, sink in pairs}))} sink : "
            "an admin acting on records by id is by design ( settled by the outer loop, no LLM session )",
            [], [], started,
        )
    if any(sink.get("kind") not in _ACCESS_CHECKED_SINK_KINDS for _, sink in pairs):
        return None
    hook: SessionTraceHook = trace_hook or _NullHook()
    queries: list[dict[str, typing.Any]] = []
    replies: list[dict[str, typing.Any]] = []
    checks: list[str] = []
    for sink_pairs in _pairs_by_sink(pairs):
        check = _first_access_check(kbapi_client, hook, sink_pairs, queries, replies)
        if check is None:
            return None
        checks.append(check)
    return _access_checked_result(
        f"access checked: every db sink a found path of the authenticated {where} ends in is reached "
        f"by an input that also reaches an access check ( {'; '.join(checks)} ). An over "
        "approximation : the check is not proven to be on the path "
        "( settled by the outer loop, no LLM session )",
        queries, replies, started,
    )


def _pairs_by_sink(
    pairs: list[tuple[dict[str, typing.Any], dict[str, typing.Any]]],
) -> list[list[tuple[dict[str, typing.Any], dict[str, typing.Any]]]]:
    """The ( input, sink ) pairs grouped by sink, in order of first appearance."""
    by_sink: dict[str, list[tuple[dict[str, typing.Any], dict[str, typing.Any]]]] = {}
    for src, sink in pairs:
        by_sink.setdefault(json.dumps(sink["location"], sort_keys=True), []).append((src, sink))
    return list(by_sink.values())


def _first_access_check(
    kbapi_client: KbapiClient,
    hook: SessionTraceHook,
    sink_pairs: list[tuple[dict[str, typing.Any], dict[str, typing.Any]]],
    queries: list[dict[str, typing.Any]],
    replies: list[dict[str, typing.Any]],
) -> typing.Optional[str]:
    """Ask ``SelectSanitizers`` for one sink's inputs in turn ( recording each
    query and reply ) and describe the first access check found."""
    for src, sink in sink_pairs:
        asked = _ask_sanitizers(kbapi_client, hook, -(_ACCESS_CHECK_TRACE_OFFSET + len(queries) + 1), src, sink["location"])
        queries.append(asked[0])
        replies.append(asked[1])
        check = _access_check_of(asked[1])
        if check is not None:
            return f"{_short_location(src)} -> {sink.get('kind')} {_short_location(sink['location'])} checked by {check}"
    return None


def _admin_only(endpoint: EndpointRef) -> bool:
    """The endpoint's auth annotations carry an ``admin`` option ( ``@Authenticated( { admin: true } )`` )."""
    evidence = endpoint.auth_evidence or {}
    annotations = evidence.get("contents") if evidence.get("tag") == "ByAnnotations" else None
    return isinstance(annotations, list) and any(
        isinstance(a, dict) and "admin" in (a.get("securityAnnotationConstStrArgs") or []) for a in annotations
    )


def _access_checked_result(
    reason: str,
    queries: list[dict[str, typing.Any]],
    replies: list[dict[str, typing.Any]],
    started: float,
) -> SessionResult:
    return SessionResult(
        response=LlmResponse(verdict=Verdict.SAFE, reason_for_verdict=reason, enqueue=[]),
        kb_queries=queries,
        kb_responses=replies,
        kb_query_budget_used=len(queries),
        wall_clock_seconds=time.monotonic() - started,
        access_checked=True,
    )


def _ask_sanitizers(
    kbapi_client: KbapiClient,
    hook: SessionTraceHook,
    call_index: int,
    user_input: dict[str, typing.Any],
    sink: dict[str, typing.Any],
) -> tuple[dict[str, typing.Any], dict[str, typing.Any]]:
    """One traced ``SelectSanitizers`` query and its reply ( a failure as a ``KbapiError`` reply )."""
    tag = "SelectSanitizers"
    contents: dict[str, typing.Any] = {
        "userInput": user_input,
        "sink": sink,
        "maxNumSanitizers": _ACCESS_CHECK_MAX_NUM_SANITIZERS,
    }
    query = {"tag": tag, "contents": contents}
    hook.kbapi_call(call_index, query)
    try:
        reply = kbapi_client.query(tag, contents)
    except KbapiError as exc:
        reply = {"tag": "KbapiError", "contents": {"error": str(exc)}}
    hook.kbapi_reply(call_index, reply)
    return query, reply


def _access_check_of(reply: dict[str, typing.Any]) -> typing.Optional[str]:
    """``name file:line`` of the first access check in a ``SelectSanitizers`` reply."""
    if reply.get("tag") != "FoundSanitizers":
        return None
    for match in (reply.get("contents") or {}).get("matches") or []:
        if isinstance(match, dict) and match.get("tag") == "AccessCheck":
            check = (match.get("contents") or {}).get("check") or {}
            location = check.get("location")
            if isinstance(location, dict):
                return f"{check.get('qualifiedName')} {_short_location(location)}"
    return None


def _short_location(location: dict[str, typing.Any]) -> str:
    return f"{location.get('filename')}:{location.get('lineStart')}"


# ---------------------------------------------------------------------------
# Helpers.
# ---------------------------------------------------------------------------


def _usage_counts(usage: typing.Any) -> dict[str, int]:
    """The token counts of one chat completion, by the trace's names. Kept
    defensive : any field may be missing ( older SDKs, other models )."""
    fields = {
        "prompt_tokens": (usage, "prompt_tokens"),
        "cached_tokens": (getattr(usage, "prompt_tokens_details", None), "cached_tokens"),
        "completion_tokens": (usage, "completion_tokens"),
        "reasoning_tokens": (getattr(usage, "completion_tokens_details", None), "reasoning_tokens"),
    }
    counts: dict[str, int] = {}
    for name, (owner, attr) in fields.items():
        value = getattr(owner, attr, None)
        if isinstance(value, int):
            counts[name] = value
    return counts


def _llm_response_format() -> dict[str, typing.Any]:
    """Pin down the response_format schema from the Pydantic model.

    OpenAI's structured-output mode requires a JSON schema object
    with a top-level ``name`` + ``schema``. We derive both from
    :class:`LlmResponse` so the schema and the Pydantic validator
    never drift apart.

    Pydantic emits a schema full of ``$defs`` references and
    ``allOf`` wrappers (so an enum field with a default looks like
    ``{"allOf": [{"$ref": "#/$defs/Hint"}], "default": "back"}``).
    OpenAI's strict mode disallows ``allOf`` entirely and disallows
    sibling keys next to ``$ref``, so we fully inline the defs,
    unwrap single-element ``allOf`` wrappers, then enforce
    ``additionalProperties: false`` + a complete ``required`` list
    on every object subschema.
    """
    schema = LlmResponse.model_json_schema()
    defs = schema.pop("$defs", {})
    if isinstance(defs, dict) and defs:
        _inline_defs(schema, defs)
    _tighten_schema(schema)
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "LlmResponse",
            "schema": schema,
            "strict": True,
        },
    }


def _inline_defs(schema: dict[str, typing.Any], defs: dict[str, typing.Any]) -> None:
    """Fully inline every ``$ref`` and unwrap single-element ``allOf``.

    ``defs`` may reference other entries in ``defs`` (e.g.
    ``EnqueueProposal`` -> ``EndpointRef`` -> ``Location``), so we
    iterate to a fixed point. Pydantic never produces reference
    cycles for our model graph, so a modest iteration cap is safe
    and keeps a buggy input from spinning forever.
    """
    for _ in range(32):
        before = json.dumps(schema, sort_keys=True)
        _resolve_node(schema, defs)
        for d in defs.values():
            _resolve_node(d, defs)
        if json.dumps(schema, sort_keys=True) == before:
            return


def _resolve_node(node: typing.Any, defs: dict[str, typing.Any]) -> None:
    if isinstance(node, dict):
        # Unwrap `allOf: [X]` -> X merged into the parent. Pydantic
        # uses this shape to attach `default`/`description`/etc. to a
        # bare `$ref`; strict mode rejects it, so we flatten.
        all_of = node.get("allOf")
        if isinstance(all_of, list) and len(all_of) == 1 and isinstance(all_of[0], dict):
            inner = node.pop("allOf")[0]
            for k, v in inner.items():
                if k not in node:
                    node[k] = v
        # Inline `$ref`. Strict mode rejects sibling keys next to
        # `$ref`, so we drop the ref and merge the referent's keys
        # into the parent node (parent-level overrides win).
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            def_name = ref[len("#/$defs/"):]
            target = defs.get(def_name)
            if isinstance(target, dict):
                del node["$ref"]
                for k, v in copy.deepcopy(target).items():
                    if k not in node:
                        node[k] = v
        for v in list(node.values()):
            _resolve_node(v, defs)
    elif isinstance(node, list):
        for v in node:
            _resolve_node(v, defs)


def _tighten_schema(node: typing.Any) -> None:
    """Recursively enforce OpenAI structured-output "strict" rules.

    Strict mode requires every object subschema to:

    1. Set ``additionalProperties: false``.
    2. List EVERY key of ``properties`` in ``required`` \u2014 strict mode
       has no concept of an optional property. Fields that Pydantic
       marked ``Optional[...]`` already carry ``"null"`` in their type
       union, so the LLM can satisfy them by emitting ``null``.

    We walk the full schema (including ``$defs``, ``items``, nested
    ``anyOf``/``oneOf`` branches) so every object subschema is tightened,
    not just the top-level one.
    """
    if isinstance(node, dict):
        if node.get("type") == "object":
            # Always clamp to False. OpenAI strict mode rejects any object
            # subschema (including anyOf branches) that leaves this unset
            # OR sets it to True; Pydantic emits True for `dict[str, Any]`
            # fields like EndpointRef.auth_evidence, so a "set only if
            # missing" guard would silently miss the open-map branches.
            node["additionalProperties"] = False
            props = node.get("properties")
            if isinstance(props, dict) and props:
                # Overwrite rather than union with existing `required`:
                # strict mode wants exactly the full property set.
                node["required"] = list(props.keys())
        for v in node.values():
            _tighten_schema(v)
    elif isinstance(node, list):
        for v in node:
            _tighten_schema(v)


def _parse_llm_response(raw: str) -> typing.Optional[LlmResponse]:
    try:
        return LlmResponse.model_validate_json(raw)
    except pydantic.ValidationError as exc:
        _log.warning("LlmResponse validation failed: %s\nraw=%s", exc, raw[:400])
        return None
    except ValueError as exc:
        _log.warning("LlmResponse json parse failed: %s", exc)
        return None


def _build_user_prompt(
    endpoint: EndpointRef,
    history: list[HistoryEntry],
    digest_snapshot: ScanDigestSnapshot,
    ledger: typing.Optional[DataflowLedger] = None,
) -> str:
    history_shown = history[-_MAX_HISTORY_SHOWN:]
    older_count = max(0, len(history) - _MAX_HISTORY_SHOWN)
    sections: list[str] = []

    sections.append(
        "## Endpoint on your desk\n"
        f"```json\n{json.dumps(endpoint.model_dump(), indent=2)}\n```"
    )

    if history:
        prev = "\n".join(
            json.dumps(rec.model_dump(mode='json'), indent=2) for rec in history_shown
        )
        preamble = (
            f"## History for THIS endpoint ({len(history)} entries"
            + (f"; showing last {_MAX_HISTORY_SHOWN}" if older_count else "")
            + ")\n"
            + "Discriminated by `kind`:\n"
            + "* `session` \u2014 a prior fresh-session verdict + reasoning +\n"
            + "  kbapi queries/responses + enqueues.\n"
            + "* `provenance_arrival` \u2014 another endpoint's session named\n"
            + "  this one as a pair-edge target (so you are a bucket-C H2;\n"
            + "  reconcile the parent's capability-scope with your handler).\n"
            + f"```json\n{prev}\n```"
        )
        sections.append(preamble)
    else:
        sections.append(
            "## History for THIS endpoint\n"
            "None. This is the first time anyone looked at this endpoint."
        )

    pairs = ledger.prompt_section() if ledger is not None else None
    if pairs is not None:
        sections.append(pairs)

    sections.append(
        "## ScanDigest counts snapshot (frozen; you cannot mutate)\n"
        f"```json\n{json.dumps(digest_snapshot.model_dump(), indent=2)}\n```"
    )

    sections.append(
        "## Your output\n"
        "Return ONE JSON object matching the LlmResponse schema. If you "
        "need evidence, call `kbapi_query` first (within budget); then "
        "return the JSON object."
    )

    return "\n\n".join(sections)


def _synthetic_inconclusive(reason: str) -> SessionResult:
    return SessionResult(
        response=LlmResponse(
            verdict=Verdict.INCONCLUSIVE,
            reason_for_verdict=reason,
            enqueue=[],
        ),
        kb_queries=[],
        kb_responses=[],
        kb_query_budget_used=0,
        wall_clock_seconds=0.0,
        forced_inconclusive=True,
    )


def _finalize_forced(
    kb_queries: list[dict[str, typing.Any]],
    kb_responses: list[dict[str, typing.Any]],
    budget_used: int,
    started: float,
    *,
    reason: str,
) -> SessionResult:
    return SessionResult(
        response=LlmResponse(
            verdict=Verdict.INCONCLUSIVE,
            reason_for_verdict=reason,
            enqueue=[],
        ),
        kb_queries=kb_queries,
        kb_responses=kb_responses,
        kb_query_budget_used=budget_used,
        wall_clock_seconds=time.monotonic() - started,
        forced_inconclusive=True,
    )


# ---------------------------------------------------------------------------
# A tiny convenience for CLI callers that forgot to export the API key.
# ---------------------------------------------------------------------------


def openai_api_key_present() -> bool:
    """Cheap pre-flight: refuse to start the loop if there's no key."""
    key = os.environ.get("OPENAI_API_KEY")
    return bool(key and key.strip())
