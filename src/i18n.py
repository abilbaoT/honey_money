"""Internationalization (i18n) infrastructure: ES/EN catalogs, active language context, and locale formatting.

Design:
- Translation catalogs live in `config/i18n/{es,en}.json` (automatically bundled inside the wheel).
- Active language resolution order:
    1. Explicit `lang` argument.
    2. Request / scoped `ContextVar` (`language_context(...)`, used by FastAPI middleware & tests).
    3. Environment variable `HONEY_MONEY_LANG` (used by CLI / `honey_money demo --lang en`).
    4. Persisted `user_setting` key `ui_language` in SQLite.
    5. Default `"es"`.
- Locale-aware number, percentage, currency and date formatters keep exact Spanish formatting
  (`1.234,56`, `12,5 %`, `77,94 $`, `1.234,56 €`) when `lang == "es"`, and standard English
  formatting (`1,234.56`, `12.5%`, `$77.94`, `€1,234.56`) when `lang == "en"`.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
import json
import os
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from src.paths import config_dir

SUPPORTED_LANGS: Tuple[str, ...] = ("es", "en")
DEFAULT_LANG: str = "es"
LANGUAGE_CHOICES: Dict[str, str] = {"es": "Español", "en": "English"}

_LANG_CTX: ContextVar[Optional[str]] = ContextVar("honey_money_lang", default=None)
_PERSISTED_LANG_PROVIDER: Optional[Callable[[], Optional[str]]] = None


def register_persisted_lang_provider(fn: Callable[[], Optional[str]]) -> None:
    """Register a callback returning the user's persisted `ui_language` setting (keeps i18n a leaf module)."""
    global _PERSISTED_LANG_PROVIDER
    _PERSISTED_LANG_PROVIDER = fn


def normalize_lang(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    low = str(raw).strip().lower().replace("_", "-")
    if low in SUPPORTED_LANGS:
        return low
    prefix = low.split("-", 1)[0]
    return prefix if prefix in SUPPORTED_LANGS else None


def active_lang(lang: Optional[str] = None) -> str:
    """Resolve the active UI/formatting language (`'es'` or `'en'`)."""
    explicit = normalize_lang(lang)
    if explicit:
        return explicit
    ctx_val = _LANG_CTX.get()
    if ctx_val:
        return ctx_val
    env_val = normalize_lang(os.getenv("HONEY_MONEY_LANG"))
    if env_val:
        return env_val
    if _PERSISTED_LANG_PROVIDER is not None:
        try:
            saved = normalize_lang(_PERSISTED_LANG_PROVIDER())
            if saved:
                return saved
        except Exception:
            pass
    return DEFAULT_LANG


@contextmanager
def language_context(lang: Optional[str]) -> Iterator[str]:
    """Temporarily bind the active language for the current async task or thread."""
    norm = normalize_lang(lang)
    token = _LANG_CTX.set(norm)
    try:
        yield active_lang()
    finally:
        _LANG_CTX.reset(token)


def _flatten(node: Dict[str, Any], prefix: str = "") -> Dict[str, str]:
    out: Dict[str, str] = {}
    for k, v in node.items():
        full = f"{prefix}.{k}" if prefix else str(k)
        if isinstance(v, dict):
            out.update(_flatten(v, full))
        elif v is not None:
            out[full] = str(v)
    return out


def _i18n_dir() -> Path:
    return config_dir() / "i18n"


@lru_cache(maxsize=4)
def catalog(lang: str = DEFAULT_LANG) -> Dict[str, str]:
    """Flat `{dot.key: text}` mapping loaded from `config/i18n/<lang>.json`."""
    code = normalize_lang(lang) or DEFAULT_LANG
    path = _i18n_dir() / f"{code}.json"
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    return _flatten(raw) if isinstance(raw, dict) else {}


def clear_cache() -> None:
    catalog.cache_clear()


class _SafeDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def t(key: str, lang: Optional[str] = None, default: Optional[str] = None, **kwargs: Any) -> str:
    """Translate a dot-key in the active language with safe fallback to ES -> default -> key."""
    code = active_lang(lang)
    text = catalog(code).get(key)
    if text is None and code != DEFAULT_LANG:
        text = catalog(DEFAULT_LANG).get(key)
    if text is None:
        text = default if default is not None else key
    if kwargs:
        try:
            return text.format_map(_SafeDict(kwargs))
        except Exception:
            return text
    return text


def choose(es_text: str, en_text: str, lang: Optional[str] = None) -> str:
    """Select between an inline Spanish or English string based on the active language."""
    return en_text if active_lang(lang) == "en" else es_text


def pick(obj: Any, field: str = "label", lang: Optional[str] = None, default: str = "") -> str:
    """Read `<field>_en` from a config dict when active language is English, falling back to `<field>`."""
    if not isinstance(obj, dict):
        return default
    if active_lang(lang) == "en":
        val = obj.get(f"{field}_en")
        if val is not None and str(val).strip():
            return str(val)
    val = obj.get(field)
    return str(val) if val is not None else default


def pick_list(obj: Any, field: str, lang: Optional[str] = None) -> List[str]:
    """Read `<field>_en` list from a config dict when English (fallback to `<field>`)."""
    if not isinstance(obj, dict):
        return []
    if active_lang(lang) == "en":
        val = obj.get(f"{field}_en")
        if isinstance(val, list) and val:
            return [str(x) for x in val]
    val = obj.get(field)
    return [str(x) for x in val] if isinstance(val, list) else []


def pick_map(obj: Any, field: str, lang: Optional[str] = None) -> Dict[str, str]:
    """Read `<field>_en` mapping from a config dict when English, merging over `<field>` as fallback."""
    if not isinstance(obj, dict):
        return {}
    base = obj.get(field)
    out = {str(k): str(v) for k, v in base.items()} if isinstance(base, dict) else {}
    if active_lang(lang) == "en":
        en_map = obj.get(f"{field}_en")
        if isinstance(en_map, dict):
            for k, v in en_map.items():
                if v is not None and str(v).strip():
                    out[str(k)] = str(v)
    return out


_EN_USER_PROMPT_REWRITES: Tuple[Tuple[str, str], ...] = (
    ("en español llano", "in plain English"),
    ("al español cotidiano", "into plain everyday English"),
    ("en español,", "in English,"),
    ("(en español", "(in English"),
    ("ya formateado en español", "already formatted in English"),
    ("en formato español", "in English format"),
    ("Escribe en español", "Write in English"),
    ("Responde en español", "Respond in English"),
)

_EN_PROMPT_FOOTER = (
    "\n\n[OUTPUT LANGUAGE: ENGLISH]\n"
    "Write ALL narrative / prose JSON values in clear, natural English (never Spanish). "
    "Keep all JSON property names, placeholder markers, canonical enum codes, "
    "and verbatim SEC quotes strictly intact.\n"
)


def render_prompt(prompts_dir: Path, name: str, lang: Optional[str] = None) -> str:
    """Load a prompt template in the active language.

    - In Spanish (`'es'`), returns `(prompts_dir / name)` verbatim (zero drift on cached Spanish LLM keys).
    - In English (`'en'`), loads `(prompts_dir / 'en' / name)` if present; otherwise adapts the base
      prompt cleanly with an explicit English output directive while keeping all `{placeholders}` intact.
    """
    code = active_lang(lang)
    if code == "en":
        en_path = prompts_dir / "en" / name
        if en_path.is_file():
            return en_path.read_text(encoding="utf-8")
        text = (prompts_dir / name).read_text(encoding="utf-8")
        for old, new in _EN_USER_PROMPT_REWRITES:
            text = text.replace(old, new)
        return text.rstrip() + _EN_PROMPT_FOOTER
    return (prompts_dir / name).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Locale-aware number, currency, percentage & date formatters
# ---------------------------------------------------------------------------

def fmt_num(v: Optional[float], decimals: int = 0, sign: bool = False, lang: Optional[str] = None) -> Optional[str]:
    if v is None:
        return None
    if abs(v) < 0.5 * 10 ** (-decimals):
        v = 0.0
    raw = f"{v:+,.{decimals}f}" if sign else f"{v:,.{decimals}f}"
    if active_lang(lang) == "en":
        return raw
    return raw.replace(",", "_").replace(".", ",").replace("_", ".")


def fmt_pct(v: Optional[float], decimals: int = 1, sign: bool = False, lang: Optional[str] = None) -> Optional[str]:
    if v is None:
        return None
    code = active_lang(lang)
    n = fmt_num(v * 100.0, decimals, sign, lang=code)
    return f"{n}%" if code == "en" else f"{n} %"


def fmt_pts(v: Optional[float], decimals: int = 1, sign: bool = False, lang: Optional[str] = None) -> Optional[str]:
    if v is None:
        return None
    code = active_lang(lang)
    val = v * 100.0
    singular = decimals == 0 and abs(round(val)) == 1
    word = t("common.point_singular" if singular else "common.point_plural", lang=code)
    return f"{fmt_num(val, decimals, sign, lang=code)} {word}"


def fmt_usd_m(v: Optional[float], decimals: int = 0, sign: bool = False, lang: Optional[str] = None) -> Optional[str]:
    """Format a USD figure in millions (`5.577 M$` in ES, `$5,577M` in EN)."""
    if v is None:
        return None
    code = active_lang(lang)
    m = v / 1e6
    if code == "en":
        if abs(m) < 0.5 * 10 ** (-decimals):
            m = 0.0
        prefix = "+$" if (sign and m >= 0) else ("-$" if m < 0 else "$")
        body = fmt_num(abs(m), decimals, False, lang="en")
        return f"{prefix}{body}M"
    return f"{fmt_num(m, decimals, sign, lang='es')} M$"


def fmt_price_usd(v: Optional[float], decimals: int = 2, sign: bool = False, lang: Optional[str] = None) -> Optional[str]:
    if v is None:
        return None
    code = active_lang(lang)
    if code == "en":
        if abs(v) < 0.5 * 10 ** (-decimals):
            v = 0.0
        prefix = "+$" if (sign and v >= 0) else ("-$" if v < 0 else "$")
        return f"{prefix}{fmt_num(abs(v), decimals, False, lang='en')}"
    return f"{fmt_num(v, decimals, sign, lang='es')} $"


def fmt_money_eur(v: Optional[float], decimals: int = 2, sign: bool = False, lang: Optional[str] = None) -> Optional[str]:
    if v is None:
        return None
    code = active_lang(lang)
    if code == "en":
        if abs(v) < 0.5 * 10 ** (-decimals):
            v = 0.0
        prefix = "+€" if (sign and v >= 0) else ("-€" if v < 0 else "€")
        return f"{prefix}{fmt_num(abs(v), decimals, False, lang='en')}"
    return f"{fmt_num(v, decimals, sign, lang='es')}\u00a0€"


def fmt_money_usd(v: Optional[float], decimals: int = 2, sign: bool = False, lang: Optional[str] = None) -> Optional[str]:
    if v is None:
        return None
    code = active_lang(lang)
    if code == "en":
        if abs(v) < 0.5 * 10 ** (-decimals):
            v = 0.0
        prefix = "+$" if (sign and v >= 0) else ("-$" if v < 0 else "$")
        return f"{prefix}{fmt_num(abs(v), decimals, False, lang='en')}"
    return f"{fmt_num(v, decimals, sign, lang='es')}\u00a0$"


def month_short(month: int, lang: Optional[str] = None) -> str:
    return t(f"common.months_short.{int(month)}", lang=lang, default=str(month))


def fmt_date_short(iso_date: Optional[str], lang: Optional[str] = None) -> str:
    """Format `YYYY-MM-DD` as `15 dic 2026` (ES) or `Dec 15, 2026` (EN)."""
    s = str(iso_date or "").strip()[:10]
    if len(s) < 7 or "-" not in s:
        return s or "—"
    parts = s.split("-")
    try:
        y = int(parts[0])
        m = int(parts[1])
        d = int(parts[2]) if len(parts) >= 3 else None
    except ValueError:
        return s
    mon = month_short(m, lang=lang)
    if active_lang(lang) == "en":
        return f"{mon} {d}, {y}" if d is not None else f"{mon} {y}"
    return f"{d} {mon} {y}" if d is not None else f"{mon} {y}"
