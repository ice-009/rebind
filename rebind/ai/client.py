"""Thin wrapper around the Anthropic SDK: client creation, model choice, one structured call."""

from __future__ import annotations

import logging
import os
from typing import Any, TypeVar

import anthropic
from pydantic import BaseModel

log = logging.getLogger(__name__)

DEFAULT_MODEL = "claude-opus-5-5"
T = TypeVar("T", bound=BaseModel)


class AIError(RuntimeError):
    """Any failure of an AI call; callers fall back to non-AI behaviour."""


class AIOutputTooLong(AIError):
    """The model hit max_tokens; the caller may retry with a smaller input."""


def model_name() -> str:
    return os.environ.get("REBIND_MODEL") or DEFAULT_MODEL


def credentials_available() -> bool:
    if os.environ.get("REBIND_NO_AI"):
        return False
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def get_client() -> Any | None:
    """An Anthropic client if credentials look available, else None (=> heuristic mode)."""
    if not credentials_available():
        return None
    try:
        return anthropic.Anthropic()
    except Exception as e:  # pragma: no cover - defensive
        log.warning("Could not create Anthropic client: %s", e)
        return None


def parse_call(client: Any, *, system: str, user: str, output_format: type[T],
               max_tokens: int = 16000, effort: str = "medium") -> T:
    """One structured-output request. Returns the parsed model or raises AIError."""
    try:
        resp = client.messages.parse(
            model=model_name(),
            max_tokens=max_tokens,
            output_config={"effort": effort},
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user}],
            output_format=output_format,
        )
    except anthropic.RateLimitError as e:
        raise AIError("rate limited by the Claude API") from e
    except anthropic.APIStatusError as e:
        raise AIError(f"Claude API error {e.status_code}: {_short(e)}") from e
    except anthropic.APIConnectionError as e:
        raise AIError("could not reach the Claude API") from e
    except anthropic.AnthropicError as e:
        raise AIError(f"Claude client error: {_short(e)}") from e
    stop = getattr(resp, "stop_reason", None)
    if stop == "refusal":
        raise AIError("the model declined the request")
    if stop == "max_tokens":
        raise AIOutputTooLong("the model's answer was cut off (max_tokens)")
    parsed = getattr(resp, "parsed_output", None)
    if parsed is None:
        raise AIError("the model returned no structured output")
    return parsed


def _short(e: Exception) -> str:
    msg = str(e)
    return msg if len(msg) < 200 else msg[:200] + "..."
