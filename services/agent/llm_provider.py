"""
LLM Provider Abstraction Layer for Aether-Guard Agent

Supports multiple LLM providers (Anthropic Claude, OpenAI GPT) through a unified interface.
Provider selection is controlled via the LLM_PROVIDER environment variable.

Environment variables:
  LLM_PROVIDER=anthropic|openai  (default: anthropic)

  For Anthropic:
    ANTHROPIC_API_KEY=sk-ant-...
    CLAUDE_MODEL=claude-sonnet-4-5-20250929

  For OpenAI:
    OPENAI_API_KEY=sk-...
    OPENAI_MODEL=gpt-4-turbo

Design:
  - Abstract base class (LLMProvider) defines common interface
  - Concrete implementations for each provider
  - Factory function creates appropriate provider based on env vars
  - All providers return raw text responses (caller handles JSON parsing)
  - generate_with_tools() adds native tool calling (Anthropic tool use /
    OpenAI function calling), normalised into ToolCall / ToolTurn. The caller
    executes tools; providers never run them. generate() is unchanged.
"""

import json
import logging
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

# Provider SDKs are optional dependencies — import them at module level so a
# deployment can install only the one it uses, and so the module always exposes
# `llm_provider.anthropic` / `llm_provider.openai` (which the tests patch). A
# missing SDK is a real value (None) that each provider checks before use.
try:
    import anthropic
except ImportError:  # pragma: no cover - exercised only without the SDK installed
    anthropic = None
try:
    import openai
except ImportError:  # pragma: no cover - exercised only without the SDK installed
    openai = None

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Tool-calling types (provider-neutral)
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class ToolCall:
    """One tool call requested by the model, normalised across providers."""
    id: str
    name: str
    arguments: dict[str, Any]
    # Set when the provider sent arguments we could not parse as a JSON object.
    parse_error: str | None = None


@dataclass
class ToolTurn:
    """
    One model turn from generate_with_tools().

    stop_reason is normalised to: "tool_use" | "end_turn" | "max_tokens" |
    "refusal" | "other". assistant_message is the provider-native message to
    append to the conversation unchanged before sending tool results.
    """
    text: str
    tool_calls: list[ToolCall]
    stop_reason: str
    assistant_message: dict[str, Any]
    usage: dict[str, int] = field(default_factory=dict)


@dataclass
class ToolResult:
    call_id: str
    content: str
    is_error: bool = False


# ─────────────────────────────────────────────────────────────────────────────
# Abstract Base Class
# ─────────────────────────────────────────────────────────────────────────────

class LLMProvider(ABC):
    """Abstract base class for LLM providers."""

    def __init__(self, model: str):
        self.model = model

    @abstractmethod
    async def generate(
        self,
        system: str,
        user: str,
        max_tokens: int = 1024,
    ) -> str:
        """
        Generate a response from the LLM.

        Args:
            system: System prompt (context, instructions)
            user: User prompt (the actual query/task)
            max_tokens: Maximum tokens in response

        Returns:
            Raw text response from the LLM

        Raises:
            Exception: If API call fails
        """
        pass

    @abstractmethod
    async def generate_with_tools(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 2048,
    ) -> ToolTurn:
        """
        One model turn with tools available.

        Args:
            system: System prompt.
            messages: Conversation in this provider's native format (build it
                with user_message() / tool_results_messages() and append each
                ToolTurn.assistant_message as returned).
            tools: Provider-neutral definitions: {name, description, input_schema}.
            max_tokens: Max output tokens for this turn.
        """

    @abstractmethod
    def user_message(self, text: str) -> dict[str, Any]:
        """A plain user message in this provider's native format."""

    @abstractmethod
    def tool_results_messages(self, results: list[ToolResult]) -> list[dict[str, Any]]:
        """Messages that return tool results to the model (native format)."""

    @abstractmethod
    def get_provider_name(self) -> str:
        """Return the provider name (e.g., 'anthropic', 'openai')."""
        pass


# ─────────────────────────────────────────────────────────────────────────────
# Anthropic Provider (Claude)
# ─────────────────────────────────────────────────────────────────────────────

class AnthropicProvider(LLMProvider):
    """Anthropic Claude provider implementation."""

    def __init__(self, api_key: str, model: str):
        super().__init__(model)
        if anthropic is None:
            raise RuntimeError(
                "anthropic package not installed. "
                "Install with: pip install anthropic"
            )
        self.client = anthropic.AsyncAnthropic(api_key=api_key)

    async def generate(
        self,
        system: str,
        user: str,
        max_tokens: int = 1024,
    ) -> str:
        """Call Claude API and return raw text response."""
        response = await self.client.messages.create(
            model=self.model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": user}],
        )

        # Extract text from response
        if not response.content:
            raise ValueError("Claude API returned empty response")

        # Claude returns list of content blocks; we expect text
        content_block = response.content[0]
        if not hasattr(content_block, "text"):
            raise ValueError(f"Unexpected Claude response format: {content_block}")

        return content_block.text

    async def generate_with_tools(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 2048,
    ) -> ToolTurn:
        """Claude native tool use (manual loop step: caller runs the tools)."""
        response = await self.client.messages.create(
            model=self.model,
            max_tokens=max_tokens,
            system=system,
            messages=messages,
            tools=[
                {"name": t["name"], "description": t["description"],
                 "input_schema": t["input_schema"]}
                for t in tools
            ],
        )

        text_parts: list[str] = []
        calls: list[ToolCall] = []
        for block in response.content:
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "tool_use":
                args = block.input if isinstance(block.input, dict) else {}
                err = None if isinstance(block.input, dict) else "tool input was not an object"
                calls.append(ToolCall(id=block.id, name=block.name, arguments=args, parse_error=err))

        stop = {
            "tool_use": "tool_use", "end_turn": "end_turn", "stop_sequence": "end_turn",
            "max_tokens": "max_tokens", "refusal": "refusal",
        }.get(response.stop_reason or "", "other")

        usage = getattr(response, "usage", None)
        return ToolTurn(
            text="".join(text_parts),
            tool_calls=calls,
            stop_reason=stop,
            # Send every block back unchanged (text, tool_use, thinking …).
            assistant_message={
                "role": "assistant",
                "content": [b.model_dump(exclude_none=True) for b in response.content],
            },
            usage={
                "input_tokens": getattr(usage, "input_tokens", 0) or 0,
                "output_tokens": getattr(usage, "output_tokens", 0) or 0,
            },
        )

    def user_message(self, text: str) -> dict[str, Any]:
        return {"role": "user", "content": text}

    def tool_results_messages(self, results: list[ToolResult]) -> list[dict[str, Any]]:
        # All results of one turn go back in a single user message.
        return [{
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": r.call_id,
                 "content": r.content, **({"is_error": True} if r.is_error else {})}
                for r in results
            ],
        }]

    def get_provider_name(self) -> str:
        return "anthropic"


# ─────────────────────────────────────────────────────────────────────────────
# OpenAI Provider (GPT-4, etc.)
# ─────────────────────────────────────────────────────────────────────────────

class OpenAIProvider(LLMProvider):
    """OpenAI GPT provider implementation."""

    def __init__(self, api_key: str, model: str):
        super().__init__(model)
        if openai is None:
            raise RuntimeError(
                "openai package not installed. "
                "Install with: pip install openai"
            )
        self.client = openai.AsyncOpenAI(api_key=api_key)

    async def generate(
        self,
        system: str,
        user: str,
        max_tokens: int = 1024,
    ) -> str:
        """Call OpenAI API and return raw text response."""
        response = await self.client.chat.completions.create(
            model=self.model,
            max_tokens=max_tokens,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        )

        # Extract text from response
        if not response.choices:
            raise ValueError("OpenAI API returned empty response")

        choice = response.choices[0]
        if not choice.message or not choice.message.content:
            raise ValueError("OpenAI response missing content")

        return choice.message.content

    async def generate_with_tools(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 2048,
    ) -> ToolTurn:
        """OpenAI native function calling (caller runs the tools)."""
        response = await self.client.chat.completions.create(
            model=self.model,
            max_tokens=max_tokens,
            messages=[{"role": "system", "content": system}, *messages],
            tools=[
                {"type": "function", "function": {
                    "name": t["name"], "description": t["description"],
                    "parameters": t["input_schema"]}}
                for t in tools
            ],
        )
        if not response.choices:
            raise ValueError("OpenAI API returned empty response")
        choice = response.choices[0]
        msg = choice.message

        calls: list[ToolCall] = []
        raw_calls: list[dict[str, Any]] = []
        for tc in msg.tool_calls or []:
            raw_args = tc.function.arguments or "{}"
            raw_calls.append({"id": tc.id, "type": "function",
                              "function": {"name": tc.function.name, "arguments": raw_args}})
            try:
                args = json.loads(raw_args)
                err = None if isinstance(args, dict) else "arguments were not a JSON object"
            except json.JSONDecodeError as exc:
                args, err = None, f"invalid JSON arguments: {exc}"
            calls.append(ToolCall(id=tc.id, name=tc.function.name,
                                  arguments=args if isinstance(args, dict) else {},
                                  parse_error=err))

        stop = {
            "tool_calls": "tool_use", "function_call": "tool_use", "stop": "end_turn",
            "length": "max_tokens", "content_filter": "refusal",
        }.get(choice.finish_reason or "", "other")

        assistant: dict[str, Any] = {"role": "assistant", "content": msg.content}
        if raw_calls:
            assistant["tool_calls"] = raw_calls

        usage = getattr(response, "usage", None)
        return ToolTurn(
            text=msg.content or "",
            tool_calls=calls,
            stop_reason=stop,
            assistant_message=assistant,
            usage={
                "input_tokens": getattr(usage, "prompt_tokens", 0) or 0,
                "output_tokens": getattr(usage, "completion_tokens", 0) or 0,
            },
        )

    def user_message(self, text: str) -> dict[str, Any]:
        return {"role": "user", "content": text}

    def tool_results_messages(self, results: list[ToolResult]) -> list[dict[str, Any]]:
        # OpenAI wants one "tool" message per call id.
        return [{"role": "tool", "tool_call_id": r.call_id,
                 "content": (f"ERROR: {r.content}" if r.is_error else r.content)}
                for r in results]

    def get_provider_name(self) -> str:
        return "openai"


# ─────────────────────────────────────────────────────────────────────────────
# Factory Function
# ─────────────────────────────────────────────────────────────────────────────

# Default models per provider
DEFAULT_MODELS = {
    "anthropic": "claude-sonnet-4-5-20250929",
    "openai": "gpt-4-turbo-2024-04-09",
}


def create_llm_provider() -> LLMProvider:
    """
    Create LLM provider based on environment variables.

    Environment variables:
      LLM_PROVIDER=anthropic|openai  (default: anthropic)

      For Anthropic:
        ANTHROPIC_API_KEY=sk-ant-...
        CLAUDE_MODEL=claude-sonnet-4-5-20250929 (optional)

      For OpenAI:
        OPENAI_API_KEY=sk-...
        OPENAI_MODEL=gpt-4-turbo (optional)

    Returns:
        LLMProvider instance (AnthropicProvider or OpenAIProvider)

    Raises:
        ValueError: If provider is invalid or required API key is missing
    """
    provider_name = os.getenv("LLM_PROVIDER", "anthropic").lower()

    if provider_name == "anthropic":
        api_key = os.getenv("ANTHROPIC_API_KEY")
        if not api_key:
            raise ValueError(
                "ANTHROPIC_API_KEY environment variable is required when LLM_PROVIDER=anthropic"
            )

        model = os.getenv("CLAUDE_MODEL", DEFAULT_MODELS["anthropic"])
        log.info(f"Initializing Anthropic provider with model: {model}")
        return AnthropicProvider(api_key=api_key, model=model)

    elif provider_name == "openai":
        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise ValueError(
                "OPENAI_API_KEY environment variable is required when LLM_PROVIDER=openai"
            )

        model = os.getenv("OPENAI_MODEL", DEFAULT_MODELS["openai"])
        log.info(f"Initializing OpenAI provider with model: {model}")
        return OpenAIProvider(api_key=api_key, model=model)

    else:
        raise ValueError(
            f"Invalid LLM_PROVIDER: {provider_name}. "
            f"Must be 'anthropic' or 'openai'"
        )


# ─────────────────────────────────────────────────────────────────────────────
# Convenience Functions
# ─────────────────────────────────────────────────────────────────────────────

def get_provider_info() -> dict[str, Any]:
    """
    Get information about the configured LLM provider.

    Returns:
        Dict with provider name, model, and whether API key is set
    """
    provider_name = os.getenv("LLM_PROVIDER", "anthropic").lower()

    if provider_name == "anthropic":
        return {
            "provider": "anthropic",
            "model": os.getenv("CLAUDE_MODEL", DEFAULT_MODELS["anthropic"]),
            "api_key_set": bool(os.getenv("ANTHROPIC_API_KEY")),
        }
    elif provider_name == "openai":
        return {
            "provider": "openai",
            "model": os.getenv("OPENAI_MODEL", DEFAULT_MODELS["openai"]),
            "api_key_set": bool(os.getenv("OPENAI_API_KEY")),
        }
    else:
        return {
            "provider": provider_name,
            "model": "unknown",
            "api_key_set": False,
        }


def validate_provider_config() -> tuple[bool, str]:
    """
    Validate that LLM provider configuration is correct.

    Returns:
        Tuple of (is_valid: bool, error_message: str)
        If valid, error_message is empty string.
    """
    provider_name = os.getenv("LLM_PROVIDER", "anthropic").lower()

    if provider_name not in ["anthropic", "openai"]:
        return False, f"Invalid LLM_PROVIDER: {provider_name}. Must be 'anthropic' or 'openai'"

    if provider_name == "anthropic":
        if not os.getenv("ANTHROPIC_API_KEY"):
            return False, "ANTHROPIC_API_KEY is required when LLM_PROVIDER=anthropic"

    elif provider_name == "openai":
        if not os.getenv("OPENAI_API_KEY"):
            return False, "OPENAI_API_KEY is required when LLM_PROVIDER=openai"

    return True, ""
