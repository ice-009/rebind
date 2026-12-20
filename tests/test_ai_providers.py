"""Provider selection, the Gemini adapter, and .env loading."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from google.genai import errors
from pydantic import BaseModel

from rebind.ai import client as ai
from rebind.env import load_env

KEYS = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
        "REBIND_AI_PROVIDER", "REBIND_NO_AI", "REBIND_GEMINI_MODEL", "REBIND_ENV_FILE",
        "REBIND_NO_DOTENV")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in KEYS:
        monkeypatch.delenv(k, raising=False)


class Out(BaseModel):
    title: str
    chapters: int


# --------------------------------------------------------------------------- selection


def test_no_keys_means_no_ai():
    assert ai.provider_name() is None
    assert ai.get_client() is None
    assert ai.describe_provider() == "off"


def test_gemini_preferred_when_both_keys(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    assert ai.provider_name() == "gemini"
    assert isinstance(ai.get_client(), ai.GeminiProvider)


def test_explicit_provider_and_none(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    monkeypatch.setenv("REBIND_AI_PROVIDER", "anthropic")
    assert ai.provider_name() == "anthropic"
    monkeypatch.setenv("REBIND_AI_PROVIDER", "none")
    assert ai.provider_name() is None


def test_explicit_provider_without_its_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    monkeypatch.setenv("REBIND_AI_PROVIDER", "gemini")
    assert ai.provider_name() is None


def test_google_api_key_alias(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "g")
    assert ai.provider_name() == "gemini"


# --------------------------------------------------------------------------- Gemini adapter

LISTED = ["models/gemini-3.5-flash", "models/gemini-3.8-flash", "models/gemini-3.8-flash-lite",
          "models/gemini-3.6-flash", "models/gemini-3.8-flash-image", "models/gemini-3.5-flash-lite",
          "models/text-embedding-004", "models/gemini-omni-flash-preview"]


def _resp(payload, finish="STOP"):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(text=text, candidates=[SimpleNamespace(finish_reason=finish)])


class FakeModels:
    def __init__(self, outcomes, listed=LISTED):
        self.outcomes = list(outcomes)
        self.listed = listed
        self.calls = []

    def list(self):
        if isinstance(self.listed, Exception):
            raise self.listed
        return [SimpleNamespace(name=n) for n in self.listed]

    def generate_content(self, *, model, contents, config):
        self.calls.append((model, contents, config))
        out = self.outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return out


def _provider(*outcomes, listed=LISTED):
    fake = SimpleNamespace(models=FakeModels(outcomes, listed))
    sleeps = []
    return ai.GeminiProvider(fake, sleep=sleeps.append), fake.models, sleeps


def _call(provider):
    return ai.parse_call(provider, system="sys", user="outline", output_format=Out)


def _err(code):
    cls = errors.ClientError if code < 500 else errors.ServerError
    return cls(code, {"error": {"code": code, "message": "x", "status": "X"}})


OK = {"title": "Love", "chapters": 22}


def test_rank_models_newest_flash_first_then_lite():
    assert ai.rank_gemini_models([m for m in LISTED]) == [
        "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash",
        "gemini-3.8-flash-lite", "gemini-3.5-flash-lite"]


def test_default_candidates_two_newest_plus_one_lite():
    p, _, _ = _provider()
    assert p.models() == ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.8-flash-lite"]


def test_listing_failure_uses_fallbacks():
    p, _, _ = _provider(listed=RuntimeError("offline"))
    assert p.models() == list(ai.FALLBACK_GEMINI_MODELS)


def test_describe_auto(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    assert ai.describe_provider() == "Gemini (newest Flash)"


def test_gemini_success_sends_schema_and_system():
    p, models, _ = _provider(_resp(OK))
    assert _call(p) == Out(**OK)
    model, contents, config = models.calls[0]
    assert model == "gemini-3.8-flash" and contents == "outline"
    assert config.system_instruction == "sys"
    assert config.response_mime_type == "application/json"
    assert config.response_json_schema["properties"].keys() == {"title", "chapters"}


def test_pinned_model_only(monkeypatch):
    monkeypatch.setenv("REBIND_GEMINI_MODEL", "gemini-x")
    p, models, _ = _provider(_err(503))
    with pytest.raises(ai.AIError, match="gemini-x"):
        _call(p)
    assert [c[0] for c in models.calls] == ["gemini-x"]


def test_rate_limit_waits_once_then_succeeds_on_same_model():
    p, models, sleeps = _provider(_err(429), _resp(OK))
    assert _call(p).title == "Love"
    assert sleeps == [ai.GEMINI_RETRY_DELAYS[0]]
    assert [c[0] for c in models.calls] == ["gemini-3.8-flash"] * 2


def test_busy_or_retired_models_fall_through_and_stick():
    p, models, _ = _provider(_err(503), _err(404), _resp(OK), _resp(OK))
    assert _call(p).title == "Love"
    assert [c[0] for c in models.calls] == ["gemini-3.8-flash", "gemini-3.6-flash",
                                            "gemini-3.8-flash-lite"]
    _call(p)  # the model that worked is tried first next time
    assert models.calls[-1][0] == "gemini-3.8-flash-lite"


def test_all_models_fail_raises_aierror():
    p, _, _ = _provider(_err(429), _err(429), _err(503), _err(404))
    with pytest.raises(ai.AIError, match="no Gemini model"):
        _call(p)


def test_network_error_tries_next_model():
    p, models, _ = _provider(TimeoutError("slow"), _resp(OK))
    assert _call(p).title == "Love"
    assert len(models.calls) == 2


def test_bad_request_not_retried():
    p, models, sleeps = _provider(_err(400))
    with pytest.raises(ai.AIError, match="400"):
        _call(p)
    assert sleeps == [] and len(models.calls) == 1


def test_max_tokens_is_output_too_long():
    p, _, _ = _provider(_resp('{"title": "a', finish="MAX_TOKENS"))
    with pytest.raises(ai.AIOutputTooLong):
        _call(p)


def test_safety_block():
    p, _, _ = _provider(_resp("", finish="SAFETY"))
    with pytest.raises(ai.AIError, match="declined"):
        _call(p)


def test_schema_mismatch():
    p, _, _ = _provider(_resp({"title": "a"}))
    with pytest.raises(ai.AIError, match="schema"):
        _call(p)


# --------------------------------------------------------------------------- .env


def test_load_env_reads_file_without_overriding(tmp_path, monkeypatch):
    env = tmp_path / "keys.env"
    env.write_text('# comment\nexport GEMINI_API_KEY="abc"\nANTHROPIC_API_KEY=keep-real\n\n')
    monkeypatch.setenv("ANTHROPIC_API_KEY", "real")
    monkeypatch.setenv("REBIND_ENV_FILE", str(env))
    monkeypatch.chdir(tmp_path)
    import os

    try:
        assert str(env) in load_env()
        assert os.environ["GEMINI_API_KEY"] == "abc"
        assert os.environ["ANTHROPIC_API_KEY"] == "real"
    finally:
        os.environ.pop("GEMINI_API_KEY", None)
