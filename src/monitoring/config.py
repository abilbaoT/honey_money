"""Configuration loader for `config/monitoring.json`."""
from functools import lru_cache
import json
from pathlib import Path
from typing import Any, Dict

from src.paths import config_dir

CONFIG_PATH = config_dir() / "monitoring.json"


@lru_cache(maxsize=1)
def load() -> Dict[str, Any]:
    from src import user_settings
    return user_settings.apply("monitoring", json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
