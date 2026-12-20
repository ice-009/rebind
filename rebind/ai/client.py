"""AI providers behind one tiny interface: "send a system + user prompt, get a pydantic object back".

Two providers are supported:

* Gemini (Google)   - GEMINI_API_KEY or GOOGLE_API_KEY. A free key from https://aistudio.google.com
                      works. REBIND_GEMINI_MODEL pins a model; otherwise the newest available Flash
                      models are tried in turn (free-tier models are often overloaded or retired).
* Claude (Anthropic) - ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN; model from REBIND_MODEL.

REBIND_AI_PROVIDER=gemini|anthropic|none picks one explicitly. Otherwise the first provider with a
key wins, Gemini first. With no key, get_client() returns None and callers use heuristics.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

log = logging.getLogger(__name__)

DEFAULT_MODEL = "claude-opus-5-5"
# Used only when the model list can't be fetched.
FALLBACK_GEMINI_MODELS = ("gemini-3.6-flash", "gemini-3.5-flash-lite")
MAX_GEMINI_MODELS = 3
GEMINI_TIMEOUT_MS = 180_000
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
    """The pinned Gemini model, or 'auto'."""
    return os.environ.get("REBIND_GEMINI_MODEL") or "auto"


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
        pinned = os.environ.get("REBIND_GEMINI_MODEL")
        return f"Gemini ({pinned})" if pinned else "Gemini (newest Flash)"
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

# Free-tier keys hit per-minute limits easily: wait once before moving on to another model.
GEMINI_RETRY_DELAYS = (8.0,)
_FLASH = re.compile(r"^(?:models/)?gemini-(\d+(?:\.\d+)?)-flash(-lite)?$")


def rank_gemini_models(names: list[str]) -> list[str]:
    """Stable Flash models, newest first; full Flash before Flash-Lite."""
    found = []
    for name in names:
        m = _FLASH.match(name)
        if m:
            found.append((bool(m.group(2)), -float(m.group(1)), name.removeprefix("models/")))
    return [n for *_, n in sorted(found)]


class GeminiProvider:
    name = "gemini"

    def __init__(self, sdk_client: Any | None = None, *, sleep=time.sleep):
        if sdk_client is None:
            from google import genai
            from google.genai import types

            key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
            sdk_client = genai.Client(api_key=key,
                                      http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS))
        self.sdk = sdk_client
        self._sleep = sleep
        self._models: list[str] | None = None

    def models(self) -> list[str]:
        """Models to try, in order. The one that last worked is moved to the front."""
        if self._models is None:
            pinned = os.environ.get("REBIND_GEMINI_MODEL")
            if pinned:
                self._models = [pinned]
            else:
                try:
                    ranked = rank_gemini_models([m.name for m in self.sdk.models.list()])
                except Exception as e:  # listing is best effort
                    log.info("Could not list Gemini models (%s); using defaults", _short(e))
                    ranked = []
                full = [m for m in ranked if not m.endswith("-lite")][:MAX_GEMINI_MODELS - 1]
                lite = [m for m in ranked if m.endswith("-lite")][:1]
                self._models = (full + lite) or list(FALLBACK_GEMINI_MODELS)
        return self._models

    def parse(self, *, system: str, user: str, output_format: type[T], max_tokens: int,
              effort: str) -> T:
        from google.genai import types

        config = types.GenerateContentConfig(
            system_instruction=system,
            response_mime_type="application/json",
            response_json_schema=output_format.model_json_schema(),
            max_output_tokens=max(max_tokens, 32000),  # Gemini counts thinking tokens here too
        )
        problems = []
        for model in list(self.models()):
            try:
                resp = self._generate(model, user, config)
            except _TryNextModel as e:
                problems.append(f"{model}: {e}")
                continue
            if self._models and self._models[0] != model:  # stick with what works
                self._models.remove(model)
                self._models.insert(0, model)
            return _gemini_output(resp, output_format)
        raise AIError("no Gemini model could answer (" + "; ".join(problems) + ")")

    def _generate(self, model: str, user: str, config: Any) -> Any:
        """One model, with a short wait on rate limits. Raises _TryNextModel or AIError."""
        from google.genai import errors

        for attempt in range(len(GEMINI_RETRY_DELAYS) + 1):
            try:
                return self.sdk.models.generate_content(model=model, contents=user, config=config)
            except errors.ClientError as e:
                if e.code == 429 and attempt < len(GEMINI_RETRY_DELAYS):
                    log.info("Gemini %s rate limited; retrying in %ss", model,
                             GEMINI_RETRY_DELAYS[attempt])
                    self._sleep(GEMINI_RETRY_DELAYS[attempt])
                    continue
                if e.code == 429:
                    raise _TryNextModel("rate limit / free-tier quota reached") from e
                if e.code == 404:
                    raise _TryNextModel("not available for this key") from e
                raise AIError(f"Gemini API error {e.code}: {_short(e)}") from e
            except errors.ServerError as e:
                raise _TryNextModel(f"server busy ({e.code})") from e
            except errors.APIError as e:
                raise AIError(f"Gemini error: {_short(e)}") from e
            except Exception as e:  # timeouts / network errors surface as httpx exceptions
                raise _TryNextModel(f"no response ({type(e).__name__})") from e
        raise AssertionError("unreachable")  # pragma: no cover


class _TryNextModel(Exception):
    """This model can't answer right now; another one might."""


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
