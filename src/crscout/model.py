"""The only module that knows how to talk to the model SDK."""

import os
from dataclasses import dataclass, field
from typing import Any, Protocol

Message = dict[str, Any]


class ModelError(RuntimeError):
    """A request failed or the provider could not produce a response."""


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str

    def message_part(self) -> Message:
        return {
            "id": self.id,
            "type": "function",
            "function": {"name": self.name, "arguments": self.arguments},
        }


@dataclass(frozen=True)
class Turn:
    content: str | None = None
    calls: tuple[ToolCall, ...] = field(default_factory=tuple)
    finish_reason: str = "stop"


class Model(Protocol):
    name: str

    def complete(self, messages: list[Message], tools: list[Message]) -> Turn: ...


class OpenAIModel:
    def __init__(self, *, timeout: float):
        from openai import OpenAI

        self.name = os.getenv("CRSCOUT_MODEL") or os.getenv("OPENAI_MODEL") or ""
        key = os.getenv("CRSCOUT_API_KEY") or os.getenv("OPENAI_API_KEY")
        base_url = os.getenv("CRSCOUT_BASE_URL") or os.getenv("OPENAI_BASE_URL")
        if not self.name or not key:
            raise ValueError("Set CRSCOUT_MODEL and CRSCOUT_API_KEY (or OPENAI_API_KEY).")
        self.client = OpenAI(api_key=key, base_url=base_url, timeout=timeout, max_retries=0)

    def complete(self, messages: list[Message], tools: list[Message]) -> Turn:
        from openai import APIError, APITimeoutError

        tool_options = {"tools": tools, "parallel_tool_calls": False} if tools else {}
        try:
            response = self.client.chat.completions.create(
                model=self.name,
                messages=messages,
                response_format={"type": "json_object"},
                **tool_options,
            )
        except APITimeoutError as exc:
            raise ModelError("Model request timed out.") from exc
        except APIError as exc:
            raise ModelError(f"Model request failed ({type(exc).__name__}).") from exc

        if not response.choices:
            raise ModelError("Model returned no choices.")
        choice = response.choices[0]
        calls = tuple(
            ToolCall(call.id, call.function.name, call.function.arguments)
            for call in (choice.message.tool_calls or ())
            if call.type == "function"
        )
        return Turn(choice.message.content, calls, choice.finish_reason)
