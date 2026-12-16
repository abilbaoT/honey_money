"""Loader for config/portfolio.json (single source of truth for portfolio & watchlist parameters)."""
from functools import lru_cache
import json
from pathlib import Path
from typing import Any, Dict

from src.paths import config_dir

CONFIG_FILE = config_dir() / "portfolio.json"


@lru_cache(maxsize=1)
def load() -> Dict[str, Any]:
    from src import user_settings
    return user_settings.apply("portfolio", json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
