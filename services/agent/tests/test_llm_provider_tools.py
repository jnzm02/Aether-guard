"""
Tests for LLMProvider.generate_with_tools — native tool calling for Anthropic
and OpenAI, normalised to ToolCall / ToolTurn. The SDK clients are mocked but
return real SDK response types, so parsing is exercised against the real shapes.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from anthropic.types import Message
from openai.types.chat import ChatCompletion

from llm_provider import AnthropicProvider, OpenAIProvider, ToolResult

TOOLS = [{
    "name": "search_logs",
    "description": "Read logs.",
    "input_schema": {"type": "object", "properties": {"service": {"type": "string"}},
                     "required": ["service"]},
}]


def _anthropic(response: Message) -> AnthropicProvider:
    p = AnthropicProvider.__new__(AnthropicProvider)
    p.model = "claude-test"
    p.client = MagicMock()
    p.client.messages.create = AsyncMock(return_value=response)
    return p


def _openai(response: ChatCompletion) -> OpenAIProvider:
    p = OpenAIProvider.__new__(OpenAIProvider)
    p.model = "gpt-test"
    p.client = MagicMock()
    p.client.chat.completions.create = AsyncMock(return_value=response)
    return p


# ─────────────────────────────────────────────────────────────────────────────
# Anthropic
# ─────────────────────────────────────────────────────────────────────────────

ANTHROPIC_TOOL_USE = Message.model_validate({
    "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-test",
    "content": [
        {"type": "text", "text": "Let me check the logs."},
        {"type": "tool_use", "id": "toolu_1", "name": "search_logs",
         "input": {"service": "target-service"}},
    ],
    "stop_reason": "tool_use", "stop_sequence": None,
    "usage": {"input_tokens": 100, "output_tokens": 20},
})


@pytest.mark.asyncio
async def test_anthropic_tool_use_is_normalised():
    p = _anthropic(ANTHROPIC_TOOL_USE)
    turn = await p.generate_with_tools("sys", [p.user_message("hi")], TOOLS)

    assert turn.stop_reason == "tool_use"
    assert turn.text == "Let me check the logs."
    assert len(turn.tool_calls) == 1
    call = turn.tool_calls[0]
    assert (call.id, call.name, call.arguments) == ("toolu_1", "search_logs",
                                                    {"service": "target-service"})
    assert call.parse_error is None
    assert turn.usage == {"input_tokens": 100, "output_tokens": 20}

    # Assistant content is sent back unchanged (both blocks).
    types = [b["type"] for b in turn.assistant_message["content"]]
    assert types == ["text", "tool_use"]

    kwargs = p.client.messages.create.await_args.kwargs
    assert kwargs["system"] == "sys"
    assert kwargs["tools"][0]["input_schema"] == TOOLS[0]["input_schema"]


@pytest.mark.asyncio
async def test_anthropic_end_turn():
    msg = Message.model_validate({
        "id": "m", "type": "message", "role": "assistant", "model": "claude-test",
        "content": [{"type": "text", "text": '{"action": "IGNORE"}'}],
        "stop_reason": "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    })
    turn = await _anthropic(msg).generate_with_tools("s", [], TOOLS)
    assert turn.stop_reason == "end_turn"
    assert turn.tool_calls == []
    assert turn.text == '{"action": "IGNORE"}'


def test_anthropic_tool_results_in_single_user_message():
    p = _anthropic(ANTHROPIC_TOOL_USE)
    msgs = p.tool_results_messages([ToolResult("toolu_1", "{}"),
                                    ToolResult("toolu_2", "boom", is_error=True)])
    assert len(msgs) == 1 and msgs[0]["role"] == "user"
    blocks = msgs[0]["content"]
    assert blocks[0] == {"type": "tool_result", "tool_use_id": "toolu_1", "content": "{}"}
    assert blocks[1]["is_error"] is True


# ─────────────────────────────────────────────────────────────────────────────
# OpenAI
# ─────────────────────────────────────────────────────────────────────────────

def _completion(message: dict, finish_reason: str) -> ChatCompletion:
    return ChatCompletion.model_validate({
        "id": "c", "object": "chat.completion", "created": 0, "model": "gpt-test",
        "choices": [{"index": 0, "finish_reason": finish_reason, "message": message}],
        "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
    })


@pytest.mark.asyncio
async def test_openai_function_call_is_normalised():
    p = _openai(_completion({
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "call_1", "type": "function",
                        "function": {"name": "search_logs",
                                     "arguments": '{"service": "target-service"}'}}],
    }, "tool_calls"))
    turn = await p.generate_with_tools("sys", [p.user_message("hi")], TOOLS)

    assert turn.stop_reason == "tool_use"
    call = turn.tool_calls[0]
    assert (call.id, call.name, call.arguments) == ("call_1", "search_logs",
                                                    {"service": "target-service"})
    assert turn.usage == {"input_tokens": 50, "output_tokens": 10}
    assert turn.assistant_message["tool_calls"][0]["id"] == "call_1"

    kwargs = p.client.chat.completions.create.await_args.kwargs
    assert kwargs["messages"][0] == {"role": "system", "content": "sys"}
    assert kwargs["tools"][0]["function"]["parameters"] == TOOLS[0]["input_schema"]


@pytest.mark.asyncio
async def test_openai_invalid_arguments_flagged_not_raised():
    p = _openai(_completion({
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "call_1", "type": "function",
                        "function": {"name": "search_logs", "arguments": "{not json"}}],
    }, "tool_calls"))
    turn = await p.generate_with_tools("sys", [], TOOLS)
    assert turn.tool_calls[0].arguments == {}
    assert "invalid JSON" in turn.tool_calls[0].parse_error


@pytest.mark.asyncio
async def test_openai_stop_and_length():
    p = _openai(_completion({"role": "assistant", "content": "done"}, "stop"))
    turn = await p.generate_with_tools("s", [], TOOLS)
    assert turn.stop_reason == "end_turn" and turn.text == "done"
    assert "tool_calls" not in turn.assistant_message

    p2 = _openai(_completion({"role": "assistant", "content": "cut"}, "length"))
    assert (await p2.generate_with_tools("s", [], TOOLS)).stop_reason == "max_tokens"


def test_openai_tool_results_one_message_per_call():
    p = _openai(_completion({"role": "assistant", "content": "x"}, "stop"))
    msgs = p.tool_results_messages([ToolResult("a", "1"), ToolResult("b", "bad", True)])
    assert msgs == [{"role": "tool", "tool_call_id": "a", "content": "1"},
                    {"role": "tool", "tool_call_id": "b", "content": "ERROR: bad"}]


@pytest.mark.asyncio
async def test_generate_unchanged_for_existing_callers():
    """generate() keeps its old contract (rule-engine / single-call path)."""
    msg = Message.model_validate({
        "id": "m", "type": "message", "role": "assistant", "model": "claude-test",
        "content": [{"type": "text", "text": "hello"}],
        "stop_reason": "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    })
    p = _anthropic(msg)
    assert await p.generate("s", "u") == "hello"
    assert "tools" not in p.client.messages.create.await_args.kwargs
