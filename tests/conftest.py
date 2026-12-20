"""Keep tests hermetic: no real API keys, no .env files, no network AI calls."""

import pytest

AI_KEYS = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
           "REBIND_AI_PROVIDER", "REBIND_GEMINI_MODEL", "REBIND_MODEL")


@pytest.fixture(autouse=True)
def _no_real_ai(monkeypatch):
    for key in AI_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("REBIND_NO_DOTENV", "1")
