"""The model behind the agent, behind a small interface so the loop can be tested with a fake.

`OpenAICompatLLM` speaks the OpenAI Chat Completions API. By default it points at Ollama's
OpenAI-compatible `/v1` endpoint; any compatible server works by changing `AGENT_BASE_URL`.
"""

import asyncio
import json
import os
from dataclasses import dataclass, field
from typing import Any, Protocol

from openai import AsyncOpenAI
from openai.types.chat import ChatCompletion

DEFAULT_BASE_URL = "http://127.0.0.1:11434/v1"
DEFAULT_MODEL = "qwen3.5:4b"


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] | None  # None when the model's JSON could not be used
    arguments_error: str | None = None


@dataclass(frozen=True)
class AssistantTurn:
    content: str
    tool_calls: tuple[ToolCall, ...] = ()
    # The assistant message exactly as it goes back into the conversation history.
    message: dict[str, Any] = field(default_factory=dict)


class LLM(Protocol):
    async def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> AssistantTurn:
        """One model turn: either text, or tool calls (possibly with some text)."""
        ...


def parse_arguments(raw: str | None) -> tuple[dict[str, Any] | None, str | None]:
    """Tool arguments arrive as a JSON string. Bad JSON is an error value, never an exception."""
    if not raw or not raw.strip():
        return {}, None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as e:
        return None, f"arguments are not valid JSON ({e.msg})"
    if not isinstance(value, dict):
        return None, f"arguments must be a JSON object, got {type(value).__name__}"
    return value, None


def parse_completion(completion: ChatCompletion) -> AssistantTurn:
    message = completion.choices[0].message
    content = message.content or ""
    calls: list[ToolCall] = []
    raw_calls: list[dict[str, Any]] = []
    for tc in message.tool_calls or []:
        if tc.type != "function":
            continue  # custom tool types are not used here
        arguments, error = parse_arguments(tc.function.arguments)
        calls.append(ToolCall(tc.id, tc.function.name, arguments, error))
        # Invalid JSON goes back into history as "{}": servers may reject past tool calls whose
        # arguments don't parse (a 400), and the model still sees the error in the tool result.
        history_args = tc.function.arguments if error is None else "{}"
        raw_calls.append(
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.function.name, "arguments": history_args},
            }
        )

    history_message: dict[str, Any] = {"role": "assistant", "content": content}
    if raw_calls:
        history_message["tool_calls"] = raw_calls
    return AssistantTurn(content=content, tool_calls=tuple(calls), message=history_message)


class SerializedLLM:
    """Lets one `chat` call through at a time (Slack: many conversations, one local model).

    The lock is held per model call, not per agent turn, so turns from different conversations
    interleave between steps and nobody waits for another user's whole turn or confirmation.
    """

    def __init__(self, llm: LLM) -> None:
        self._llm = llm
        self._lock = asyncio.Lock()

    async def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> AssistantTurn:
        async with self._lock:
            return await self._llm.chat(messages, tools)


class OpenAICompatLLM:
    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        timeout: float = 120,
        client: AsyncOpenAI | None = None,
    ) -> None:
        # `or`, not a get() default: an empty `AGENT_MODEL=` line must fall back too.
        self.model = model or os.environ.get("AGENT_MODEL") or DEFAULT_MODEL
        self.client = client or AsyncOpenAI(
            base_url=base_url or os.environ.get("AGENT_BASE_URL") or DEFAULT_BASE_URL,
            api_key="ollama",  # required by the SDK, ignored by Ollama
            timeout=timeout,
            max_retries=1,
        )

    async def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> AssistantTurn:
        params: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": 0,
            # Turns off qwen3.5 "thinking" on Ollama /v1: ~1.5 s instead of ~10 s per turn,
            # same tool calls in the smoke test. (`extra_body={"think": False}` has no effect.)
            "reasoning_effort": "none",
            "stream": False,
        }
        if tools:
            params["tools"] = tools
        # Messages and tools are plain dicts in OpenAI format, not the SDK's TypedDicts,
        # so the typed overloads can't match them.
        completion = await self.client.chat.completions.create(**params)  # type: ignore[call-overload]
        return parse_completion(completion)
