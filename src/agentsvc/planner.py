"""Select a deterministic tool through an OpenAI-compatible model."""

from __future__ import annotations

import json
from typing import Any

from httpx import HTTPError, InvalidURL, Timeout, TimeoutException, post
from opentelemetry.trace import StatusCode, Tracer

from .tools import TOOLS

_MODEL_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.input_schema,
        },
    }
    for tool in TOOLS.values()
]


class ModelPlanError(ValueError):
    """The graph must fall back to rules with this reason."""


def _tool_call(body: Any) -> tuple[str, dict[str, Any]] | None:
    message = body["choices"][0]["message"]
    if not isinstance(message, dict):
        raise ValueError("Expected a model message object")
    calls = message.get("tool_calls")
    if calls is None or calls == []:
        if not isinstance(message.get("content"), str):
            raise ValueError("Missing model message content")
        return None
    if not isinstance(calls, list) or len(calls) != 1 or calls[0]["type"] != "function":
        raise ValueError("Expected one function call")
    function = calls[0]["function"]
    name = function["name"]
    if not isinstance(name, str) or name not in TOOLS:
        raise ValueError("Unknown model tool")
    args = json.loads(function["arguments"])
    TOOLS[name].validate(args)
    return name, args


def plan_with_model(
    question: str, url: str, model: str, tracer: Tracer
) -> tuple[str, dict[str, Any]] | None:
    """Return a validated call or no tool. Raise a safe reason on model failure."""
    with tracer.start_as_current_span(
        "model.chat",
        attributes={"gen_ai.request.model": model},
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        try:
            response = post(
                f"{url.rstrip('/')}/v1/chat/completions",
                json={
                    "model": model,
                    "messages": [
                        {
                            "role": "system",
                            "content": "Choose one tool if it can answer the question. "
                            "Use the unit abbreviations in the schema. "
                            "If no tool applies, do not call a tool.",
                        },
                        {"role": "user", "content": question},
                    ],
                    "tools": _MODEL_TOOLS,
                    "temperature": 0,
                    "max_tokens": 256,
                },
                timeout=Timeout(60, connect=3),
            )
            response.raise_for_status()
            body = response.json()
            usage = body.get("usage") if isinstance(body, dict) else None
            if isinstance(usage, dict):
                for key, direction in (("prompt_tokens", "input"), ("completion_tokens", "output")):
                    count = usage.get(key)
                    if type(count) is int and 0 <= count < 2**63:
                        span.set_attribute(f"gen_ai.usage.{direction}_tokens", count)
            return _tool_call(body)
        except TimeoutException:
            reason = "model timeout"
        except (HTTPError, InvalidURL):
            reason = "model unavailable"
        except (IndexError, KeyError, RecursionError, TypeError, ValueError):
            reason = "invalid model response"
        span.set_status(StatusCode.ERROR, reason)
        raise ModelPlanError(reason)
