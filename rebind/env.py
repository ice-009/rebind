"""Load KEY=value lines from a .env file into os.environ (without overriding real env vars).

Looked up in: $REBIND_ENV_FILE, ./.env, ~/.config/rebind/.env. Keeps API keys out of shell history.
"""

from __future__ import annotations

import os
from pathlib import Path


def _candidates() -> list[Path]:
    paths = []
    if os.environ.get("REBIND_ENV_FILE"):
        paths.append(Path(os.environ["REBIND_ENV_FILE"]).expanduser())
    paths += [Path.cwd() / ".env", Path.home() / ".config" / "rebind" / ".env"]
    return paths


def load_env() -> list[str]:
    """Load every .env file found; returns the paths that were read. REBIND_NO_DOTENV disables it."""
    if os.environ.get("REBIND_NO_DOTENV"):
        return []
    loaded = []
    for path in _candidates():
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.removeprefix("export ").partition("=")
            key, value = key.strip(), value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
        loaded.append(str(path))
    return loaded
