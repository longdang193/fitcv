"""@meta
name: env_defaults
type: module
domain: runtime
ownership: infrastructure
responsibility:
  - Load local dotenv defaults into process env without overriding existing values.
inputs:
  - Optional dotenv path
outputs:
  - Process environment mutations for missing keys only
lifecycle:
  - status: active
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)


def load_dotenv_defaults(dotenv_path: Path | None = None) -> None:
    # Worktrees may deliberately omit secrets. Permit an explicit shared dotenv
    # path without searching parent directories or copying credential files.
    configured_path = os.environ.get("FITCV_DOTENV_PATH", "").strip()
    path = dotenv_path
    if path is None:
        path = Path(configured_path).expanduser() if configured_path else Path.cwd() / ".env"
    if not path.exists() or not path.is_file():
        if dotenv_path is not None or configured_path:
            logger.warning("Configured dotenv file is unavailable; existing process environment is unchanged")
        return
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            env_key = key.strip()
            if not env_key or os.environ.get(env_key) is not None:
                continue
            os.environ[env_key] = value.strip().strip("'\"")
    except OSError as exc:
        logger.warning("Failed to read .env defaults from %s: %s", path, exc)
