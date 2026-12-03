"""agent/llm.py: argument parsing, completion parsing and the request the client sends.

No network: `OpenAICompatLLM` always gets an injected fake client.
"""

from types import SimpleNamespace
from typing import Any, cast

import pytest
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletion

from agent.llm import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    AssistantTurn,
    OpenAICompatLLM,
    ToolCall,
    parse_arguments,
    parse_completion,
)

# --- helpers ---------------------------------------------------------------------------


def tool_call(call_id: str, name: str, arguments: str) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def completion(
    content: str | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
) -> ChatCompletion:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return ChatCompletion.model_validate(
        {
            "id": "chatcmpl-123",
            "object": "chat.completion",
            "created": 1764633600,
            "model": "qwen3.5:4b",
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls" if tool_calls else "stop",
                }
            ],
        }
    )


class FakeCompletions:
    def __init__(self, response: ChatCompletion) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> ChatCompletion:
        self.calls.append(kwargs)
        return self.response


def fake_client(response: ChatCompletion) -> tuple[AsyncOpenAI, FakeCompletions]:
    completions = FakeCompletions(response)
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return cast(AsyncOpenAI, client), completions


# --- parse_arguments -------------------------------------------------------------------


def test_parse_arguments_valid_object() -> None:
    assert parse_arguments('{"report_type": "mbr", "month": "2026-09"}') == (
        {"report_type": "mbr", "month": "2026-09"},
        None,
    )


@pytest.mark.parametrize("raw", [None, "", "   ", "\n\t"])
def test_parse_arguments_empty_means_no_arguments(raw: str | None) -> None:
    assert parse_arguments(raw) == ({}, None)


@pytest.mark.parametrize("raw", ['{"month": ', "{month: 2026-09}", "not json", "{'a': 1}"])
def test_parse_arguments_malformed_json_is_an_error_value(raw: str) -> None:
    arguments, error = parse_arguments(raw)
    assert arguments is None
    assert error is not None
    assert error.startswith("arguments are not valid JSON (")


@pytest.mark.parametrize(
    ("raw", "type_name"),
    [("[1, 2]", "list"), ('"mbr"', "str"), ("42", "int"), ("1.5", "float"), ("null", "NoneType")],
)
def test_parse_arguments_non_object_is_an_error_value(raw: str, type_name: str) -> None:
    arguments, error = parse_arguments(raw)
    assert arguments is None
    assert error == f"arguments must be a JSON object, got {type_name}"


# --- parse_completion ------------------------------------------------------------------


def test_parse_completion_text_only() -> None:
    turn = parse_completion(completion("I can make a monthly business review."))

    assert turn.content == "I can make a monthly business review."
    assert turn.tool_calls == ()
    assert turn.message == {
        "role": "assistant",
        "content": "I can make a monthly business review.",
    }
    assert "tool_calls" not in turn.message


def test_parse_completion_none_content_becomes_empty_string() -> None:
    turn = parse_completion(completion(None))

    assert turn.content == ""
    assert turn.message == {"role": "assistant", "content": ""}


def test_parse_completion_one_tool_call() -> None:  # AC-1.1
    raw = '{"report_type": "mbr", "month": "2026-09"}'
    turn = parse_completion(completion(None, [tool_call("call_1", "generate_report", raw)]))

    assert turn.content == ""
    assert turn.tool_calls == (
        ToolCall("call_1", "generate_report", {"report_type": "mbr", "month": "2026-09"}, None),
    )
    assert turn.message == {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "generate_report", "arguments": raw},
            }
        ],
    }


def test_parse_completion_keeps_text_alongside_tool_calls() -> None:
    turn = parse_completion(
        completion("Checking.", [tool_call("call_1", "list_report_types", "{}")])
    )

    assert turn.content == "Checking."
    assert turn.message["content"] == "Checking."
    assert turn.tool_calls == (ToolCall("call_1", "list_report_types", {}, None),)


def test_parse_completion_two_tool_calls_keep_order() -> None:
    turn = parse_completion(
        completion(
            None,
            [
                tool_call("call_a", "report_status", '{"month": "2026-09"}'),
                tool_call("call_b", "list_report_types", ""),
            ],
        )
    )

    assert [(c.id, c.name, c.arguments) for c in turn.tool_calls] == [
        ("call_a", "report_status", {"month": "2026-09"}),
        ("call_b", "list_report_types", {}),
    ]
    assert [tc["id"] for tc in turn.message["tool_calls"]] == ["call_a", "call_b"]
    assert [tc["function"]["arguments"] for tc in turn.message["tool_calls"]] == [
        '{"month": "2026-09"}',
        "",
    ]


def test_parse_completion_malformed_arguments_do_not_raise() -> None:  # AC-1.2
    raw = '{"month": "2026-09"'
    turn = parse_completion(
        completion(
            None,
            [
                tool_call("call_bad", "generate_report", raw),
                tool_call("call_ok", "list_report_types", "{}"),
            ],
        )
    )

    bad, ok = turn.tool_calls
    assert bad.id == "call_bad"
    assert bad.name == "generate_report"
    assert bad.arguments is None
    assert bad.arguments_error is not None
    assert bad.arguments_error.startswith("arguments are not valid JSON")
    assert ok == ToolCall("call_ok", "list_report_types", {}, None)
    # History keeps the call id (the tool result references it) but replaces the invalid
    # JSON with "{}": servers may reject past tool calls whose arguments don't parse.
    assert turn.message["tool_calls"][0] == {
        "id": "call_bad",
        "type": "function",
        "function": {"name": "generate_report", "arguments": "{}"},
    }


# --- OpenAICompatLLM.chat --------------------------------------------------------------

TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_report_types",
            "description": "List report types.",
            "parameters": {"type": "object", "properties": {}},
        },
    }
]


async def test_chat_sends_expected_request_and_parses_reply() -> None:
    response = completion(None, [tool_call("call_1", "list_report_types", "{}")])
    client, completions = fake_client(response)
    llm = OpenAICompatLLM(model="test-model", client=client)
    messages = [{"role": "user", "content": "what reports can you make?"}]

    turn = await llm.chat(messages, TOOLS)

    assert len(completions.calls) == 1
    kwargs = completions.calls[0]
    assert kwargs["model"] == "test-model"
    assert kwargs["messages"] == messages
    assert kwargs["temperature"] == 0
    assert kwargs["reasoning_effort"] == "none"
    assert kwargs["stream"] is False
    assert kwargs["tools"] == TOOLS
    assert isinstance(turn, AssistantTurn)
    assert turn == parse_completion(response)
    assert turn.tool_calls == (ToolCall("call_1", "list_report_types", {}, None),)


async def test_chat_omits_tools_when_empty() -> None:
    client, completions = fake_client(completion("hello"))
    llm = OpenAICompatLLM(model="test-model", client=client)

    turn = await llm.chat([{"role": "user", "content": "hi"}], [])

    assert "tools" not in completions.calls[0]
    assert turn.content == "hello"


# --- model selection -------------------------------------------------------------------


def test_explicit_model_wins_over_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_MODEL", "env-model")
    client, _ = fake_client(completion("x"))
    assert OpenAICompatLLM(model="explicit-model", client=client).model == "explicit-model"


def test_model_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_MODEL", "env-model")
    client, _ = fake_client(completion("x"))
    assert OpenAICompatLLM(client=client).model == "env-model"


def test_model_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_MODEL", raising=False)
    client, _ = fake_client(completion("x"))
    llm = OpenAICompatLLM(client=client)
    assert llm.model == DEFAULT_MODEL == "qwen3.5:4b"
    assert llm.client is client


def test_empty_env_vars_fall_back_to_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """`AGENT_MODEL=` in a dotenv file must not send an empty model name."""
    monkeypatch.setenv("AGENT_MODEL", "")
    monkeypatch.setenv("AGENT_BASE_URL", "")
    llm = OpenAICompatLLM()  # real client object; constructing it does not connect
    assert llm.model == DEFAULT_MODEL
    assert str(llm.client.base_url).rstrip("/") == DEFAULT_BASE_URL


async def test_env_model_is_sent_in_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_MODEL", "env-model")
    client, completions = fake_client(completion("x"))
    await OpenAICompatLLM(client=client).chat([{"role": "user", "content": "hi"}], [])
    assert completions.calls[0]["model"] == "env-model"
