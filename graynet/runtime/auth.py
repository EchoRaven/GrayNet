"""Explicit credential-file selection for evaluation runtimes."""

import os
from pathlib import Path

AUTH_FILE_ENV = "GRAYNET_AUTH_FILE"


def resolve_auth_file(auth_file: Path | None = None) -> Path:
    """Select an explicit file without falling back to a host's default account."""
    configured = auth_file if auth_file is not None else os.environ.get(AUTH_FILE_ENV)
    if not configured or not str(configured).strip():
        raise ValueError(f"set --auth-file or {AUTH_FILE_ENV} to the evaluation login file")
    return Path(configured).expanduser().absolute()
