"""Single source of truth for loading config.toml and resolving PostgreSQL URLs."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def find_config_path(explicit_path: str | os.PathLike[str] | None = None) -> Path:
    """Locate config.toml using explicit path, CWD, or repository root."""
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(Path(explicit_path))
    env_path = os.environ.get("FLAC_ANALYZER_CONFIG_PATH")
    if env_path:
        candidates.append(Path(env_path))
    candidates.extend([
        Path("config.toml"),
        Path("..") / "config.toml",
        _repo_root() / "config.toml",
    ])
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        "config.toml が見つかりません（FLAC_ANALYZER_CONFIG_PATH またはプロジェクトルートをご確認ください）。"
    )


def load_config_toml(explicit_path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Read and parse config.toml into a dictionary."""
    path = find_config_path(explicit_path)
    with path.open("rb") as f:
        data = tomllib.load(f)
    return data if isinstance(data, dict) else {}


def get_database_url(config: dict[str, Any] | None = None) -> str:
    """Resolve PostgreSQL connection URL from config dict (or config.toml)."""
    if config is None:
        config = load_config_toml()
    db_section = config.get("database", {}) if isinstance(config, dict) else {}
    url = db_section.get("url") if isinstance(db_section, dict) else None
    if isinstance(url, str) and url.strip():
        return url.strip()
    for env_key in ("FLAC_DB_URL", "DATABASE_URL"):
        env_url = os.environ.get(env_key, "").strip()
        if env_url:
            return env_url
    raise ValueError("config.toml に [database].url が設定されていません。")
