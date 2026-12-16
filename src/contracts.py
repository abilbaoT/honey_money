"""Canonical language-neutral internal contract codes and legacy Spanish normalizers.

All internal Python logic, validators, SQLite state columns and new LLM JSON contracts use
canonical English codes defined here. Legacy Spanish values stored in historical SQLite rows,
cached LLM responses or older configs are normalized transparently on read so existing data
keeps working without breaking.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, Mapping, Optional, Tuple

# ---------------------------------------------------------------------------
# Canonical internal enum tuples
# ---------------------------------------------------------------------------

THESIS_STATES: Tuple[str, ...] = ("intact", "strengthened", "weakened", "broken")
CONFIDENCE_LEVELS: Tuple[str, ...] = ("high", "medium", "low")
FACT_TYPES: Tuple[str, ...] = ("fact", "statement", "inference")
TONES: Tuple[str, ...] = ("positive", "negative", "neutral", "mixed")
NEWS_TONES: Tuple[str, ...] = ("positive", "negative", "neutral")
OBJECTION_RESOLUTIONS: Tuple[str, ...] = ("rebutted", "risk", "bear")
SLOWDOWN_VERDICTS: Tuple[str, ...] = ("temporary", "uncertain", "structural")
MOAT_STRENGTHS: Tuple[str, ...] = ("strong", "moderate", "weak")
MOAT_TYPES: Tuple[str, ...] = (
    "network_effects",
    "switching_costs",
    "intangibles",
    "cost_advantage",
    "efficient_scale",
    "none",
)
RECONCILE_VERDICTS: Tuple[str, ...] = (
    "improved",
    "no_material_change",
    "deteriorated",
    "criteria_change",
)
RECONCILE_AREAS: Tuple[str, ...] = (
    "valuation",
    "assumptions",
    "dangers",
    "strengths",
    "milestones",
    "questions",
)
PROJECTION_BIASES: Tuple[str, ...] = ("optimistic", "conservative", "in_line")
ALERT_CAUSES: Tuple[str, ...] = ("none", "price", "thesis", "both")
SUCCESSION_KINDS: Tuple[str, ...] = ("orderly", "mixed", "abrupt")
GROWTH_DIRECTIONS: Tuple[str, ...] = ("down", "up", "neutral")
FACT_TOPICS: Tuple[str, ...] = (
    "business",
    "competition",
    "customers",
    "risk",
    "results",
    "guidance",
    "investment",
    "event",
    "capital",
    "other",
)


def _fold(raw: Any) -> str:
    """Lowercase, strip, collapse spaces and remove diacritics for robust alias matching."""
    txt = str(raw or "").strip().lower()
    if not txt:
        return ""
    decomposed = unicodedata.normalize("NFKD", txt)
    no_marks = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", no_marks)


def _lookup(raw: Any, aliases: Mapping[str, str], default: Optional[str] = None) -> Optional[str]:
    key = _fold(raw)
    if not key:
        return default
    return aliases.get(key, default)


_THESIS_STATE_MAP: Dict[str, str] = {
    "intact": "intact",
    "intacta": "intact",
    "strengthened": "strengthened",
    "reforzada": "strengthened",
    "weakened": "weakened",
    "debilitada": "weakened",
    "broken": "broken",
    "rota": "broken",
}

_CONFIDENCE_MAP: Dict[str, str] = {
    "high": "high",
    "alta": "high",
    "alto": "high",
    "medium": "medium",
    "media": "medium",
    "medio": "medium",
    "low": "low",
    "baja": "low",
    "bajo": "low",
}

_FACT_TYPE_MAP: Dict[str, str] = {
    "fact": "fact",
    "hecho": "fact",
    "statement": "statement",
    "declaracion": "statement",
    "inference": "inference",
    "inferencia": "inference",
}

_TONE_MAP: Dict[str, str] = {
    "positive": "positive",
    "positivo": "positive",
    "negative": "negative",
    "negativo": "negative",
    "neutral": "neutral",
    "neutro": "neutral",
    "mixed": "mixed",
    "mixto": "mixed",
}

_RESOLUTION_MAP: Dict[str, str] = {
    "rebutted": "rebutted",
    "respondida": "rebutted",
    "risk": "risk",
    "riesgo": "risk",
    "bear": "bear",
    "bajista": "bear",
}

_SLOWDOWN_VERDICT_MAP: Dict[str, str] = {
    "temporary": "temporary",
    "temporal": "temporary",
    "uncertain": "uncertain",
    "incierto": "uncertain",
    "structural": "structural",
    "estructural": "structural",
}

_MOAT_STRENGTH_MAP: Dict[str, str] = {
    "strong": "strong",
    "fuerte": "strong",
    "moderate": "moderate",
    "medium": "moderate",
    "media": "moderate",
    "weak": "weak",
    "debil": "weak",
}

_MOAT_TYPE_MAP: Dict[str, str] = {
    "network_effects": "network_effects",
    "network effects": "network_effects",
    "efectos de red": "network_effects",
    "switching_costs": "switching_costs",
    "switching costs": "switching_costs",
    "costes de cambio": "switching_costs",
    "intangibles": "intangibles",
    "intangibles (brand, patents, licenses)": "intangibles",
    "intangibles (marca, patentes, licencias)": "intangibles",
    "cost_advantage": "cost_advantage",
    "cost advantage": "cost_advantage",
    "ventaja de costes": "cost_advantage",
    "efficient_scale": "efficient_scale",
    "efficient scale": "efficient_scale",
    "escala eficiente": "efficient_scale",
    "none": "none",
    "ninguna": "none",
}

_RECONCILE_VERDICT_MAP: Dict[str, str] = {
    "improved": "improved",
    "mejora": "improved",
    "no_material_change": "no_material_change",
    "sin_cambios_materiales": "no_material_change",
    "deteriorated": "deteriorated",
    "deterioro": "deteriorated",
    "criteria_change": "criteria_change",
    "cambio_de_criterio": "criteria_change",
}

_RECONCILE_AREA_MAP: Dict[str, str] = {
    "valuation": "valuation",
    "valoracion": "valuation",
    "assumptions": "assumptions",
    "supuestos": "assumptions",
    "dangers": "dangers",
    "peligros": "dangers",
    "strengths": "strengths",
    "fortalezas": "strengths",
    "milestones": "milestones",
    "hitos": "milestones",
    "questions": "questions",
    "preguntas": "questions",
}

_BIAS_MAP: Dict[str, str] = {
    "optimistic": "optimistic",
    "optimista": "optimistic",
    "conservative": "conservative",
    "prudente": "conservative",
    "in_line": "in_line",
    "en_linea": "in_line",
    "en linea": "in_line",
}

_ALERT_CAUSE_MAP: Dict[str, str] = {
    "none": "none",
    "ninguna": "none",
    "price": "price",
    "precio": "price",
    "thesis": "thesis",
    "tesis": "thesis",
    "both": "both",
    "ambos": "both",
    "ambas": "both",
}

_SUCCESSION_KIND_MAP: Dict[str, str] = {
    "orderly": "orderly",
    "ordenada": "orderly",
    "mixed": "mixed",
    "mixta": "mixed",
    "abrupt": "abrupt",
    "brusca": "abrupt",
}

_GROWTH_DIRECTION_MAP: Dict[str, str] = {
    "down": "down",
    "baja": "down",
    "up": "up",
    "alza": "up",
    "sube": "up",
    "neutral": "neutral",
    "igual": "neutral",
}

_FACT_TOPIC_MAP: Dict[str, str] = {
    "business": "business",
    "negocio": "business",
    "competition": "competition",
    "competencia": "competition",
    "customers": "customers",
    "clientes": "customers",
    "risk": "risk",
    "riesgo": "risk",
    "results": "results",
    "resultados": "results",
    "guidance": "guidance",
    "guia": "guidance",
    "investment": "investment",
    "inversion": "investment",
    "event": "event",
    "evento": "event",
    "capital": "capital",
    "other": "other",
    "otro": "other",
}

# Strategy-specific qualitative required-field aliases (so config enums can stay English
# while historical Spanish answers and prompts continue to validate cleanly)
_GENERIC_ENUM_ALIASES: Dict[str, str] = {
    **_CONFIDENCE_MAP,
    **_TONE_MAP,
    **_MOAT_STRENGTH_MAP,
    "volume": "volume",
    "volumen": "volume",
    "price": "price",
    "precio": "price",
    "new_products": "new_products",
    "nuevos_productos": "new_products",
    "geographies": "geographies",
    "geografias": "geographies",
    "acquisitions": "acquisitions",
    "adquisiciones": "acquisitions",
    "improving": "improving",
    "mejorando": "improving",
    "stable": "stable",
    "estables": "stable",
    "deteriorating": "deteriorating",
    "deteriorandose": "deteriorating",
    "sufficient": "sufficient",
    "suficiente": "sufficient",
    "insufficient": "insufficient",
    "insuficiente": "insufficient",
    "productive": "productive",
    "productiva": "productive",
    "doubtful": "doubtful",
    "dudosa": "doubtful",
    "long": "long",
    "larga": "long",
    "short": "short",
    "corta": "short",
    "healthy": "healthy",
    "sano": "healthy",
    "price_dependent": "price_dependent",
    "dependiente_de_precio": "price_dependent",
    "clear": "clear",
    "claro": "clear",
    "partial": "partial",
    "parcial": "partial",
    "none": "none",
    "ninguno": "none",
    "ninguna": "none",
    "bottom_up": "bottom_up",
    "abajo_arriba": "bottom_up",
    "calibrated_model": "calibrated_model",
    "modelo_calibrado": "calibrated_model",
    "historical": "historical",
    "historica": "historical",
    "mixed_way": "mixed",
    "mixta": "mixed",
    "gaining": "gaining",
    "gana": "gaining",
    "holding": "holding",
    "mantiene": "holding",
    "losing": "losing",
    "pierde": "losing",
}


def normalize_thesis_state(raw: Any, default: Optional[str] = "intact") -> Optional[str]:
    return _lookup(raw, _THESIS_STATE_MAP, default=default)


def normalize_confidence(raw: Any, default: Optional[str] = None) -> Optional[str]:
    return _lookup(raw, _CONFIDENCE_MAP, default=default)


def normalize_fact_type(raw: Any, default: Optional[str] = "inference") -> Optional[str]:
    return _lookup(raw, _FACT_TYPE_MAP, default=default)


def normalize_tone(raw: Any, default: Optional[str] = None) -> Optional[str]:
    return _lookup(raw, _TONE_MAP, default=default)


def normalize_resolution(raw: Any, default: Optional[str] = None) -> Optional[str]:
    return _lookup(raw, _RESOLUTION_MAP, default=default)


def normalize_slowdown_verdict(raw: Any, default: Optional[str] = None) -> Optional[str]:
    return _lookup(raw, _SLOWDOWN_VERDICT_MAP, default=default)


def normalize_moat_strength(raw: Any, default: Optional[str] = None) -> Optional[str]:
    return _lookup(raw, _MOAT_STRENGTH_MAP, default=default)


def normalize_moat_type(raw: Any, default: Optional[str] = None) -> Optional[str]:
    return _lookup(raw, _MOAT_TYPE_MAP, default=default)


def normalize_reconcile_verdict(raw: Any, default: Optional[str] = None) -> Optional[str]:
    return _lookup(raw, _RECONCILE_VERDICT_MAP, default=default)


def normalize_reconcile_area(raw: Any, default: Optional[str] = None) -> Optional[str]:
    return _lookup(raw, _RECONCILE_AREA_MAP, default=default)


def normalize_bias(raw: Any, default: Optional[str] = "in_line") -> Optional[str]:
    return _lookup(raw, _BIAS_MAP, default=default)


def normalize_alert_cause(raw: Any, default: Optional[str] = None) -> Optional[str]:
    return _lookup(raw, _ALERT_CAUSE_MAP, default=default)


def normalize_succession_kind(raw: Any, default: Optional[str] = None) -> Optional[str]:
    return _lookup(raw, _SUCCESSION_KIND_MAP, default=default)


def normalize_growth_direction(raw: Any, default: Optional[str] = None) -> Optional[str]:
    return _lookup(raw, _GROWTH_DIRECTION_MAP, default=default)


def normalize_fact_topic(raw: Any, default: Optional[str] = "other") -> Optional[str]:
    return _lookup(raw, _FACT_TOPIC_MAP, default=default)


def match_allowed_enum(raw: Any, allowed: Any) -> Optional[str]:
    """Match a value against an `allowed` collection, tolerating ES<->EN aliases.

    Returns the matching element from `allowed` (preserving the config's canonical token) or None.
    """
    if raw is None:
        return None
    allowed_list = list(allowed or ())
    if raw in allowed_list:
        return str(raw)
    f_raw = _fold(raw)
    c_raw = _GENERIC_ENUM_ALIASES.get(f_raw, f_raw)
    for item in allowed_list:
        f_it = _fold(item)
        if f_it == f_raw or _GENERIC_ENUM_ALIASES.get(f_it, f_it) == c_raw:
            return str(item)
    return None


# ---------------------------------------------------------------------------
# Language-agnostic segment detail parser (replaces Spanish-only regexes)
# ---------------------------------------------------------------------------

# Matches both legacy Spanish ("ingresos de 12 meses 1,234 M$ (45 % de los ingresos totales, parte de X)")
# and English ("12-month revenue $1,234M (45% of total revenue, part of X)" / "of axis total").
_SEG_ES_RE = re.compile(
    r"ingresos de (\d+) meses ([\d.,]+)\s*M\$\s*\((\d+)\s?%\s*(de los ingresos totales|del total del eje)(?:,\s*parte de ([^)]+))?\)",
    re.I,
)
_SEG_EN_RE = re.compile(
    r"(\d+)-month revenue \$?([\d.,]+)\s*M\s*\((\d+)\s?%\s*(of total revenue|of axis total)(?:,\s*part of ([^)]+))?\)",
    re.I,
)
_GEO_SHARE_RE = re.compile(
    r"\((\d+)\s?%\s*(?:de los ingresos totales|of total revenue)\)",
    re.I,
)


def parse_segment_detail(detail: Optional[str]) -> Optional[Dict[str, Any]]:
    """Extract structured segment figures from a `segment:*` signal detail in Spanish or English.

    Returns `{months, rev_m, share, is_total_basis, parent}` or `None` if unparseable.
    """
    txt = str(detail or "")
    if not txt:
        return None
    m = _SEG_ES_RE.search(txt)
    if m:
        basis_l = m.group(4).lower()
        is_total = basis_l == "de los ingresos totales"
    else:
        m = _SEG_EN_RE.search(txt)
        if not m:
            return None
        basis_l = m.group(4).lower()
        is_total = basis_l == "of total revenue"
    months = int(m.group(1))
    rev_str = m.group(2)
    # Handle integer thousands separators (",", "." when followed by 3 digits)
    if "," in rev_str and "." not in rev_str:
        parts = rev_str.split(",")
        rev_m = float("".join(parts)) if len(parts[-1]) == 3 else float(rev_str.replace(",", "."))
    else:
        rev_m = float(rev_str.replace(",", ""))
    share = int(m.group(3)) / 100.0
    parent = m.group(5).strip() if m.group(5) else None
    return {
        "months": months,
        "rev_m": rev_m,
        "share": share,
        "is_total_basis": is_total,
        "parent": parent,
    }


def parse_geo_share(detail: Optional[str]) -> Optional[float]:
    """Extract share of total revenue (0..1) from a geographic segment detail in Spanish or English."""
    parsed = parse_segment_detail(detail)
    if parsed and parsed["is_total_basis"]:
        return float(parsed["share"])
    m = _GEO_SHARE_RE.search(str(detail or ""))
    return int(m.group(1)) / 100.0 if m else None
