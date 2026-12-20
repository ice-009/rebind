"""AI providers behind one tiny interface: "send a system + user prompt, get a pydantic object back".

Two providers are supported:

* Gemini (Google)   - GEMINI_API_KEY or GOOGLE_API_KEY. A free key from https://aistudio.google.com
                      works; model from REBIND_GEMINI_MODEL (default: the `gemini-flash-latest` alias).
* Claude (Anthropic) - ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN; model from REBIND_MODEL.

REBIND_AI_PROVIDER=gemini|anthropic|none picks one explicitly. Otherwise the first provider with a
key wins, Gemini first. With no key, get_client() returns None and callers use heuristics.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

log = logging.getLogger(__name__)

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_GEMINI_MODEL = "gemini-flash-latest"
T = TypeVar("T", bound=BaseModel)


class AIError(RuntimeError):
    """Any failure of an AI call; callers fall back to non-AI behaviour."""


class AIOutputTooLong(AIError):
    """The model hit its output limit; the caller may retry with a smaller input."""


# --------------------------------------------------------------------------- choosing a provider


def model_name() -> str:
    """Claude model id (kept for backwards compatibility)."""
    return os.environ.get("REBIND_MODEL") or DEFAULT_MODEL


def gemini_model_name() -> str:
    return os.environ.get("REBIND_GEMINI_MODEL") or DEFAULT_GEMINI_MODEL


def _has_gemini_key() -> bool:
    return bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))


def _has_anthropic_key() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def provider_name() -> str | None:
    """'gemini', 'anthropic' or None (no AI)."""
    if os.environ.get("REBIND_NO_AI"):
        return None
    choice = (os.environ.get("REBIND_AI_PROVIDER") or "").strip().lower()
    if choice in ("none", "off", "heuristic"):
        return None
    if choice in ("gemini", "google"):
        return "gemini" if _has_gemini_key() else None
    if choice in ("anthropic", "claude"):
        return "anthropic" if _has_anthropic_key() else None
    if _has_gemini_key():
        return "gemini"
    if _has_anthropic_key():
        return "anthropic"
    return None


def credentials_available() -> bool:
    return provider_name() is not None


def describe_provider() -> str:
    """Human-readable label for the UI/CLI, e.g. 'Gemini (gemini-flash-latest)'."""
    name = provider_name()
    if name == "gemini":
        return f"Gemini ({gemini_model_name()})"
    if name == "anthropic":
        return f"Claude ({model_name()})"
    return "off"


def get_client() -> Any | None:
    """A provider object if credentials are available, else None (=> heuristic mode)."""
    name = provider_name()
    try:
        if name == "gemini":
            return GeminiProvider()
        if name == "anthropic":
            return AnthropicProvider()
    except Exception as e:  # pragma: no cover - defensive (missing SDK, bad env)
        log.warning("Could not create %s client: %s", name, e)
    return None


def parse_call(client: Any, *, system: str, user: str, output_format: type[T],
               max_tokens: int = 16000, effort: str = "medium") -> T:
    """One structured-output request. Returns the parsed model or raises AIError.

    `client` is a provider from get_client(), or a raw anthropic.Anthropic-like client (tests).
    """
    provider = client if isinstance(client, (GeminiProvider, AnthropicProvider)) else AnthropicProvider(client)
    return provider.parse(system=system, user=user, output_format=output_format,
                          max_tokens=max_tokens, effort=effort)


# --------------------------------------------------------------------------- Claude


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, sdk_client: Any | None = None):
        if sdk_client is None:
            import anthropic

            sdk_client = anthropic.Anthropic()
        self.sdk = sdk_client

    def parse(self, *, system: str, user: str, output_format: type[T], max_tokens: int,
              effort: str) -> T:
        import anthropic

        try:
            resp = self.sdk.messages.parse(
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


# --------------------------------------------------------------------------- Gemini

# Free-tier keys hit per-minute limits easily; wait and retry a couple of times before giving up.
GEMINI_RETRY_DELAYS = (8.0, 25.0)


class GeminiProvider:
    name = "gemini"

    def __init__(self, sdk_client: Any | None = None, *, sleep=time.sleep):
        if sdk_client is None:
            from google import genai

            key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
            sdk_client = genai.Client(api_key=key)
        self.sdk = sdk_client
        self._sleep = sleep

    def parse(self, *, system: str, user: str, output_format: type[T], max_tokens: int,
              effort: str) -> T:
        from google.genai import errors, types

        config = types.GenerateContentConfig(
            system_instruction=system,
            response_mime_type="application/json",
            response_json_schema=output_format.model_json_schema(),
            max_output_tokens=max(max_tokens, 32000),  # Gemini counts thinking tokens here too
        )
        attempts = len(GEMINI_RETRY_DELAYS) + 1
        for attempt in range(attempts):
            try:
                resp = self.sdk.models.generate_content(
                    model=gemini_model_name(), contents=user, config=config)
                break
            except errors.ClientError as e:
                if e.code == 429 and attempt < attempts - 1:
                    log.info("Gemini rate limit; retrying in %ss", GEMINI_RETRY_DELAYS[attempt])
                    self._sleep(GEMINI_RETRY_DELAYS[attempt])
                    continue
                if e.code == 429:
                    raise AIError("Gemini rate limit / free-tier quota reached") from e
                if e.code == 404:
                    raise AIError(f"Gemini model '{gemini_model_name()}' not found; "
                                  "set REBIND_GEMINI_MODEL") from e
                raise AIError(f"Gemini API error {e.code}: {_short(e)}") from e
            except errors.ServerError as e:
                if attempt < attempts - 1:
                    self._sleep(GEMINI_RETRY_DELAYS[attempt])
                    continue
                raise AIError(f"Gemini server error {e.code}") from e
            except errors.APIError as e:
                raise AIError(f"Gemini error: {_short(e)}") from e
            except Exception as e:  # network errors surface as httpx exceptions
                raise AIError(f"could not reach the Gemini API: {_short(e)}") from e

        return _gemini_output(resp, output_format)


def _gemini_output(resp: Any, output_format: type[T]) -> T:
    cands = getattr(resp, "candidates", None) or []
    reason = str(getattr(cands[0], "finish_reason", "") or "") if cands else ""
    if "MAX_TOKENS" in reason:
        raise AIOutputTooLong("the model's answer was cut off (max output tokens)")
    if any(k in reason for k in ("SAFETY", "BLOCKLIST", "PROHIBITED", "RECITATION")):
        raise AIError(f"Gemini declined the request ({reason})")
    text = getattr(resp, "text", None)
    if not text:
        raise AIError("Gemini returned no output")
    try:
        return output_format.model_validate(json.loads(text))
    except (json.JSONDecodeError, ValidationError) as e:
        raise AIError(f"Gemini returned output that doesn't match the schema: {_short(e)}") from e


def _short(e: Exception) -> str:
    msg = str(e)
    return msg if len(msg) < 200 else msg[:200] + "..."
