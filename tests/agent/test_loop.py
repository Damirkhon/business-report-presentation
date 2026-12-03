"""agent/loop.py: the model ⇄ tools loop, step limit, history trimming and the system prompt.

No Docker, no network: the model is a `ScriptedLLM` whose turns are built through
`agent.llm.parse_completion` (so they look exactly like real ones), and tool execution is
stubbed at `agent.loop.execute_tool` except where a real, DB-free tool is used on purpose.
"""

import asyncio
import json
import types
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any

import httpx2
import openai
import pytest
from openai.types.chat import ChatCompletion

import pipeline
from agent.llm import AssistantTurn, ToolCall, parse_completion
from agent.loop import (
    EMPTY_REPLY,
    MAX_HISTORY,
    MAX_STEPS,
    MODEL_UNAVAILABLE_REPLY,
    STEP_LIMIT_REPLY,
    Conversation,
    month_names,
    run_agent,
    system_prompt,
    trim_history,
)
from agent.tools import TOOL_SCHEMAS, ToolContext
from reports import REPORTS

TODAY = date(2026, 12, 2)

# --- fakes -----------------------------------------------------------------------------


def turn(content: str | None = None, *calls: tuple[str, str, str]) -> AssistantTurn:
    """An assistant turn as the real client produces it: (id, name, JSON arguments) per call."""
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = [
            {"id": cid, "type": "function", "function": {"name": name, "arguments": args}}
            for cid, name, args in calls
        ]
    completion = ChatCompletion.model_validate(
        {
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 1764633600,
            "model": "qwen3.5:4b",
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls" if calls else "stop",
                }
            ],
        }
    )
    return parse_completion(completion)


class ScriptedLLM:
    """Implements the `LLM` protocol from a queue of turns; records every request."""

    def __init__(
        self,
        turns: list[AssistantTurn] | None = None,
        *,
        forever: Callable[[int], AssistantTurn] | None = None,
        error: BaseException | None = None,
    ) -> None:
        self.turns = list(turns or [])
        self.forever = forever
        self.error = error
        self.requests: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]] = []

    @property
    def calls(self) -> int:
        return len(self.requests)

    async def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> AssistantTurn:
        self.requests.append((list(messages), tools))
        if self.error is not None:
            raise self.error
        if self.turns:
            return self.turns.pop(0)
        if self.forever is not None:
            return self.forever(len(self.requests))
        raise AssertionError("ScriptedLLM ran out of turns")


class FakeTools:
    """Replaces `agent.loop.execute_tool`: records calls, returns preset results by tool name."""

    def __init__(self, results: dict[str, dict[str, Any]] | None = None) -> None:
        self.results = results or {}
        self.calls: list[ToolCall] = []

    async def __call__(self, call: ToolCall, ctx: ToolContext) -> dict[str, Any]:
        self.calls.append(call)
        return self.results.get(call.name, {"ok": True, "call": call.id})


class NoJobs:
    def submit(self, run: pipeline.Run) -> None:
        raise AssertionError("no job should be submitted")


async def never_confirm(question: str) -> bool:
    raise AssertionError("confirm should not be called")


@pytest.fixture
def ctx() -> ToolContext:
    return ToolContext(jobs=NoJobs(), confirm=never_confirm, today=lambda: TODAY)


@pytest.fixture
def tools(monkeypatch: pytest.MonkeyPatch) -> FakeTools:
    fake = FakeTools()
    monkeypatch.setattr("agent.loop.execute_tool", fake)
    return fake


def roles(messages: list[dict[str, Any]]) -> list[str]:
    return [m["role"] for m in messages]


# --- AC-5.1: tool call → result fed back → final text ----------------------------------


async def test_tool_result_is_fed_back_and_final_text_returned(
    ctx: ToolContext, tools: FakeTools
) -> None:
    tools.results["get_report_status"] = {"status": "succeeded", "month": "2026-09"}
    first = turn(
        None, ("call_a", "get_report_status", '{"report_type": "mbr", "month": "2026-09"}')
    )
    llm = ScriptedLLM([first, turn("  The September report succeeded.  ")])
    conv = Conversation()

    reply = await run_agent(conv, "status of september?", ctx, llm)

    assert reply == "The September report succeeded."
    assert llm.calls == 2
    assert [c.id for c in tools.calls] == ["call_a"]
    assert tools.calls[0].arguments == {"report_type": "mbr", "month": "2026-09"}

    assert roles(conv.messages) == ["user", "assistant", "tool", "assistant"]
    assert conv.messages[0] == {"role": "user", "content": "status of september?"}
    assert conv.messages[1] == first.message
    assert conv.messages[1]["tool_calls"][0]["id"] == "call_a"
    tool_msg = conv.messages[2]
    assert tool_msg["tool_call_id"] == "call_a"
    assert json.loads(tool_msg["content"]) == {"status": "succeeded", "month": "2026-09"}
    assert conv.messages[3]["content"] == "  The September report succeeded.  "
    assert "tool_calls" not in conv.messages[3]

    second_request, _ = llm.requests[1]
    assert second_request[1:] == conv.messages[:3]


async def test_each_call_gets_fresh_system_prompt_and_tool_schemas(
    ctx: ToolContext, tools: FakeTools
) -> None:
    days = iter([date(2026, 12, 2), date(2027, 1, 15)])
    ctx.today = lambda: next(days)
    llm = ScriptedLLM([turn(None, ("c1", "list_report_types", "{}")), turn("done")])
    conv = Conversation()

    await run_agent(conv, "hi", ctx, llm)

    first, second = llm.requests
    assert first[0][0] == {"role": "system", "content": system_prompt(date(2026, 12, 2))}
    assert second[0][0] == {"role": "system", "content": system_prompt(date(2027, 1, 15))}
    assert first[0][1:] == [{"role": "user", "content": "hi"}]
    assert first[1] is TOOL_SCHEMAS and second[1] is TOOL_SCHEMAS
    assert all(m["role"] != "system" for m in conv.messages)


async def test_history_carries_over_between_user_messages(
    ctx: ToolContext, tools: FakeTools
) -> None:
    llm = ScriptedLLM([turn("first answer"), turn("second answer")])
    conv = Conversation()

    assert await run_agent(conv, "one", ctx, llm) == "first answer"
    assert await run_agent(conv, "two", ctx, llm) == "second answer"

    assert [m["content"] for m in conv.messages] == ["one", "first answer", "two", "second answer"]
    assert llm.requests[1][0][1:] == conv.messages[:3]


async def test_through_real_list_report_types(ctx: ToolContext) -> None:
    """No stub: the real tool needs no DB, so its output must reach the model verbatim."""
    llm = ScriptedLLM([turn(None, ("call_r", "list_report_types", "")), turn("We have MBR.")])
    conv = Conversation()

    assert await run_agent(conv, "what can you make?", ctx, llm) == "We have MBR."

    tool_msg = conv.messages[2]
    assert tool_msg["role"] == "tool" and tool_msg["tool_call_id"] == "call_r"
    listed = json.loads(tool_msg["content"])["report_types"]
    assert [r["key"] for r in listed] == list(REPORTS)
    assert llm.requests[1][0][-1] == tool_msg


async def test_tool_error_from_real_dispatch_is_fed_back(ctx: ToolContext) -> None:
    llm = ScriptedLLM([turn(None, ("call_x", "drop_tables", "{}")), turn("I can't do that.")])
    conv = Conversation()

    await run_agent(conv, "drop it", ctx, llm)

    assert "unknown tool 'drop_tables'" in json.loads(conv.messages[2]["content"])["error"]


# --- AC-5.2: step limit ----------------------------------------------------------------


async def test_step_limit(ctx: ToolContext, tools: FakeTools) -> None:
    llm = ScriptedLLM(forever=lambda n: turn(None, (f"call_{n}", "list_report_types", "{}")))
    conv = Conversation()

    reply = await run_agent(conv, "loop forever", ctx, llm)

    assert reply == STEP_LIMIT_REPLY
    assert llm.calls == MAX_STEPS
    assert len(tools.calls) == MAX_STEPS
    assert roles(conv.messages) == ["user"] + ["assistant", "tool"] * MAX_STEPS + ["assistant"]
    assert conv.messages[-2]["tool_call_id"] == f"call_{MAX_STEPS}"
    assert conv.messages[-1] == {"role": "assistant", "content": STEP_LIMIT_REPLY}


async def test_answer_on_last_allowed_step_is_returned(ctx: ToolContext, tools: FakeTools) -> None:
    calls = [turn(None, (f"c{i}", "list_report_types", "{}")) for i in range(MAX_STEPS - 1)]
    llm = ScriptedLLM([*calls, turn("finally")])

    assert await run_agent(Conversation(), "go", ctx, llm) == "finally"
    assert llm.calls == MAX_STEPS


# --- AC-5.3: several tool calls in one message -----------------------------------------


async def test_multiple_tool_calls_in_one_turn(ctx: ToolContext, tools: FakeTools) -> None:
    tools.results = {"list_report_types": {"n": 1}, "list_recent_reports": {"n": 2}}
    both = turn(
        "Let me check.",
        ("call_1", "list_report_types", "{}"),
        ("call_2", "list_recent_reports", '{"limit": 3}'),
    )
    llm = ScriptedLLM([both, turn("Here you go.")])
    conv = Conversation()

    assert await run_agent(conv, "overview", ctx, llm) == "Here you go."

    assert [(c.id, c.name) for c in tools.calls] == [
        ("call_1", "list_report_types"),
        ("call_2", "list_recent_reports"),
    ]
    assert roles(conv.messages) == ["user", "assistant", "tool", "tool", "assistant"]
    assert [m["tool_call_id"] for m in conv.messages[2:4]] == ["call_1", "call_2"]
    assert [json.loads(m["content"]) for m in conv.messages[2:4]] == [{"n": 1}, {"n": 2}]
    assert llm.requests[1][0][1:] == conv.messages[:4]


# --- on_tool_call callback -------------------------------------------------------------


async def test_on_tool_call_invoked_per_call_in_order(ctx: ToolContext, tools: FakeTools) -> None:
    seen: list[str] = []
    llm = ScriptedLLM(
        [
            turn(None, ("a", "list_report_types", "{}"), ("b", "list_recent_reports", "{}")),
            turn(None, ("c", "list_report_types", "{}")),
            turn("ok"),
        ]
    )

    await run_agent(Conversation(), "x", ctx, llm, on_tool_call=lambda c: seen.append(c.id))

    assert seen == ["a", "b", "c"]
    assert [c.id for c in tools.calls] == seen


async def test_on_tool_call_is_optional(ctx: ToolContext, tools: FakeTools) -> None:
    llm = ScriptedLLM([turn(None, ("a", "list_report_types", "{}")), turn("ok")])
    assert await run_agent(Conversation(), "x", ctx, llm, on_tool_call=None) == "ok"


# --- empty reply, model unavailable ----------------------------------------------------


@pytest.mark.parametrize("content", [None, "", "   \n"])
async def test_empty_final_content(ctx: ToolContext, tools: FakeTools, content: str | None) -> None:
    final = turn(content)
    conv = Conversation()

    assert await run_agent(conv, "?", ctx, ScriptedLLM([final])) == EMPTY_REPLY
    assert conv.messages == [{"role": "user", "content": "?"}, final.message]


@pytest.mark.parametrize(
    "error",
    [
        openai.APIConnectionError(request=httpx2.Request("POST", "http://x")),
        openai.APITimeoutError(request=httpx2.Request("POST", "http://x")),
    ],
)
async def test_model_unavailable(ctx: ToolContext, tools: FakeTools, error: Exception) -> None:
    conv = Conversation()

    reply = await run_agent(conv, "hello", ctx, ScriptedLLM(error=error))

    assert reply == MODEL_UNAVAILABLE_REPLY
    assert conv.messages == [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": MODEL_UNAVAILABLE_REPLY},
    ]


async def test_model_unavailable_mid_exchange_keeps_history_well_formed(
    ctx: ToolContext, tools: FakeTools
) -> None:
    class FailsSecond(ScriptedLLM):
        async def chat(
            self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
        ) -> AssistantTurn:
            if self.calls == 1:
                self.error = openai.APITimeoutError(request=httpx2.Request("POST", "http://x"))
            return await super().chat(messages, tools)

    llm = FailsSecond([turn(None, ("a", "list_report_types", "{}"))])
    conv = Conversation()

    assert await run_agent(conv, "hi", ctx, llm) == MODEL_UNAVAILABLE_REPLY
    assert roles(conv.messages) == ["user", "assistant", "tool", "assistant"]
    assert conv.messages[-1]["content"] == MODEL_UNAVAILABLE_REPLY


async def test_non_openai_exception_propagates(ctx: ToolContext, tools: FakeTools) -> None:
    with pytest.raises(ValueError, match="bug"):
        await run_agent(Conversation(), "hi", ctx, ScriptedLLM(error=ValueError("bug")))


# --- tool message serialization --------------------------------------------------------


async def test_tool_result_json_keeps_non_ascii_and_stringifies_other_values(
    ctx: ToolContext, tools: FakeTools
) -> None:
    tools.results["list_report_types"] = {
        "title": "Обзор — März",
        "month": date(2026, 9, 1),
        "revenue": Decimal("1234.50"),
    }
    llm = ScriptedLLM([turn(None, ("a", "list_report_types", "{}")), turn("ok")])
    conv = Conversation()

    await run_agent(conv, "x", ctx, llm)

    content = conv.messages[2]["content"]
    assert "Обзор — März" in content  # ensure_ascii=False
    assert json.loads(content) == {
        "title": "Обзор — März",
        "month": "2026-09-01",
        "revenue": "1234.50",
    }


# --- AC-5.4: trim_history --------------------------------------------------------------


def user(text: str = "u") -> dict[str, Any]:
    return {"role": "user", "content": text}


def say(text: str = "a") -> dict[str, Any]:
    return {"role": "assistant", "content": text}


def asks(*ids: str) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": i, "type": "function", "function": {"name": "t", "arguments": "{}"}} for i in ids
        ],
    }


def result(call_id: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "content": "{}"}


def assert_well_formed(messages: list[dict[str, Any]]) -> None:
    """Starts at a user message and every tool result follows its own tool-call message."""
    assert messages[0]["role"] == "user"
    pending: set[str] = set()
    for m in messages:
        if m["role"] == "tool":
            assert m["tool_call_id"] in pending
            pending.discard(m["tool_call_id"])
        elif "tool_calls" in m:
            pending = {c["id"] for c in m["tool_calls"]}


def test_trim_under_limit_is_unchanged() -> None:
    messages = [result("orphan"), user(), say()]  # not even checked when short enough
    assert trim_history(messages, 3) == messages
    assert trim_history([], 5) == []


def test_trim_over_limit_starts_at_a_user_message() -> None:
    messages = [
        user("1"),
        asks("a"),
        result("a"),
        say("x"),
        user("2"),
        asks("b", "c"),
        result("b"),
        result("c"),
        say("y"),
        user("3"),
        say("z"),
    ]
    # Windows starting on a tool result or a tool-call message must move forward.
    for limit in range(1, len(messages)):
        kept = trim_history(messages, limit)
        assert kept == messages[len(messages) - len(kept) :]
        assert_well_formed(kept)
    assert trim_history(messages, 9) == messages[4:]  # window starts at result("a")
    assert trim_history(messages, 6) == messages[9:]  # window starts at asks("b", "c")
    assert trim_history(messages, 7) == messages[4:]  # window starts exactly at user("2")


def test_trim_window_without_user_keeps_latest_turn_whole() -> None:
    long_turn = [user("go")] + [m for i in range(5) for m in (asks(f"c{i}"), result(f"c{i}"))]
    messages = [user("old"), say("old answer"), *long_turn]

    kept = trim_history(messages, 4)

    assert kept == long_turn  # longer than the limit, but never cut mid-exchange
    assert_well_formed(kept)


async def test_run_agent_trims_before_appending_new_message(
    ctx: ToolContext, tools: FakeTools
) -> None:
    old = [user(f"q{i}") if i % 2 == 0 else say(f"a{i}") for i in range(MAX_HISTORY + 5)]
    expected_kept = trim_history(list(old), MAX_HISTORY)
    assert expected_kept[0]["role"] == "user" and len(expected_kept) < len(old)
    conv = Conversation(messages=list(old))
    llm = ScriptedLLM([turn("fresh")])

    await run_agent(conv, "new question", ctx, llm)

    n = len(expected_kept)
    assert conv.messages[:n] == expected_kept
    assert conv.messages[n:] == [user("new question"), turn("fresh").message]
    assert llm.requests[0][0][1:] == [*expected_kept, user("new question")]


# --- month_names / system_prompt -------------------------------------------------------


def test_month_names_december() -> None:
    names = month_names(date(2026, 12, 2))
    assert len(names) == 12
    assert names["December"] == "2025-12"
    assert names["November"] == "2026-11"
    assert names["January"] == "2026-01"
    assert list(names.items())[:2] == [("November", "2026-11"), ("October", "2026-10")]
    assert list(names)[-1] == "December"
    assert list(names.values()) == sorted(names.values(), reverse=True)


def test_month_names_across_year_boundary() -> None:
    names = month_names(date(2027, 1, 15))
    assert len(names) == 12
    assert names["December"] == "2026-12"
    assert names["January"] == "2026-01"
    assert next(iter(names)) == "December"


def test_system_prompt() -> None:
    prompt = system_prompt(date(2026, 12, 2))
    assert "2026-12-02" in prompt
    assert "2019-01" in prompt
    assert "2026-11" in prompt
    assert "December = 2025-12" in prompt
    assert '"Last month" means 2026-11' in prompt
    # Report types come from the registry (D10); rules added after the Phase 3 baseline eval.
    assert "Business Review (report_type mbr)" in prompt
    assert ".." not in prompt
    assert "ask which month" in prompt
    assert '"December 2026" is 2026-12' in prompt  # a year the user gives is kept (Phase 4)
    assert "regenerate=true straight away" in prompt


def test_system_prompt_uses_the_only_type_as_default(monkeypatch: pytest.MonkeyPatch) -> None:
    import reports

    only_mbr = {"mbr": reports.REPORTS["mbr"]}
    monkeypatch.setattr(reports, "REPORTS", only_mbr)
    monkeypatch.setattr("agent.loop.REPORTS", only_mbr)

    prompt = system_prompt(date(2026, 12, 2))

    assert "did not name a report type, use Business Review" in prompt


def test_system_prompt_asks_for_the_type_when_several_exist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import reports

    second = types.SimpleNamespace(key="zzz", title="Zzz Review", description="Zzz.")
    monkeypatch.setitem(reports.REPORTS, "zzz", second)

    prompt = system_prompt(date(2026, 12, 2))

    assert "Zzz Review (report_type zzz): Zzz" in prompt
    assert "did not name a report type, ask which one" in prompt


# --- history survives abnormal exits; only "unreachable" errors are masked --------------

PRIOR = [
    {"role": "user", "content": "hi"},
    {"role": "assistant", "content": "hello"},
]


def _http_error(cls: type[openai.APIStatusError], status: int) -> openai.APIStatusError:
    request = httpx2.Request("POST", "http://x/v1/chat/completions")
    return cls("boom", response=httpx2.Response(status, request=request), body=None)


async def test_bad_request_propagates_and_history_is_untouched(ctx: ToolContext) -> None:
    """A 400 means our request is wrong (a bug); it must not look like "model unavailable"."""
    conversation = Conversation(messages=list(PRIOR))
    llm = ScriptedLLM(error=_http_error(openai.BadRequestError, 400))

    with pytest.raises(openai.BadRequestError):
        await run_agent(conversation, "status?", ctx, llm)
    assert conversation.messages == PRIOR


@pytest.mark.parametrize(
    ("cls", "status"),
    [
        (openai.InternalServerError, 500),
        (openai.NotFoundError, 404),  # model not pulled
        (openai.RateLimitError, 429),
    ],
)
async def test_server_side_errors_mean_model_unavailable(
    ctx: ToolContext, cls: type[openai.APIStatusError], status: int
) -> None:
    conversation = Conversation()
    llm = ScriptedLLM(error=_http_error(cls, status))

    assert await run_agent(conversation, "status?", ctx, llm) == MODEL_UNAVAILABLE_REPLY
    assert roles(conversation.messages) == ["user", "assistant"]


async def test_cancel_mid_tool_loop_leaves_history_untouched(
    ctx: ToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ctrl-C between a tool call and its result must not leave calls without results."""

    async def cancelled(call: ToolCall, ctx: ToolContext) -> dict[str, Any]:
        raise asyncio.CancelledError

    monkeypatch.setattr("agent.loop.execute_tool", cancelled)
    conversation = Conversation(messages=list(PRIOR))
    llm = ScriptedLLM([turn(None, ("c1", "list_report_types", "{}"))])

    with pytest.raises(asyncio.CancelledError):
        await run_agent(conversation, "what reports?", ctx, llm)
    assert conversation.messages == PRIOR


async def test_failing_trace_callback_leaves_history_untouched(
    ctx: ToolContext, tools: FakeTools
) -> None:
    def broken(call: ToolCall) -> None:
        raise RuntimeError("terminal closed")

    conversation = Conversation(messages=list(PRIOR))
    llm = ScriptedLLM([turn(None, ("c1", "list_report_types", "{}"))])

    with pytest.raises(RuntimeError):
        await run_agent(conversation, "what reports?", ctx, llm, on_tool_call=broken)
    assert conversation.messages == PRIOR


def test_trim_history_without_any_user_message_is_empty() -> None:
    orphans = [
        {"role": "tool", "tool_call_id": "c1", "content": "{}"},
        {"role": "assistant", "content": "x"},
        {"role": "assistant", "content": "y"},
    ]
    assert trim_history(orphans, 2) == []
