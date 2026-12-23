"""YAML and optional .env loading without printing secret values."""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

_ENV_PATTERN = re.compile(r"\$\{([A-Z0-9_]+)(?::-(.*?))?\}")
_ENV_KEY = re.compile(r"^[A-Z0-9_]+$")


def _expand_env(value: Any, environ: Mapping[str, str]) -> Any:
    if isinstance(value, str):
        return _ENV_PATTERN.sub(
            lambda match: environ.get(match.group(1)) or (match.group(2) or ""),
            value,
        )
    if isinstance(value, dict):
        return {key: _expand_env(item, environ) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_env(item, environ) for item in value]
    return value


def load_config(path: Path, environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Load a YAML mapping and expand ${NAME:-default} placeholders."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("configuration root must be a mapping")
    return _expand_env(raw, os.environ if environ is None else environ)


def load_env_file(path: Path, *, required: bool = False) -> int:
    """Load simple KEY=VALUE entries without overriding the process environment."""
    if not path.exists():
        if required:
            raise FileNotFoundError(path)
        return 0
    loaded = 0
    for line_number, original in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = original.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, separator, raw_value = line.partition("=")
        key = key.strip()
        if not separator or not _ENV_KEY.fullmatch(key):
            raise ValueError(f"{path}:{line_number}: expected KEY=VALUE")
        raw_value = raw_value.strip()
        if raw_value.startswith(("'", '"')):
            values = shlex.split(raw_value, comments=True, posix=True)
            if len(values) != 1:
                raise ValueError(f"{path}:{line_number}: invalid quoted value")
            value = values[0]
        else:
            value = raw_value.split(" #", 1)[0].strip()
        if key not in os.environ:
            os.environ[key] = value
            loaded += 1
    return loaded
