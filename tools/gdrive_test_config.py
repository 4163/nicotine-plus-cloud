# SPDX-FileCopyrightText: 2026 Nicotine+ Contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared local test configuration loader for Google Drive verification scripts."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
_PLACEHOLDER_FOLDER_ID = "YOUR_GOOGLE_DRIVE_FOLDER_ID"
_PLACEHOLDER_VIRTUAL_PATH = r"Cloud Test\Subfolder\sample.flac"


def load_test_config() -> dict[str, Any]:
    """Loads tools/tests.json when present."""
    cfg_path = ROOT_DIR / "tools" / "tests.json"
    if cfg_path.is_file():
        with cfg_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            return data
    return {}


def resolve_repo_path(value: str | None) -> Path | None:
    """Resolves a relative config path against the repository root."""
    if not value:
        return None
    path = Path(value)
    if path.is_absolute():
        return path
    if path.exists():
        return path.resolve()
    return (ROOT_DIR / path).resolve()


def get_test_setting(
    cli_value: str | None,
    env_name: str | None,
    config_data: dict[str, Any],
    config_key: str,
    default: str = "",
) -> str:
    """Resolves a test setting using CLI > env var > tests.json > default precedence."""
    if cli_value:
        return cli_value
    if env_name:
        env_val = os.environ.get(env_name, "").strip()
        if env_val:
            return env_val

    raw_cfg = str(config_data.get(config_key, "") or "").strip()
    if config_key == "folder_id" and raw_cfg == _PLACEHOLDER_FOLDER_ID:
        return default
    if config_key == "virtual_path" and raw_cfg == _PLACEHOLDER_VIRTUAL_PATH:
        return default
    return raw_cfg or default
