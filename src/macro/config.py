"""Configuration loader for src/macro/ (config/macro.json)."""
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict

from src.paths import config_dir

CONFIG_PATH = config_dir() / "macro.json"
PROMPTS_DIR = config_dir() / "macro_prompts"


@lru_cache(maxsize=1)
def load() -> Dict[str, Any]:
    from src import user_settings

    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    return user_settings.apply("macro", cfg)


def prompt(name: str) -> str:
    from src import i18n

    return i18n.render_prompt(PROMPTS_DIR, name)
