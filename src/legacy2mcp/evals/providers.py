"""Who answers the questions. A provider turns one conversation into one reply.

To add one, implement `Provider.reply`: map the vendor's stop reason onto the
names in `runner.NORMAL_STOPS` (anything else fails the case under its own name)
and pass tool arguments that aren't valid JSON through as the raw text.
"""

from __future__ import annotations

import json
import os
from typing import Annotated, Any, NamedTuple, Protocol

from pydantic import BaseModel, BeforeValidator, Field

from legacy2mcp.analysis.ai.providers import AnthropicProvider as AnthropicClient
from legacy2mcp.analysis.ai.providers import ProviderError

# Thinking counts towards this, so it is far above what a tool call needs. It is
# also the most the SDK allows for every model without streaming.
MAX_TOKENS = 8_192


def _storable(value: Any) -> Any:
    """`value` as JSON can hold it, so that a replay scores what the live run did.
    A lone surrogate becomes `?`. NaN isn't JSON, so arguments with one are kept
    as text, which is no JSON object."""
    text = json.dumps(value, ensure_ascii=False).encode("utf-8", "replace").decode()
    try:
        json.dumps(value, allow_nan=False)
    except ValueError:
        return text
    return json.loads(text)


Text = Annotated[str, BeforeValidator(_storable)]


class ToolCall(BaseModel):
    name: Text
    arguments: Annotated[Any, BeforeValidator(_storable)]  # a dict, unless the model got it wrong


class Reply(BaseModel):
    """One model turn. These fields, except `raw`, are what a recording holds."""

    stop_reason: str
    text: Text = ""
    calls: list[ToolCall] = Field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    # The vendor's own message, to send back when the conversation goes on.
    raw: Any = Field(default=None, exclude=True, repr=False)


class ToolResult(NamedTuple):
    text: str
    is_error: bool = False


# Earlier turns: each reply with the results of its calls, in the same order.
History = list[tuple[Reply, list[ToolResult]]]


class Provider(Protocol):
    name: str
    model: str

    def reply(
        self, system: str, ask: str, tools: list[dict[str, Any]], history: History
    ) -> Reply: ...


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, model: str, api_key_env: str):
        if not api_key_env:  # the SDK would look for other credentials
            raise ProviderError("--api-key-env needs the name of an environment variable")
        # `analyze --provider anthropic` already loads the SDK and reads the key.
        self.client = AnthropicClient(model=model, api_key_env=api_key_env).client
        self.model = model
        self._key_env = api_key_env

    def reply(
        self, system: str, ask: str, tools: list[dict[str, Any]], history: History
    ) -> Reply:
        import anthropic

        messages: list[dict[str, Any]] = [{"role": "user", "content": ask}]
        for earlier, results in history:
            ids = [block.id for block in earlier.raw if block.type == "tool_use"]
            messages.append({"role": "assistant", "content": earlier.raw})
            messages.append({
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": id_, "content": result.text,
                     "is_error": result.is_error}
                    for id_, result in zip(ids, results)
                ],
            })
        try:
            # No `fallbacks`: another model's answer must not count as this one's.
            message = self.client.messages.create(
                model=self.model, max_tokens=MAX_TOKENS, system=system, tools=tools,
                messages=messages,
            )
            return Reply(
                stop_reason=message.stop_reason or "unknown",
                text="".join(block.text for block in message.content if block.type == "text"),
                calls=[
                    ToolCall(name=block.name, arguments=block.input)
                    for block in message.content if block.type == "tool_use"
                ],
                input_tokens=message.usage.input_tokens,
                output_tokens=message.usage.output_tokens,
                raw=message.content,
            )
        except anthropic.AuthenticationError as exc:
            raise ProviderError(f"Anthropic rejected the API key in {self._key_env}") from exc
        except anthropic.APIStatusError as exc:
            detail = exc.message.replace(os.environ.get(self._key_env) or "\0", "[API key]")
            raise ProviderError(f"Anthropic API error {exc.status_code}: {detail}") from exc
        except anthropic.APIConnectionError as exc:
            raise ProviderError("could not reach the Anthropic API (network error)") from exc
        except Exception as exc:
            # A gateway's HTML page, a reply without its fields, a key that can't be
            # a header. Only the type: the message could quote the key.
            raise ProviderError(f"no usable reply from the API ({type(exc).__name__})") from exc
