"""Locale-aware number formatting for DEEP (texts, tables, charts and markers).

- Spanish (`es`): `.` thousands, `,` decimal (`5.577 M$`, `6,3 %`, `77,94 $`, `3,3 puntos`).
- English (`en`): `,` thousands, `.` decimal (`$5,577M`, `6.3%`, `$77.94`, `3.3 points`).
"""
import re
from typing import Optional

from src import i18n
from src.deep.config import load


def num(v: Optional[float], decimals: int = 0, sign: bool = False, lang: Optional[str] = None) -> Optional[str]:
    return i18n.fmt_num(v, decimals=decimals, sign=sign, lang=lang)


def pct(v: Optional[float], decimals: int = 1, sign: bool = False, lang: Optional[str] = None) -> Optional[str]:
    return i18n.fmt_pct(v, decimals=decimals, sign=sign, lang=lang)


def pts(v: Optional[float], decimals: int = 1, sign: bool = False, lang: Optional[str] = None) -> Optional[str]:
    return i18n.fmt_pts(v, decimals=decimals, sign=sign, lang=lang)


def usd(v: Optional[float], decimals: int = 0, sign: bool = False, lang: Optional[str] = None) -> Optional[str]:
    return i18n.fmt_usd_m(v, decimals=decimals, sign=sign, lang=lang)


def price(v: Optional[float], decimals: int = 2, lang: Optional[str] = None) -> Optional[str]:
    return i18n.fmt_price_usd(v, decimals=decimals, lang=lang)


def millions(v: Optional[float], decimals: int = 1, lang: Optional[str] = None) -> Optional[str]:
    if v is None:
        return None
    n = i18n.fmt_num(v / 1e6, decimals=decimals, lang=lang)
    return f"{n}M" if i18n.active_lang(lang) == "en" else f"{n} M"


def unit(name: str) -> str:
    v = load()["variables"]
    return (v.get(name) or v.get(name.split(":")[0] + ":*") or {}).get("unit", "pct")


def signal_value(name: str, v: Optional[float], lang: Optional[str] = None) -> str:
    code = i18n.active_lang(lang)
    if v is None:
        return i18n.t("common.no_data", lang=code)
    u = unit(name)
    if u == "days":
        return f"{num(v, 0, lang=code)} {i18n.t('common.days_unit', lang=code)}"
    if u == "months":
        return f"{num(v, 0, lang=code)} {i18n.t('common.months_unit', lang=code)}"
    if u == "price":
        return price(v, 2, lang=code) or i18n.t("common.no_data", lang=code)
    if u == "usd":
        return usd(v, 0, lang=code) or i18n.t("common.no_data", lang=code)
    if u == "count":
        return (num(v, 0, lang=code) if abs(v - round(v)) < 1e-9 else num(v, 2, lang=code)) or i18n.t("common.no_data", lang=code)
    if u == "ratio":
        return num(v, 2, lang=code) or i18n.t("common.no_data", lang=code)
    if u == "percentile":
        return f"{i18n.t('common.percentile_prefix', lang=code)} {num(v * 100, 0, lang=code)}"
    if u == "pts":
        return pts(v, 1, lang=code) or i18n.t("common.no_data", lang=code)
    return pct(v, 1, lang=code) or i18n.t("common.no_data", lang=code)


_CITATION = re.compile(r"\s*[\[(]\s*(?:[A-Z]{1,2}:[\w.\-]+|F\d+)(?:\s*,\s*(?:[A-Z]{1,2}:[\w.\-]+|F\d+))*\s*[\])]")
_EN_DECIMAL = re.compile(r"(?<![\d.,])(\d+)\.(\d{1,2})(?![\d.])")
_PCT_NO_SPACE = re.compile(r"(\d)%")


def clean_text(s: Optional[str], lang: Optional[str] = None) -> str:
    """LLM-written prose for the screen: drops internal citation markers (`[S:dso_days]`,
    `(S:dio_days, F1922)`) and applies Spanish decimal/percent spacing only when `lang == 'es'`."""
    if not s:
        return ""
    out = _CITATION.sub("", s)
    if i18n.active_lang(lang) == "es":
        out = _EN_DECIMAL.sub(r"\1,\2", out)
        out = _PCT_NO_SPACE.sub(r"\1 %", out)
    return re.sub(r"\s+([.,;:])", r"\1", out).strip()
