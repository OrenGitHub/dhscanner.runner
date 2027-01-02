"""The LLM side of one session : OpenAI or Claude, behind one interface.

The model's name picks the provider : ``claude-*`` is Claude, anything
else is OpenAI. A session ( ``agent/loop/session.py`` ) only sees a
:class:`Conversation` : ask for the next turn, answer its tool calls,
repeat.

Credentials :

* OpenAI : ``OPENAI_API_KEY``.
* Claude : whatever the SDK finds by itself ( ``ANTHROPIC_API_KEY``, ... ),
  or, in a GitHub Actions job, no key at all. The job asks GitHub for an
  identity token and exchanges it for a short lived Claude token
  ( workload identity federation ). A token lives ~10 minutes and an
  identity token is accepted once, so every exchange asks GitHub for a
  new one.
"""

from __future__ import annotations

import dataclasses
import functools
import json
import os
import typing

import requests


CLAUDE_MODEL_PREFIX: typing.Final[str] = "claude-"
_CLAUDE_HAIKU_PREFIX: typing.Final[str] = "claude-haiku-"

# Thinking counts too.
_CLAUDE_MAX_TOKENS: typing.Final[int] = 16_000
_CLAUDE_EFFORT: typing.Final[typing.Literal["medium"]] = "medium"
# Reading code for vulnerabilities can trip a safety classifier : a
# declined request then runs on the model Anthropic recommends for it.
# Haiku has no such fallback : there, a refusal ends the session.
_CLAUDE_FALLBACK_BETA: typing.Final[str] = "server-side-fallback-2026-07-01"
_CLAUDE_AUDIENCE: typing.Final[str] = "https://api.anthropic.com"
_GITHUB_OIDC_ENV: typing.Final[tuple[str, ...]] = (
    "ANTHROPIC_FEDERATION_RULE_ID",
    "ANTHROPIC_ORGANIZATION_ID",
    "ACTIONS_ID_TOKEN_REQUEST_URL",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
)


@dataclasses.dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    # raw JSON text, as the model wrote it
    arguments: str


@dataclasses.dataclass(frozen=True)
class Turn:
    """One reply of the model : tool calls to answer, or the final text."""

    content: str
    tool_calls: list[ToolCall]
    finish_reason: typing.Optional[str]
    # prompt_tokens ( cached included ), cached_tokens, completion_tokens,
    # reasoning_tokens : whichever the provider reports
    usage: dict[str, int]


class LlmError(RuntimeError):
    """The provider's SDK is missing, a call failed, or its reply is unusable."""


class Conversation(typing.Protocol):
    def next_turn(self, *, allow_tools: bool) -> Turn: ...
    def add_tool_result(self, call_id: str, content: str) -> None: ...


def is_claude(model: str) -> bool:
    return model.startswith(CLAUDE_MODEL_PREFIX)


def start_conversation(  # pylint: disable=too-many-arguments
    *,
    model: str,
    system: str,
    user: str,
    tool: dict[str, typing.Any],
    reply_schema: dict[str, typing.Any],
    timeout_seconds: float,
) -> Conversation:
    """A new conversation with ``model``. ``tool`` is ``{name, description,
    parameters}``, ``reply_schema`` the JSON schema of the final reply."""
    kind = ClaudeConversation if is_claude(model) else OpenAIConversation
    return kind(
        model=model, system=system, user=user, tool=tool,
        reply_schema=reply_schema, timeout_seconds=timeout_seconds,
    )


def missing_credentials(model: str) -> typing.Optional[str]:
    """Why ``model`` cannot be called, ``None`` when it can : the cheap check
    before a scan starts. No request is sent."""
    if not is_claude(model):
        if os.environ.get("OPENAI_API_KEY", "").strip():
            return None
        return "OPENAI_API_KEY not set in the environment. Export it or load it from a .env file first."
    try:
        client = _claude_client()
    except LlmError as exc:
        return str(exc)
    if client.api_key or client.auth_token or client.credentials:
        return None
    return "no Claude credentials. Set ANTHROPIC_API_KEY in the environment or in a .env file first."


# ---------------------------------------------------------------------------
# OpenAI.
# ---------------------------------------------------------------------------


class OpenAIConversation:
    def __init__(  # pylint: disable=too-many-arguments
        self,
        *,
        model: str,
        system: str,
        user: str,
        tool: dict[str, typing.Any],
        reply_schema: dict[str, typing.Any],
        timeout_seconds: float,
    ) -> None:
        # Lazy import so `import agent.loop` stays cheap and tolerates a
        # missing SDK ( same style launcher.py uses ).
        try:
            from openai import OpenAI  # pylint: disable=import-outside-toplevel
        except ImportError as exc:
            raise LlmError("openai SDK not installed. Run: pip install -r requirements.txt") from exc
        self._client = OpenAI(timeout=timeout_seconds)
        self._tools = [{"type": "function", "function": tool}]
        self._kwargs: dict[str, typing.Any] = {
            "model": model,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "LlmResponse", "schema": reply_schema, "strict": True},
            },
        }
        self._messages: list[dict[str, typing.Any]] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]

    def next_turn(self, *, allow_tools: bool) -> Turn:
        kwargs = {**self._kwargs, "messages": self._messages}
        if allow_tools:
            kwargs["tools"] = self._tools
        try:
            resp = self._client.chat.completions.create(**kwargs)
        except Exception as exc:
            raise LlmError(f"openai call failed: {exc}") from exc
        msg = resp.choices[0].message
        calls = [
            ToolCall(id=tc.id, name=tc.function.name, arguments=tc.function.arguments or "")
            for tc in (getattr(msg, "tool_calls", None) or [])
        ]
        if calls:
            # each `role=tool` message must point back at a tool_call id of
            # the assistant turn before it
            self._messages.append({
                "role": "assistant",
                "content": msg.content or "",
                "tool_calls": [
                    {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
                    for c in calls
                ],
            })
        return Turn(
            content=msg.content or "",
            tool_calls=calls,
            finish_reason=getattr(resp.choices[0], "finish_reason", None),
            usage=_openai_usage(getattr(resp, "usage", None)),
        )

    def add_tool_result(self, call_id: str, content: str) -> None:
        self._messages.append({"role": "tool", "tool_call_id": call_id, "content": content})


def _openai_usage(usage: typing.Any) -> dict[str, int]:
    """Defensive : any field may be missing ( older SDKs, other models )."""
    return _counts({
        "prompt_tokens": getattr(usage, "prompt_tokens", None),
        "cached_tokens": getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", None),
        "completion_tokens": getattr(usage, "completion_tokens", None),
        "reasoning_tokens": getattr(getattr(usage, "completion_tokens_details", None), "reasoning_tokens", None),
    })


# ---------------------------------------------------------------------------
# Claude.
# ---------------------------------------------------------------------------


class ClaudeConversation:
    def __init__(  # pylint: disable=too-many-arguments
        self,
        *,
        model: str,
        system: str,
        user: str,
        tool: dict[str, typing.Any],
        reply_schema: dict[str, typing.Any],
        timeout_seconds: float,
    ) -> None:
        self._client = _claude_client().with_options(timeout=timeout_seconds)
        self._kwargs: dict[str, typing.Any] = {
            "model": model,
            "max_tokens": _CLAUDE_MAX_TOKENS,
            "system": system,
            "tools": [{
                "name": tool["name"],
                "description": tool["description"],
                "input_schema": tool["parameters"],
            }],
            "output_config": {
                "effort": _CLAUDE_EFFORT,
                "format": {"type": "json_schema", "schema": reply_schema},
            },
            "cache_control": {"type": "ephemeral"},
        }
        if not model.startswith(_CLAUDE_HAIKU_PREFIX):
            self._kwargs |= {"betas": [_CLAUDE_FALLBACK_BETA], "fallbacks": "default"}
        self._messages: list[dict[str, typing.Any]] = [{"role": "user", "content": user}]
        self._results: list[dict[str, typing.Any]] = []

    def next_turn(self, *, allow_tools: bool) -> Turn:
        if self._results:
            # all the results of one turn go back in one message
            self._messages.append({"role": "user", "content": self._results})
            self._results = []
        try:
            resp = self._client.beta.messages.create(
                **self._kwargs,
                messages=self._messages,
                # The tools stay declared either way : a thinking block is
                # only valid with the very tools it was written with.
                tool_choice={"type": "auto" if allow_tools else "none"},
            )
        except Exception as exc:
            raise LlmError(f"claude call failed: {exc}") from exc
        if resp.stop_reason not in ("tool_use", "end_turn"):
            # cut short ( max_tokens ), declined ( refusal ) or off schema :
            # its tool calls and text are not to be used
            raise LlmError(f"claude stopped early: {resp.stop_reason}")
        calls = [
            ToolCall(id=b.id, name=b.name, arguments=json.dumps(b.input))
            for b in resp.content if b.type == "tool_use"
        ] if resp.stop_reason == "tool_use" else []
        if calls:
            # as is, thinking blocks included
            self._messages.append({"role": "assistant", "content": resp.content})
        texts = [b.text for b in resp.content if b.type == "text"]
        return Turn(
            # the final JSON is the last text block
            content=texts[-1] if texts else "",
            tool_calls=calls,
            finish_reason=resp.stop_reason,
            usage=_claude_usage(resp.usage),
        )

    def add_tool_result(self, call_id: str, content: str) -> None:
        self._results.append({"type": "tool_result", "tool_use_id": call_id, "content": content})


@functools.lru_cache(maxsize=1)
def _claude_client() -> typing.Any:
    """One client per process : it holds the short lived token, and a new one
    per session would exchange a new token per session."""
    try:
        import anthropic  # pylint: disable=import-outside-toplevel
        from anthropic.lib.credentials import WorkloadIdentityCredentials  # pylint: disable=import-outside-toplevel
    except ImportError as exc:
        raise LlmError("anthropic SDK not installed. Run: pip install -r requirements.txt") from exc
    if not all(os.environ.get(name) for name in _GITHUB_OIDC_ENV):
        return anthropic.Anthropic()
    return anthropic.Anthropic(credentials=WorkloadIdentityCredentials(
        identity_token_provider=_github_identity_token,
        federation_rule_id=os.environ["ANTHROPIC_FEDERATION_RULE_ID"],
        organization_id=os.environ["ANTHROPIC_ORGANIZATION_ID"],
        service_account_id=os.environ.get("ANTHROPIC_SERVICE_ACCOUNT_ID") or None,
        workspace_id=os.environ.get("ANTHROPIC_WORKSPACE_ID") or None,
    ))


def _github_identity_token() -> str:
    """A new identity token of this GitHub Actions job ( needs ``id-token: write`` )."""
    resp = requests.get(
        os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"],
        params={"audience": _CLAUDE_AUDIENCE},
        headers={"Authorization": f"Bearer {os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']}"},
        timeout=30,
    )
    resp.raise_for_status()
    return str(resp.json()["value"])


def _claude_usage(usage: typing.Any) -> dict[str, int]:
    """Claude counts the cached prompt tokens apart from the others."""
    cached = getattr(usage, "cache_read_input_tokens", None) or 0
    written = getattr(usage, "cache_creation_input_tokens", None) or 0
    fresh = getattr(usage, "input_tokens", None) or 0
    return _counts({
        "prompt_tokens": fresh + cached + written,
        "cached_tokens": cached,
        "completion_tokens": getattr(usage, "output_tokens", None),
    })


# ---------------------------------------------------------------------------
# Helpers.
# ---------------------------------------------------------------------------


def _counts(raw: dict[str, typing.Any]) -> dict[str, int]:
    return {name: value for name, value in raw.items() if isinstance(value, int)}
