"""Strategy Laboratory (`src/lab.py`): create, edit, auto-calibrate, live-evaluate, backtest and activate
custom fundamental strategies from the web UI (`/lab`) or CLI (`honey_money lab`).

Drafts live in `data/lab/<slug>.json` until the user explicitly activates them, which validates and publishes
both custom strategy files under the data directory and refreshes SQLite `strategy_registry`.
"""
from __future__ import annotations

import copy
from collections import Counter
from datetime import date, datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import pickle
import re
import sqlite3
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np

from src.screening.config.settings import settings

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,38}$")

# Curated starter metrics grouped into 6 intuitive economic families.
# All 155 metrics in `src/financials/catalog.py` remain accessible via "Mostrar catálogo completo".
_FAMILIES_ES: List[Tuple[str, str]] = [
    ("crecimiento", "Crecimiento"),
    ("rentabilidad", "Rentabilidad del capital"),
    ("margenes_caja", "Márgenes y caja"),
    ("balance", "Balance y solvencia"),
    ("accionista", "Accionista y contabilidad"),
    ("valoracion", "Valoración y mercado"),
]
_FAMILIES_EN: List[Tuple[str, str]] = [
    ("crecimiento", "Growth"),
    ("rentabilidad", "Capital returns"),
    ("margenes_caja", "Margins & cash"),
    ("balance", "Balance sheet & solvency"),
    ("accionista", "Shareholder & accounting"),
    ("valoracion", "Valuation & market"),
]
_FAMILIES = _FAMILIES_ES

_FEATURED_METRICS: Dict[str, Tuple[str, bool]] = {
    # (family_key, higher_is_better)
    "revenue_cagr_3y": ("crecimiento", True),
    "revenue_growth_ttm_yoy": ("crecimiento", True),
    "revenue_per_share_cagr_3y_or_annual": ("crecimiento", True),
    "revenue_per_share_annual": ("crecimiento", True),
    "revenue_annual": ("crecimiento", True),
    "gross_profit_cagr_3y": ("crecimiento", True),
    "gross_profit_annual": ("crecimiento", True),
    "revenue_growth_volatility": ("crecimiento", False),
    "roic_annual": ("rentabilidad", True),
    "roic_with_losses_annual": ("rentabilidad", True),
    "roa": ("rentabilidad", True),
    "cfo_to_assets": ("rentabilidad", True),
    "cfo_to_assets_annual": ("rentabilidad", True),
    "asset_turnover": ("rentabilidad", True),
    "gross_margin_ttm": ("margenes_caja", True),
    "gross_margin_annual": ("margenes_caja", True),
    "operating_margin_ttm": ("margenes_caja", True),
    "operating_margin_annual": ("margenes_caja", True),
    "fcf_margin": ("margenes_caja", True),
    "fcf_after_sbc_ttm": ("margenes_caja", True),
    "maintenance_fcf_margin": ("margenes_caja", True),
    "pre_rnd_operating_margin_ttm": ("margenes_caja", True),
    "rnd_intensity_ttm": ("margenes_caja", True),
    "capex_intensity_ttm": ("margenes_caja", False),
    "net_debt_to_ebitda": ("balance", False),
    "net_debt_to_operating_income": ("balance", False),
    "interest_coverage": ("balance", True),
    "cash_runway_months": ("balance", True),
    "operating_income_ttm": ("balance", True),
    "diluted_shares_growth_yoy": ("accionista", False),
    "sbc_to_gross_profit_ttm": ("accionista", False),
    "sbc_to_revenue_annual": ("accionista", False),
    "accruals_to_assets": ("accionista", False),
    "acquisitions_to_revenue_3y": ("accionista", False),
    "shareholder_yield_ttm": ("accionista", True),
    "dividend_yield_ttm": ("accionista", True),
    "normalized_maintenance_fcf_rnd_to_ev": ("valoracion", True),
    "normalized_operating_income_rnd_to_ev": ("valoracion", True),
    "economic_fcf_after_sbc_rnd_to_ev": ("valoracion", True),
    "pre_rnd_maintenance_fcf_to_ev": ("valoracion", True),
    "fcf_after_sbc_to_ev": ("valoracion", True),
    "ebitda_to_ev": ("valoracion", True),
    "operating_income_to_ev": ("valoracion", True),
    "gross_profit_to_ev": ("valoracion", True),
    "ev_to_gross_profit": ("valoracion", False),
}

_AGGREGATE_LABELS_ES: Dict[str, str] = {
    "latest": "Último dato de la serie",
    "recency_mean": "Media ponderada reciente",
    "recency_slope": "Tendencia reciente (pendiente)",
    "recency_cv": "Estabilidad (coef. variación)",
    "cagr_blend": "CAGR compuesto multi-horizonte",
    "incremental": "Retorno incremental (ROIIC)",
    "growth_share": "Proporción de años creciendo",
    "mean_change": "Cambio medio anual",
    "change_std": "Volatilidad de cambios anuales",
    "decayed_drawdown": "Caída máxima amortiguada",
}
_AGGREGATE_LABELS_EN: Dict[str, str] = {
    "latest": "Latest value",
    "recency_mean": "Recency-weighted mean",
    "recency_slope": "Recent trend (slope)",
    "recency_cv": "Stability (coeff. of variation)",
    "cagr_blend": "Multi-horizon CAGR blend",
    "incremental": "Incremental return (ROIIC)",
    "growth_share": "Share of growth years",
    "mean_change": "Mean annual change",
    "change_std": "Annual change volatility",
    "decayed_drawdown": "Decayed max drawdown",
}
_AGGREGATE_LABELS = _AGGREGATE_LABELS_ES

# Accounting penalty signals exposed in Lab UI (`restatement_any` intentionally excluded from UI)
_SIGNAL_SPECS: List[Tuple[str, str, str, str, str]] = [
    (
        "restatement_material",
        "Reexpresión contable material",
        "Material accounting restatement",
        "La empresa tuvo que corregir errores graves en cuentas ya publicadas.",
        "The company had to correct serious errors in previously published financial statements.",
    ),
    (
        "material_weakness",
        "Fallo grave en controles contables",
        "Weak internal accounting controls",
        "La auditoría detectó fallos importantes en los controles internos para elaborar las cuentas.",
        "Auditors found material weaknesses in internal controls over financial reporting.",
    ),
    (
        "adverse_icfr",
        "Auditoría desfavorable de control contable",
        "Failed internal control audit",
        "El auditor concluyó que los controles contables internos de la empresa no son eficaces.",
        "The external auditor concluded that internal financial controls are ineffective.",
    ),
    (
        "qualified_opinion",
        "Auditoría con reservas del auditor",
        "Auditor reservations on financials",
        "El auditor no dio una aprobación limpia de las cuentas anuales o señaló salvedades relevantes.",
        "The external auditor issued a qualified opinion, flagging exceptions or scope limitations.",
    ),
    (
        "late_filing",
        "Retraso en informes SEC (NT 10-K/10-Q)",
        "Late SEC filing (NT 10-K/10-Q)",
        "La empresa notificó que no podía presentar a tiempo sus resultados trimestrales o anuales.",
        "The company notified the SEC that it could not file its quarterly or annual report on time.",
    ),
]

_SECTOR_PROFILE_LABELS: Dict[str, Tuple[str, str]] = {
    "DEFAULT": ("Empresas operativas (general)", "Operating companies (general)"),
    "BANK": ("Banca", "Banks"),
    "INSURANCE": ("Aseguradoras", "Insurance"),
    "REIT": ("REIT / Inmobiliario", "REITs / Real estate"),
    "COMMODITY": ("Materias primas y energía", "Commodities & energy"),
    "CYCLICAL": ("Cíclicas y utilities", "Cyclicals & utilities"),
    "BIOTECH": ("Biotech clínica (< 10 M$)", "Clinical biotech (< $10M rev.)"),
    "SPAC": ("SPACs", "SPACs"),
    "FUND": ("Fondos y BDCs", "Funds & BDCs"),
    "NO_COMMON": ("Sin acciones ordinarias", "Non-common shares"),
}

_METRIC_ACRONYMS: Dict[str, str] = {
    "roic": "ROIC", "roiic": "ROIIC", "roa": "ROA", "roe": "ROE", "roce": "ROCE",
    "fcf": "FCF", "ocf": "OCF", "cfo": "CFO", "sbc": "SBC", "ebitda": "EBITDA", "ebit": "EBIT",
    "ev": "EV", "ttm": "TTM", "cagr": "CAGR", "yoy": "YoY", "qoq": "QoQ", "ntm": "NTM",
    "rnd": "R&D", "capex": "CapEx", "da": "D&A", "sga": "SG&A", "eps": "EPS", "pe": "P/E",
    "adv": "ADV", "wc": "WC", "gp": "GP", "cv": "CV", "std": "Std", "usd": "USD",
    "1y": "1Y", "2y": "2Y", "3y": "3Y", "5y": "5Y", "10y": "10Y", "20d": "20D", "52w": "52W",
    "f": "F", "z": "Z",
}
_METRIC_JOINERS: Dict[str, str] = {
    "to": "/", "after": "after", "per": "per", "or": "or", "vs": "vs", "and": "&",
    "of": "of", "in": "in", "with": "with", "from": "from", "ex": "ex",
}


def humanize_metric_name(name: str) -> str:
    """Converts a snake_case metric identifier into a clean, underscore-free financial label."""
    raw = str(name or "").strip()
    if not raw:
        return ""
    tokens = [t for t in raw.split("_") if t]
    out: List[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i].lower()
        if tok == "pre" and i + 1 < len(tokens):
            nxt = tokens[i + 1].lower()
            nxt_lbl = _METRIC_ACRONYMS.get(nxt, nxt)
            out.append(("Pre-" if i == 0 else "pre-") + nxt_lbl)
            i += 2
            continue
        if tok in _METRIC_ACRONYMS:
            out.append(_METRIC_ACRONYMS[tok])
        elif tok in _METRIC_JOINERS and i > 0:
            out.append(_METRIC_JOINERS[tok])
        elif i == 0:
            out.append(tok.capitalize())
        else:
            out.append(tok)
        i += 1
    return " ".join(out)

_LOWER_IS_BETTER_TOKENS = (
    "debt", "volatility", "sbc", "accrual", "dilut", "capex", "issuance",
    "cuts", "burning", "drawdown", "ev_to_", "excess", "acquisitions",
    "stock_based_compensation", "interest_expense", "interest_paid", "leverage", "spike",
    "goodwill_share", "lease_liability", "shares_issued",
)
# Cash left after paying stock compensation is better when higher, despite the `sbc` token.
_HIGHER_DESPITE_TOKENS = ("after_sbc",)


# ---------------------------------------------------------------------------
# Directories & slug helpers
# ---------------------------------------------------------------------------

def lab_dir() -> Path:
    d = settings.DATA_DIR / "lab"
    d.mkdir(parents=True, exist_ok=True)
    return d


def lab_cache_dir() -> Path:
    d = settings.CACHE_DIR / "lab"
    d.mkdir(parents=True, exist_ok=True)
    return d


def strategies_dir() -> Path:
    from src.paths import user_strategies_dir
    return user_strategies_dir()


def deep_strategies_dir() -> Path:
    from src.paths import user_deep_strategies_dir
    return user_deep_strategies_dir()


def slugify(raw: str) -> str:
    txt = str(raw or "").strip().lower()
    for a, b in (("á", "a"), ("é", "e"), ("í", "i"), ("ó", "o"), ("ú", "u"), ("ñ", "n"), ("ü", "u")):
        txt = txt.replace(a, b)
    txt = re.sub(r"[^a-z0-9]+", "_", txt).strip("_")
    txt = txt[:36].strip("_")
    if len(txt) < 2:
        txt = "mi_estrategia"
    return txt


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_float(v: Any) -> Optional[float]:
    if v is None:
        return None
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Metric catalog & metadata for the Lab UI
# ---------------------------------------------------------------------------

def _infer_family(name: str, unit: str, window: str) -> Tuple[str, bool]:
    if name in _FEATURED_METRICS:
        return _FEATURED_METRICS[name]
    low = name.lower()
    hib = any(tok in low for tok in _HIGHER_DESPITE_TOKENS) or not any(tok in low for tok in _LOWER_IS_BETTER_TOKENS)
    if window == "MARKET" or "_to_ev" in low or "ev_to_" in low or low in ("market_cap", "enterprise_value", "price", "adv_20d"):
        return "valoracion", hib
    if any(t in low for t in ("cagr", "growth", "revenue", "sales")):
        return "crecimiento", hib
    if any(t in low for t in ("roic", "roiic", "roa", "roe", "turnover", "invested_capital", "cfo_to_assets")):
        return "rentabilidad", hib
    if any(t in low for t in ("margin", "fcf", "ocf", "capex", "rnd", "operating_income", "gross_profit", "ebitda", "cash_flow")):
        return "margenes_caja", hib
    if any(t in low for t in ("debt", "cash", "runway", "coverage", "current_ratio", "assets", "liabilities", "equity", "working_capital")):
        return "balance", hib
    return "accionista", hib


def _instant_metric_names() -> set:
    """Metrics already extracted by the existing active strategies (fast path)."""
    from src import strategy as S
    from src import strategy_registry as SR

    out: set = set()
    for spec in SR.all_strategies(include_inactive=False):
        try:
            out.update(S.metric_names(S.load(spec.cli_key)))
        except Exception:
            continue
    return out


def metric_catalog() -> Dict[str, Any]:
    """Full 155-metric catalog enriched with localized families, readable labels, featured flag & instant-cache indicator."""
    from src import i18n
    from src.financials.catalog import catalog
    from src.scoring.aggregate import AGGREGATES
    from src.scoring.integrity import SIGNALS
    from src.screening.sectors import profile_names
    from src import strategy_registry as SR

    is_en = i18n.active_lang() == "en"
    families = _FAMILIES_EN if is_en else _FAMILIES_ES
    agg_labels = _AGGREGATE_LABELS_EN if is_en else _AGGREGATE_LABELS_ES

    cat = catalog()
    instant_set = _instant_metric_names()
    items: List[Dict[str, Any]] = []
    metric_labels: Dict[str, str] = {}
    for name, m in sorted(cat.items()):
        fam, hib = _infer_family(name, m.unit, m.window)
        lbl = humanize_metric_name(name)
        metric_labels[name] = lbl
        items.append({
            "name": name,
            "label": lbl,
            "family": fam,
            "featured": name in _FEATURED_METRICS,
            "instant": name in instant_set,
            "higher_is_better": hib,
            "window": m.window,
            "unit": m.unit,
            "is_series": m.unit == "SERIES",
            "definition": m.definition,
        })

    by_family: Dict[str, List[Dict[str, Any]]] = {k: [] for k, _ in families}
    for it in items:
        by_family.setdefault(it["family"], []).append(it)

    signals_out = [
        {
            "key": key,
            "label": en_lbl if is_en else es_lbl,
            "help": en_help if is_en else es_help,
        }
        for key, es_lbl, en_lbl, es_help, en_help in _SIGNAL_SPECS
        if key in SIGNALS
    ]

    all_sector_profiles = sorted(profile_names())
    # Put DEFAULT (Operating companies) first, then the rest alphabetically
    ordered_profiles = (["DEFAULT"] if "DEFAULT" in all_sector_profiles else []) + [
        p for p in all_sector_profiles if p != "DEFAULT"
    ]
    sector_profiles_info = [
        {
            "key": sp,
            "label": (_SECTOR_PROFILE_LABELS.get(sp, (sp, sp))[1 if is_en else 0]),
            "default_included": sp == "DEFAULT",
        }
        for sp in ordered_profiles
    ]

    macro_profiles = (
        [
            {"key": "defensive_value", "label": "Defensive / Value (low multiples & cash)"},
            {"key": "quality_growth", "label": "Quality & growth (Compounder)"},
            {"key": "small_asymmetry", "label": "Small Cap (asymmetry & high growth)"},
            {"key": "neutral", "label": "Neutral (no macro tilt)"},
        ]
        if is_en
        else [
            {"key": "defensive_value", "label": "Defensiva / Value (múltiplos bajos y caja)"},
            {"key": "quality_growth", "label": "Calidad y crecimiento (Compounder)"},
            {"key": "small_asymmetry", "label": "Small Cap (asimetría y alto crecimiento)"},
            {"key": "neutral", "label": "Neutral (sin sesgo macro)"},
        ]
    )
    macro_profile_labels = {mp["key"]: mp["label"] for mp in macro_profiles}

    operators = (
        [
            {"key": "GTE", "label": "≥ (at least)"},
            {"key": "GT", "label": "> (greater than)"},
            {"key": "LTE", "label": "≤ (at most)"},
            {"key": "LT", "label": "< (less than)"},
            {"key": "EQ", "label": "= (equal to)"},
        ]
        if is_en
        else [
            {"key": "GTE", "label": "≥ (mayor o igual)"},
            {"key": "GT", "label": "> (mayor que)"},
            {"key": "LTE", "label": "≤ (menor o igual)"},
            {"key": "LT", "label": "< (menor que)"},
            {"key": "EQ", "label": "= (igual a)"},
        ]
    )

    from src.deep import config as DC
    from src.portfolio.market import FF12_LABELS, FF12_LABELS_EN
    from src.screening.sectors import industry_names

    ind_labels_map = FF12_LABELS_EN if is_en else FF12_LABELS
    industries_info = [
        {"key": code, "label": ind_labels_map.get(code, code)}
        for code in industry_names()
    ]

    global_tg = float(DC.load()["valuation"]["terminal_growth"])
    templates_out = []
    for s in SR.all_strategies(include_inactive=False):
        try:
            dp_tpl = DC.strategy_profile(s.strategy_id)
        except Exception:
            dp_tpl = {}
        sc_tpl = dp_tpl.get("scenarios") or {}
        fr_tpl = dp_tpl.get("framing") or {}
        tp_tpl = fr_tpl.get("thesis_prompt") or {}
        templates_out.append({
            "key": s.cli_key,
            "strategy_id": s.strategy_id,
            "label": s.display_name,
            "short": s.short,
            "color": s.color,
            "discount_rate_pct": round(float(sc_tpl.get("discount_rate") or 0.10) * 100.0, 1),
            "terminal_growth_pct": round(float(sc_tpl.get("terminal_growth") or global_tg) * 100.0, 2),
            "danger_short_label": fr_tpl.get("danger_short_label") or "",
            "strategy_focus": tp_tpl.get("strategy_focus") or "",
        })

    return {
        "families": [{"key": k, "label": lbl} for k, lbl in families],
        "items": items,
        "metric_labels": metric_labels,
        "by_family": by_family,
        "featured_count": sum(1 for x in items if x["featured"]),
        "total_count": len(items),
        "aggregates": [{"key": k, "label": agg_labels.get(k, k)} for k in sorted(AGGREGATES)],
        "signals": signals_out,
        "sector_profiles": ordered_profiles,
        "sector_profiles_info": sector_profiles_info,
        "industries_info": industries_info,
        "macro_profiles": macro_profiles,
        "macro_profile_labels": macro_profile_labels,
        "operators": operators,
        "yield_metrics": [
            it for it in items
            if it["window"] == "MARKET" and it["unit"] == "RATIO"
        ],
        "growth_metrics": [
            it for it in items
            if it["unit"] == "RATIO" and ("cagr" in it["name"] or "growth" in it["name"])
        ],
        "templates": templates_out,
    }


# ---------------------------------------------------------------------------
# Draft CRUD, validation & activation
# ---------------------------------------------------------------------------

def _draft_path(slug: str) -> Path:
    if not _SLUG_RE.match(slug):
        raise ValueError(f"Identificador de borrador no válido: {slug!r}")
    return lab_dir() / f"{slug}.json"


def _eval_path(slug: str) -> Path:
    return lab_dir() / f"{slug}_eval.json"


def _inspect_path(slug: str) -> Path:
    return lab_cache_dir() / f"{slug}_inspect.json"


def _backtest_path(slug: str) -> Path:
    return lab_dir() / f"{slug}_backtest.json"


def _norm_alias(raw: Any) -> str:
    return str(raw or "").strip().lower().replace("_", "-")


def _draft_identifiers(slug: str, strat: Optional[Dict[str, Any]] = None) -> set:
    """Every name the registry would resolve to this draft once published (id, CLI key, file stem, aliases)."""
    meta = (strat or {}).get("metadata") or {}
    sid = str((strat or {}).get("strategy_id") or slug.upper())
    names = {slug, sid, meta.get("cli_key") or slug, meta.get("short") or ""}
    names |= {str(a) for a in (meta.get("aliases") or [])}
    return {_norm_alias(n) for n in names if str(n).strip()}


def _identity_conflict(slug: str, strat: Optional[Dict[str, Any]] = None, own_ok: bool = True) -> Optional[str]:
    """Name of the installed strategy that this draft would overwrite or shadow, or None.

    With `own_ok`, the draft's own published file (`<slug>.json` with the same strategy_id) is not a
    conflict: re-activating it updates it in place. A built-in strategy is never a draft's own file
    (in a repository checkout the user folder and the built-in folder are the same)."""
    from src import strategy_registry as SR

    builtin = ("VALUE_INVESTING", "MID_LARGE_COMPOUNDER", "SMALL_CAP_ASYMMETRY")
    own_path = (strategies_dir() / f"{slug}.json").resolve()
    sid = str((strat or {}).get("strategy_id") or slug.upper()).strip().upper()
    mine = _draft_identifiers(slug, strat)
    for spec in SR.all_strategies(include_inactive=True):
        same_file = spec.config_path.resolve() == own_path
        if own_ok and same_file and spec.strategy_id == sid and sid not in builtin:
            continue
        theirs = {_norm_alias(a) for a in spec.aliases} | {_norm_alias(spec.strategy_id), _norm_alias(spec.cli_key)}
        if same_file or spec.strategy_id == sid or mine & theirs:
            return spec.display_name
    return None


def _sync_registry() -> None:
    """Re-reads the strategy files and mirrors them in SQLite `strategy_registry` (no app restart)."""
    from src import strategy_registry as SR
    from src.db import connect

    SR.clear_cache()
    conn = connect()
    try:
        SR.sync_strategy_registry(conn, commit=True)
    finally:
        conn.close()


def list_drafts() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for p in sorted(lab_dir().glob("*.json")):
        if p.name.endswith("_eval.json") or p.name.endswith("_backtest.json"):
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(d, dict) or "strategy" not in d:
            continue
        slug = d.get("slug") or p.stem
        st = d["strategy"]
        meta = st.get("metadata") or {}
        has_eval = _eval_path(slug).is_file()
        has_bt = _backtest_path(slug).is_file()
        pub_path = strategies_dir() / f"{slug}.json"
        out.append({
            "slug": slug,
            "strategy_id": st.get("strategy_id", slug.upper()),
            "display_name": meta.get("display_name") or st.get("strategy_id", slug),
            "version": st.get("strategy_version", "1.0.0"),
            "source_strategy_id": d.get("source_strategy_id"),
            "updated_at": d.get("updated_at"),
            "published": pub_path.is_file(),
            "has_eval": has_eval,
            "has_backtest": has_bt,
            "macro_profile": meta.get("macro_profile", "value"),
            "color": meta.get("color", "#2563eb"),
            "quality_exp": (st.get("selection") or {}).get("quality_exponent"),
            "auto_threshold": (st.get("selection") or {}).get("auto_threshold"),
            "pillars_count": len(((st.get("quality") or {}).get("pillars") or {})),
        })
    out.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
    return out


def list_workspace() -> Dict[str, Any]:
    """Summary of all installed strategies + local Lab drafts for Pestaña 1."""
    from src import strategy as S
    from src import strategy_registry as SR

    installed: List[Dict[str, Any]] = []
    for spec in SR.all_strategies(include_inactive=True):
        try:
            cfg = S.load(spec.cli_key)
        except Exception:
            cfg = {}
        hyg = cfg.get("hygiene") or {}
        sel = cfg.get("selection") or {}
        em = cfg.get("exit_monitoring") or {}
        mcap = hyg.get("market_cap_usd") or [None, None]
        installed.append({
            "strategy_id": spec.strategy_id,
            "cli_key": spec.cli_key,
            "slug": spec.config_path.stem,
            "display_name": spec.display_name,
            "short": spec.short,
            "version": cfg.get("strategy_version") or getattr(spec, "strategy_version", ""),
            "active": spec.active,
            "color": spec.color,
            "macro_profile": spec.macro_profile,
            "benchmark": spec.benchmark,
            "mcap_min_m": round(mcap[0] / 1e6, 0) if mcap and mcap[0] else None,
            "mcap_max_m": round(mcap[1] / 1e6, 0) if mcap and mcap[1] else None,
            "quality_exp": sel.get("quality_exponent"),
            "auto_threshold": sel.get("auto_threshold"),
            "manual_threshold": sel.get("manual_threshold"),
            "exit_mode": em.get("deterioration_mode"),
            "overextension_sma": em.get("overextension_sma_weeks"),
            "is_builtin": spec.strategy_id in ("VALUE_INVESTING", "MID_LARGE_COMPOUNDER", "SMALL_CAP_ASYMMETRY"),
            "description": cfg.get("description", ""),
        })
    return {
        "installed": installed,
        "drafts": list_drafts(),
    }


def create_draft(
    source_key: str,
    display_name: str,
    slug: Optional[str] = None,
    color: str = "#7c3aed",
) -> Dict[str, Any]:
    """Clones an existing strategy (FAST + DEEP profile) into a fresh editable draft in `data/lab/`."""
    from src import strategy as S
    from src import strategy_registry as SR
    from src.deep import config as DC

    src_strat = copy.deepcopy(S.load(source_key))
    src_sid = src_strat["strategy_id"]
    try:
        src_deep = copy.deepcopy(DC.strategy_profile(src_sid))
    except KeyError as exc:
        raise ValueError(f"Missing DEEP profile / Falta el perfil DEEP: {src_sid}") from exc

    base_slug = slugify(slug or display_name)
    final_slug = base_slug
    idx = 2
    while _draft_path(final_slug).is_file() or _identity_conflict(final_slug, own_ok=False) is not None:
        final_slug = f"{base_slug[:32]}_{idx}"
        idx += 1

    new_sid = final_slug.upper()
    cli_key = final_slug.replace("_", "-")
    clean_name = (display_name or final_slug).strip()

    existing_orders = [s.order for s in SR.all_strategies(include_inactive=True)]
    next_order = (max(existing_orders) + 10) if existing_orders else 40

    src_strat["strategy_id"] = new_sid
    src_strat["strategy_version"] = "1.0.0"
    src_strat["description"] = f"Estrategia personalizada «{clean_name}» creada en el Laboratorio a partir de {src_sid}."
    meta = dict(src_strat.get("metadata") or {})
    meta.update({
        "display_name": clean_name,
        "cli_key": cli_key,
        "aliases": sorted({cli_key, final_slug, new_sid.lower()}),
        # `short` is an identifier (registry alias, Macro placeholders), never the display name.
        "short": final_slug,
        "color": color or meta.get("color") or "#7c3aed",
        "order": next_order,
        "active": True,
    })
    src_strat["metadata"] = meta

    src_deep["strategy_id"] = new_sid
    src_deep["version"] = "1.0.0"
    src_deep["description"] = f"Perfil DEEP para «{clean_name}» (plantilla base {src_sid})."

    draft = {
        "slug": final_slug,
        "source_strategy_id": src_sid,
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "strategy": src_strat,
        "deep_profile": src_deep,
    }
    save_draft(final_slug, draft)
    return draft


def load_draft(slug: str) -> Optional[Dict[str, Any]]:
    p = _draft_path(slug)
    if not p.is_file():
        return None
    d = json.loads(p.read_text(encoding="utf-8"))
    d["slug"] = slug
    d["published"] = (strategies_dir() / f"{slug}.json").is_file()
    ep = _eval_path(slug)
    if ep.is_file():
        try:
            d["last_eval"] = json.loads(ep.read_text(encoding="utf-8"))
        except Exception:
            d["last_eval"] = None
    else:
        d["last_eval"] = None
    bp = _backtest_path(slug)
    if bp.is_file():
        try:
            d["last_backtest"] = json.loads(bp.read_text(encoding="utf-8"))
        except Exception:
            d["last_backtest"] = None
    else:
        d["last_backtest"] = None
    for key in ("last_eval", "last_backtest"):
        result = d.get(key)
        # A result without the fingerprint of the current draft and engine (also one saved before results
        # carried it) is kept on disk but never shown as current: evaluate or simulate again.
        if result and result.get("fingerprint") != _evaluation_fingerprint(d):
            d[key] = None
            d[f"{key}_stale"] = True
    return d


def save_draft(slug: str, draft: Dict[str, Any]) -> Dict[str, Any]:
    p = _draft_path(slug)
    to_write = {
        "slug": slug,
        "source_strategy_id": draft.get("source_strategy_id"),
        "deep_template_applied": draft.get("deep_template_applied"),
        "created_at": draft.get("created_at") or _now_iso(),
        "updated_at": _now_iso(),
        "strategy": draft["strategy"],
        "deep_profile": draft["deep_profile"],
    }
    _write_json_atomic(p, to_write)
    return to_write


def delete_draft(slug: str) -> bool:
    removed = False
    for p in (_draft_path(slug), _eval_path(slug), _inspect_path(slug), _backtest_path(slug)):
        if p.is_file():
            p.unlink()
            removed = True
    return removed


def validate_draft(draft: Dict[str, Any]) -> Dict[str, Any]:
    """Validates both the FAST strategy JSON and paired DEEP profile JSON using production validators."""
    from src.financials.catalog import require
    from src import strategy as S

    errors: List[str] = []
    warnings: List[str] = []
    strat = draft.get("strategy")
    deep_prof = draft.get("deep_profile")
    if not isinstance(strat, dict):
        return {"valid": False, "errors": ["Falta el objeto `strategy`."], "warnings": []}

    try:
        S._check(strat, f"Draft {draft.get('slug', '')}")
    except Exception as exc:
        errors.append(str(exc))
    else:
        try:
            mnames = S.metric_names(strat)
            require(mnames, f"Draft {draft.get('slug', '')}")
        except Exception as exc:
            errors.append(str(exc))

        # Check pillar weights sum ~ 1.0 (helpful UX warning)
        pillars = (strat.get("quality") or {}).get("pillars") or {}
        if not pillars:
            errors.append("La estrategia necesita al menos un pilar de calidad.")
        else:
            pw_sum = sum(float(p.get("weight") or 0.0) for p in pillars.values())
            if abs(pw_sum - 1.0) > 0.02:
                warnings.append(f"Los pesos de los pilares suman {pw_sum*100:.1f} % (conviene que sumen 100 %).")
            for pid, p in pillars.items():
                mw_sum = sum(float(m.get("weight") or 0.0) for m in (p.get("metrics") or {}).values())
                if not p.get("metrics"):
                    errors.append(f"El pilar «{pid}» no tiene ninguna métrica.")
                elif abs(mw_sum - 1.0) > 0.02:
                    warnings.append(f"Las métricas del pilar «{pid}» suman {mw_sum*100:.1f} % (se reponderan a 100 %).")

        # Check whether any metric requires companyfacts extraction
        instant = _instant_metric_names()
        try:
            non_instant = sorted(set(S.metric_names(strat)) - instant)
            if non_instant:
                warnings.append(
                    f"Usa {len(non_instant)} métrica(s) fuera del caché rápido ({', '.join(non_instant[:4])}"
                    + ("…" if len(non_instant) > 4 else "")
                    + "): se extraerán automáticamente de companyfacts.zip."
                )
        except Exception:
            pass

    if not isinstance(deep_prof, dict):
        errors.append("Falta el perfil DEEP (`deep_profile`).")
    else:
        if deep_prof.get("strategy_id") != strat.get("strategy_id"):
            errors.append("El `strategy_id` del perfil DEEP no coincide con el de la estrategia FAST.")
        dr = ((deep_prof.get("scenarios") or {}).get("discount_rate"))
        if not isinstance(dr, (int, float)) or not (0.04 <= float(dr) <= 0.25):
            errors.append("La tasa de descuento DEEP debe estar entre 4 % y 25 %.")

    em = strat.get("exit_monitoring") or {}
    if em.get("deterioration_mode", "quality_or_mandate") not in (
        "combined_below", "quality_only", "mandate_only", "quality_or_mandate"
    ):
        errors.append("Modo de deterioro desconocido / Unknown deterioration mode")
    if em.get("deterioration_persist_runs", 1) not in (1, 2, 3, 4):
        errors.append("Persistencia: 1–4 periodos / Persistence: 1–4 periods")
    if em.get("overextension_sma_weeks") and not em.get("overextension_vprof_below"):
        errors.append("SMA sin umbral vProf / SMA without vProf threshold")
    if em.get("overextension_step1_sma_weeks") and not (
        em.get("overextension_sma_weeks") and em.get("overextension_exit_split")
    ):
        errors.append("Falta la segunda media o el reparto / Missing second SMA or exit split")
    return {"valid": not errors, "errors": errors, "warnings": warnings}


def _publish(files: Dict[Path, Dict[str, Any]]) -> None:
    """Roll back the files if publication or the registry transaction fails."""
    from src import strategy_registry as SR
    from src.paths import exclusive_access

    with exclusive_access(lab_cache_dir() / "publish.lock"):
        old = {p: p.read_bytes() if p.exists() else None for p in files}
        try:
            for path, data in files.items():
                _write_json_atomic(path, data)
            _sync_registry()
        except Exception:
            for path, raw in old.items():
                if raw is None:
                    path.unlink(missing_ok=True)
                else:
                    tmp = path.with_suffix(".restore")
                    tmp.write_bytes(raw)
                    tmp.replace(path)
            SR.clear_cache()
            raise


def activate_draft(slug: str) -> Dict[str, Any]:
    """Publish both custom profiles and refresh SQLite together."""
    draft = load_draft(slug)
    if draft is None:
        raise ValueError(f"Borrador «{slug}» no encontrado.")
    v = validate_draft(draft)
    if not v["valid"]:
        raise ValueError("No se puede activar: " + " | ".join(v["errors"]))
    clash = _identity_conflict(slug, draft["strategy"])
    if clash:
        raise ValueError(
            f"No se puede activar: el identificador, la clave o un alias coinciden con la estrategia instalada «{clash}». "
            "Crea una copia con otro nombre."
        )

    strat = copy.deepcopy(draft["strategy"])
    deep_prof = copy.deepcopy(draft["deep_profile"])
    meta = dict(strat.get("metadata") or {})
    meta["active"] = True
    strat["metadata"] = meta
    deep_prof["strategy_id"] = strat["strategy_id"]

    s_path = strategies_dir() / f"{slug}.json"
    d_path = deep_strategies_dir() / f"{slug}.json"
    # A re-activation that changes the rules publishes a new version: FAST cutoffs record the version they used.
    strat["strategy_version"] = _next_version(s_path, strat, "strategy_version")
    deep_prof["version"] = _next_version(d_path, deep_prof, "version")
    s_path.parent.mkdir(parents=True, exist_ok=True)
    d_path.parent.mkdir(parents=True, exist_ok=True)
    stored = json.loads(_draft_path(slug).read_text(encoding="utf-8"))
    stored.update(strategy=strat, deep_profile=deep_prof, updated_at=_now_iso())
    _publish({s_path: strat, d_path: deep_prof, _draft_path(slug): stored})

    return {
        "slug": slug,
        "strategy_id": strat["strategy_id"],
        "cli_key": meta.get("cli_key") or slug.replace("_", "-"),
        "strategy_path": str(s_path),
        "deep_profile_path": str(d_path),
    }


def _write_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _bump_minor(version: str) -> str:
    """New rules are a minor version: the app then marks earlier FAST cutoffs as outdated (X.Y.Z patches are not)."""
    parts = [int(x) if x.isdigit() else 0 for x in str(version or "1.0.0").split(".")[:3]]
    parts += [0] * (3 - len(parts))
    return f"{parts[0]}.{parts[1] + 1}.0"


def _version_tuple(version: str) -> Tuple[int, ...]:
    return tuple(int(x) if x.isdigit() else 0 for x in str(version or "0").split(".")[:3])


def _next_version(published: Path, new: Dict[str, Any], key: str) -> str:
    """Version to publish: unchanged when the rules equal the published file, else one minor above both."""
    draft_v = str(new.get(key) or "1.0.0")
    if not published.is_file():
        return draft_v
    try:
        old = json.loads(published.read_text(encoding="utf-8"))
    except ValueError:
        return draft_v
    old_v = str(old.get(key) or "1.0.0")
    def rules(d: Dict[str, Any]) -> Dict[str, Any]:  # names, colours and texts do not change the rules
        return {k: v for k, v in d.items() if k not in (key, "metadata", "description")}

    if rules(old) == rules(new):
        return old_v
    return _bump_minor(max(draft_v, old_v, key=_version_tuple))


def set_strategy_active(slug_or_id: str, active: bool) -> Dict[str, Any]:
    """Toggles `metadata.active` on an installed strategy JSON (archive/reactivate without losing DB history)."""
    from src import strategy_registry as SR

    spec = SR.get_strategy(slug_or_id, include_inactive=True)
    if spec is None or not spec.config_path.is_file():
        raise ValueError(f"Estrategia «{slug_or_id}» no encontrada.")
    data = json.loads(spec.config_path.read_text(encoding="utf-8"))
    meta = dict(data.get("metadata") or {})
    meta["active"] = bool(active)
    data["metadata"] = meta
    _publish({spec.config_path: data})
    return {"strategy_id": spec.strategy_id, "active": bool(active)}


# ---------------------------------------------------------------------------
# Form-to-JSON helpers (Filter, Scoring, DEEP & Exits)
# ---------------------------------------------------------------------------

def extract_flat_mandate_rules(strat: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], bool]:
    """Returns `(flat_rules, has_complex_rules)` for clean visual editing of top-level `all` mandate nodes."""
    mand = strat.get("mandate") or {}
    children = mand.get("all") if isinstance(mand, dict) and "all" in mand else ([mand] if "metric" in mand else [])
    flat: List[Dict[str, Any]] = []
    complex_found = not ("all" in mand or "metric" in mand)
    for ch in children:
        if isinstance(ch, dict) and "metric" in ch:
            flat.append({
                "id": ch.get("id") or f"rule_{len(flat)+1}",
                "metric": ch["metric"],
                "op": ch.get("op", "GTE"),
                "value": ch.get("value", 0.0),
                "reason": ch.get("reason") or "",
                "if_missing": ch.get("if_missing", "insufficient"),
                "if_non_positive": ch.get("if_non_positive", "insufficient"),
            })
        else:
            complex_found = True
    return flat, complex_found


def apply_filter_edits(
    draft: Dict[str, Any],
    *,
    display_name: str,
    mcap_min_m: Optional[float],
    mcap_max_m: Optional[float],
    exclude_profiles: Optional[List[str]] = None,
    exclude_foreign: bool,
    flat_rules: List[Dict[str, Any]],
    keep_complex_rules: bool = True,
    exclude_industries: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Updates Hygiene & Mandate rules cleanly while preserving any complex conditional/by_profile nodes if requested."""
    strat = draft["strategy"]
    if display_name.strip():
        meta = dict(strat.get("metadata") or {})
        meta["display_name"] = display_name.strip()
        strat["metadata"] = meta

    hyg = dict(strat.get("hygiene") or {})
    lo = float(mcap_min_m) * 1e6 if (mcap_min_m is not None and mcap_min_m > 0) else None
    hi = float(mcap_max_m) * 1e6 if (mcap_max_m is not None and mcap_max_m > 0) else None
    hyg["market_cap_usd"] = [lo, hi]
    if exclude_profiles is not None:
        new_ex = list(dict.fromkeys(exclude_profiles))
        if set(new_ex) != set(hyg.get("exclude_profiles") or []):
            hyg["exclude_profiles"] = sorted(new_ex)
    if exclude_industries is not None:
        clean_ind = sorted(dict.fromkeys(exclude_industries))
        if clean_ind:
            hyg["exclude_industries"] = clean_ind
        else:
            hyg.pop("exclude_industries", None)
    hyg["exclude_foreign_issuers"] = bool(exclude_foreign)
    strat["hygiene"] = hyg

    # Rules keep their id, position (the first failing rule is the exclusion reason shown) and the options
    # the form does not show. A rule whose metric, operator or value changed gets a reason that says so.
    orig_mand = strat.get("mandate") or {}
    if "all" in orig_mand:
        orig_nodes = list(orig_mand["all"])
    elif orig_mand:
        orig_nodes = [orig_mand]
    else:
        orig_nodes = []
    by_id = {n.get("id"): n for n in orig_nodes if isinstance(n, dict) and "metric" in n and n.get("id")}

    built: Dict[str, Dict[str, Any]] = {}
    new_nodes: List[Dict[str, Any]] = []
    for idx, r in enumerate(flat_rules, start=1):
        m = str(r.get("metric") or "").strip()
        if not m:
            continue
        op = str(r.get("op") or "GTE").upper()
        val = float(r.get("value", 0.0))
        rid = str(r.get("id") or "").strip()
        prev = by_id.get(rid) if rid else None
        node: Dict[str, Any] = copy.deepcopy(prev) if prev else {"id": rid or f"mand_{idx}_{m[:12]}"}
        unchanged = prev is not None and (prev.get("metric"), str(prev.get("op") or "GTE").upper(), float(prev.get("value", 0.0))) == (m, op, val)
        node.update({"metric": m, "op": op, "value": val})
        node["reason"] = str(prev.get("reason")) if unchanged and prev.get("reason") else (
            str(r.get("reason") or "").strip() if not prev and r.get("reason") else f"{m} {op} {val:.10g}"
        )
        if r.get("if_missing") in ("fail", "pass"):
            node["if_missing"] = r["if_missing"]
        else:
            node.pop("if_missing", None)
        if r.get("if_non_positive") == "fail":
            node["if_non_positive"] = "fail"
        if prev is not None:
            built[rid] = node
        else:
            new_nodes.append(node)

    all_nodes: List[Dict[str, Any]] = []
    for n in orig_nodes:
        is_atomic = isinstance(n, dict) and "metric" in n
        if is_atomic and n.get("id") in built:
            all_nodes.append(built[n["id"]])
        elif not is_atomic and keep_complex_rules:
            all_nodes.append(n)
    all_nodes += new_nodes
    if not all_nodes:
        all_nodes = [{"id": "rev_pos", "metric": "revenue_ttm", "op": "GT", "value": 0.0, "reason": "Revenue <= 0"}]
    root = {k: v for k, v in orig_mand.items() if k != "all"} if "all" in orig_mand else {}
    strat["mandate"] = {"id": root.pop("id", "mandate_root"), **root, "all": all_nodes}
    return draft


def apply_scoring_edits(
    draft: Dict[str, Any],
    *,
    pillars_payload: List[Dict[str, Any]],
    peer_group_by: str,
    valuation_yields: List[Dict[str, Any]],
    min_quality: float,
    quality_exponent: float,
    auto_threshold: float,
    manual_threshold: float,
    max_auto_companies: int,
    penalty_floor: float,
    active_signals: List[str],
    signal_factor: float = 0.85,
) -> Dict[str, Any]:
    """Updates Quality pillars/metrics/curves, Penalties, Valuation yields and Selection gates."""
    from src.financials.catalog import catalog

    cat = catalog()
    strat = draft["strategy"]
    q = copy.deepcopy(strat["quality"])

    new_pillars: Dict[str, Any] = {}
    uses_peer_or_blend = False
    used_aggregates: set = set()
    used_mids: set = set()
    # Settings the form does not show (missing-data policy, input parameters such as the ROIIC base) are kept
    # for every metric that still reads the same catalog variable: saving an untouched clone changes nothing.
    prev_metrics = {mid: m for p in (q.get("pillars") or {}).values() for mid, m in (p.get("metrics") or {}).items()}

    total_pw = sum(max(0.0, float(p.get("weight") or 0.0)) for p in pillars_payload) or 1.0
    for p in pillars_payload:
        pid = slugify(p.get("id") or p.get("name") or "pilar")
        pw = round(max(0.0, float(p.get("weight") or 0.0)) / total_pw, 4)
        ms_in = p.get("metrics") or []
        if not ms_in:
            continue
        tot_mw = sum(max(0.0, float(m.get("weight") or 0.0)) for m in ms_in) or 1.0
        new_ms: Dict[str, Any] = {}
        for m in ms_in:
            cat_metric = str(m.get("catalog_metric") or "").strip()
            if not cat_metric or cat_metric not in cat:
                continue
            mid = slugify(m.get("id") or cat_metric)
            while mid in used_mids:
                mid = f"{mid}_2"
            used_mids.add(mid)
            mw = round(max(0.0, float(m.get("weight") or 0.0)) / tot_mw, 4)
            is_series = cat[cat_metric].unit == "SERIES"
            prev = prev_metrics.get(mid) or {}
            prev_inp = prev.get("input") or {}
            same_var = (prev_inp.get("series") or prev_inp.get("metric")) == cat_metric
            if is_series:
                agg = str(m.get("aggregate") or "recency_mean")
                used_aggregates.add(agg)
                inp: Dict[str, Any] = {"series": cat_metric, "aggregate": agg}
                if same_var and prev_inp.get("aggregate") == agg:
                    inp = {**copy.deepcopy(prev_inp), **inp}
            else:
                inp = {"metric": cat_metric}
                if same_var:
                    inp = {**copy.deepcopy(prev_inp), **inp}

            norm = str(m.get("normalization") or "peer")
            hib = bool(m.get("higher_is_better", True))
            if norm in ("peer", "blend"):
                uses_peer_or_blend = True
            if norm == "peer":
                sc: Dict[str, Any] = {"normalization": "peer", "higher_is_better": hib}
            else:
                raw_pts = m.get("curve") or []
                pts: List[List[float]] = []
                for pt in raw_pts:
                    if isinstance(pt, (list, tuple)) and len(pt) == 2:
                        pts.append([float(pt[0]), float(pt[1])])
                pts.sort(key=lambda pair: pair[0])
                # Deduplicate identical x values
                dedup_pts: List[List[float]] = []
                for x_v, s_v in pts:
                    if dedup_pts and abs(x_v - dedup_pts[-1][0]) < 1e-9:
                        x_v = dedup_pts[-1][0] + 1e-4
                    dedup_pts.append([round(x_v, 4), round(max(0.0, min(100.0, s_v)), 1)])
                if len(dedup_pts) < 2:
                    dedup_pts = [[0.0, 0.0], [0.25, 100.0]] if hib else [[0.0, 100.0], [3.0, 0.0]]
                if norm == "blend":
                    aw = max(0.1, min(0.9, float(m.get("absolute_weight", 0.5))))
                    sc = {"normalization": "blend", "curve": dedup_pts, "higher_is_better": hib, "absolute_weight": round(aw, 2)}
                else:
                    sc = {"normalization": "absolute", "curve": dedup_pts}

            new_ms[mid] = {"weight": mw, "input": inp, "score": sc}
            if same_var and "missing" in prev:
                new_ms[mid]["missing"] = copy.deepcopy(prev["missing"])
        if new_ms:
            new_pillars[pid] = {"weight": pw, "metrics": new_ms}

    if new_pillars:
        q["pillars"] = new_pillars

    # Keep quality.peers & quality.recency strictly compliant with src/strategy.py validator
    if uses_peer_or_blend:
        q["peers"] = {
            "group_by": peer_group_by if peer_group_by in ("industry", "business_model", "profile", "none") else "industry",
            "min_group_size": int((q.get("peers") or {}).get("min_group_size") or 10),
        }
    else:
        q.pop("peers", None)

    rec = dict(q.get("recency") or {})
    rec.setdefault("period_weights", [0.35, 0.25, 0.20, 0.12, 0.08])
    rec.setdefault("transition_weights", [0.40, 0.30, 0.20, 0.10])
    if "cagr_blend" in used_aggregates:
        rec.setdefault("cagr_span_weights", {"3": 0.5, "5": 0.5})
    else:
        rec.pop("cagr_span_weights", None)
    if "decayed_drawdown" in used_aggregates:
        rec.setdefault("drawdown_decay_per_year", 0.85)
        rec.setdefault("drawdown_min_factor", 0.4)
    else:
        rec.pop("drawdown_decay_per_year", None)
        rec.pop("drawdown_min_factor", None)
    q["recency"] = rec
    strat["quality"] = q

    # Penalties: keep non-signal rules + rebuild signal rules cleanly from active_signals
    pen = copy.deepcopy(strat.get("penalties") or {"floor": 0.5, "lookback_years": 3, "rules": []})
    pen["floor"] = round(max(0.1, min(1.0, float(penalty_floor))), 2)
    # Signal rules already in the strategy keep their own id and factor; newly ticked signals get `signal_factor`.
    wanted = list(dict.fromkeys(active_signals))
    kept = [r for r in (pen.get("rules") or []) if "signal" not in r or r["signal"] in wanted]
    present = {r["signal"] for r in kept if "signal" in r}
    added = [
        {"id": f"sig_{s}", "signal": s, "factor": round(max(0.5, min(0.99, float(signal_factor))), 2)}
        for s in wanted if s not in present
    ]
    pen["rules"] = kept + added
    strat["penalties"] = pen

    # Valuation yields
    if valuation_yields:
        val = copy.deepcopy(strat.get("valuation") or {})
        tot_vw = sum(max(0.0, float(y.get("weight") or 0.0)) for y in valuation_yields) or 1.0
        new_y: Dict[str, Any] = {}
        for idx, y in enumerate(valuation_yields, start=1):
            ym = str(y.get("metric") or "").strip()
            if not ym or ym not in cat:
                continue
            yid = slugify(y.get("id") or f"y_{idx}_{ym[:12]}")
            prev_y = ((val.get("yields") or {}).get(yid) or {})
            entry: Dict[str, Any] = copy.deepcopy(prev_y) if prev_y.get("metric") == ym else {}
            entry.update({"metric": ym, "weight": round(max(0.0, float(y.get("weight") or 0.0)) / tot_vw, 4)})
            if y.get("implied_return"):
                entry["implied_return"] = y["implied_return"]
                val.setdefault("ev_floor_to_market_cap", 0.5)
            else:
                entry.pop("implied_return", None)
            new_y[yid] = entry
        if new_y:
            val["yields"] = new_y
            # Drop stale relative regression if its drivers no longer exist in quality metrics
            if "relative" in val:
                valid_ids = {mid for p in q["pillars"].values() for mid in p["metrics"]} | {"quality"}
                if not all(drv in valid_ids for drv in (val["relative"].get("drivers") or [])):
                    val.pop("relative", None)
                    val.pop("yields_weight", None)
            strat["valuation"] = val

    # Selection gates
    sel = dict(strat.get("selection") or {})
    sel["min_quality"] = round(max(0.0, min(100.0, float(min_quality))), 1)
    sel["quality_exponent"] = round(max(0.1, min(0.95, float(quality_exponent))), 2)
    auto_t = round(max(10.0, min(100.0, float(auto_threshold))), 1)
    man_t = round(max(0.0, min(auto_t, float(manual_threshold))), 1)
    sel["auto_threshold"] = auto_t
    sel["manual_threshold"] = man_t
    sel["max_auto_companies"] = max(1, min(50, int(max_auto_companies)))
    strat["selection"] = sel
    return draft


def apply_deep_and_exit_edits(
    draft: Dict[str, Any],
    *,
    deep_template_key: Optional[str],
    discount_rate: float,
    terminal_growth: float,
    show_no_growth_bar: bool,
    strategy_focus: str,
    danger_short_label: str,
    use_deep_entry_veto: bool,
    macro_profile: str,
    benchmark: str,
    deterioration_mode: str,
    combined_below: Optional[float],
    deterioration_persist_runs: int,
    quality_drop_from_entry: Optional[float],
    enable_overextension: bool,
    overextension_vprof_below: Optional[float],
    overextension_step1_sma_weeks: int,
    overextension_sma_weeks: int,
    overextension_split_first: float,
    entry_tranche_expiry_weeks: int,
    overextension_mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Updates DEEP profile dials, exit monitoring rules, technical expiry & Macro profile."""
    from src import strategy as S
    from src.deep import config as DC

    strat = draft["strategy"]
    sid = strat["strategy_id"]

    # Optionally re-base DEEP profile from one of the 3 templates (preserving strategy_id)
    if deep_template_key:
        try:
            tpl_sid = S.load(deep_template_key)["strategy_id"]
            if tpl_sid != draft.get("deep_template_applied"):
                new_dp = copy.deepcopy(DC.strategy_profile(tpl_sid))
                new_dp["strategy_id"] = sid
                new_dp["version"] = "1.0.0"
                draft["deep_profile"] = new_dp
                draft["deep_template_applied"] = tpl_sid
        except KeyError as exc:
            raise ValueError(f"Missing DEEP profile / Falta el perfil DEEP: {deep_template_key}") from exc

    dp = draft["deep_profile"]
    dp["strategy_id"] = sid
    sc = dict(dp.get("scenarios") or {})
    sc["discount_rate"] = round(max(0.05, min(0.20, float(discount_rate))), 4)
    tg = round(max(0.01, min(0.06, float(terminal_growth))), 4)
    global_tg = float(DC.load()["valuation"]["terminal_growth"])
    if "terminal_growth" in sc or abs(tg - global_tg) > 1e-9:   # unchanged default: keep following deep.json
        sc["terminal_growth"] = tg
    sc["show_no_growth_bar"] = bool(show_no_growth_bar)
    dp["scenarios"] = sc

    fr = dict(dp.get("framing") or {})
    tp = dict(fr.get("thesis_prompt") or {})
    if strategy_focus.strip():
        tp["strategy_focus"] = strategy_focus.strip()
    fr["thesis_prompt"] = tp
    if danger_short_label.strip():
        fr["danger_short_label"] = danger_short_label.strip()
    dp["framing"] = fr

    from src import strategy_registry as SR
    strat["use_deep_entry_veto"] = bool(use_deep_entry_veto)
    meta = dict(strat.get("metadata") or {})
    if macro_profile in SR.MACRO_PROFILES:
        meta["macro_profile"] = macro_profile
    if benchmark.strip():
        meta["benchmark"] = benchmark.strip().upper()
    strat["metadata"] = meta

    # Exit monitoring block (strictly matching src/strategy.py KEYS["exit_monitoring"]).
    # The form does not edit the agile 1Q rule of Small Caps: it is kept as cloned (or as set in the JSON tab).
    prev_agile = (strat.get("exit_monitoring") or {}).get("agile_deterioration")
    valid_dmodes = ("combined_below", "quality_or_mandate", "quality_only", "mandate_only")
    if deterioration_mode not in valid_dmodes:
        raise ValueError("Modo de deterioro desconocido / Unknown deterioration mode")
    clean_dmode = deterioration_mode
    em: Dict[str, Any] = {
        "deterioration_mode": clean_dmode,
        "entry_tranche_expiry_weeks": max(2, min(16, int(entry_tranche_expiry_weeks))),
    }
    desc_parts: List[str] = []
    if clean_dmode == "combined_below":
        em["combined_below"] = round(float(combined_below if combined_below is not None else 75.0), 1)
        desc_parts.append(f"nota combinada FAST < {em['combined_below']:.0f} o pérdida de mandato")
    else:
        em["deterioration_persist_runs"] = max(1, min(4, int(deterioration_persist_runs)))
        if clean_dmode != "mandate_only" and quality_drop_from_entry is not None and float(quality_drop_from_entry) > 0:
            em["quality_drop_from_entry"] = round(float(quality_drop_from_entry), 1)
        if clean_dmode == "quality_only":
            desc_parts.append(f"calidad FAST bajo mínimo ({em['deterioration_persist_runs']} periodos financieros)")
        elif clean_dmode == "mandate_only":
            desc_parts.append(f"pérdida de mandato FAST ({em['deterioration_persist_runs']} periodos financieros)")
        else:
            desc_parts.append(f"deterioro por pérdida de calidad mínima o mandato ({em['deterioration_persist_runs']} periodos financieros)")
        if "quality_drop_from_entry" in em:
            desc_parts.append(f"caída brusca de calidad ≥ {em['quality_drop_from_entry']:.0f} pts")
        if clean_dmode == "quality_or_mandate" and isinstance(prev_agile, dict):
            em["agile_deterioration"] = copy.deepcopy(prev_agile)
            if prev_agile.get("enabled"):
                desc_parts.append("deterioro ágil en 1 trimestre (demanda y margen o caja) o guarda de solvencia")

    eff_ov_mode = overextension_mode if overextension_mode in ("none", "vprof_only", "vprof_and_sma") else (
        "vprof_and_sma" if enable_overextension else "none"
    )
    if eff_ov_mode != "none" and overextension_vprof_below is not None:
        em["overextension_vprof_below"] = round(float(overextension_vprof_below), 1)
        if eff_ov_mode == "vprof_and_sma":
            s1_w = max(10, min(40, int(overextension_step1_sma_weeks)))
            s2_w = max(s1_w + 5, min(60, int(overextension_sma_weeks)))
            sp1 = round(max(0.25, min(0.80, float(overextension_split_first))), 2)
            em["overextension_step1_sma_weeks"] = s1_w
            em["overextension_sma_weeks"] = s2_w
            em["overextension_exit_split"] = [sp1, round(1.0 - sp1, 2)]
            desc_parts.append(f"sobreextensión valoración < {em['overextension_vprof_below']:.0f} con salida semanal SMA {s1_w}s / {s2_w}s ({sp1:.0%}/{1-sp1:.0%})")
        else:
            desc_parts.append(f"sobreextensión directa por nota de valoración < {em['overextension_vprof_below']:.0f}")

    desc_parts.append(f"tramos pendientes de entrada expiran a las {em['entry_tranche_expiry_weeks']} semanas")
    previous = strat.get("exit_monitoring") or {}
    if em == {k: v for k, v in previous.items() if k != "description"}:
        return draft
    em["description"] = "Avisos en cartera: " + "; ".join(desc_parts) + "."
    strat["exit_monitoring"] = em
    return draft


# ---------------------------------------------------------------------------
# Live evaluation today (Pestaña 2 funnel + Pestaña 3 distributions + Pestaña 5 inspector)
# ---------------------------------------------------------------------------

def latest_local_cutoff() -> Optional[str]:
    from src.fetch.sec_universe import universe_dir
    udir = universe_dir()
    if not udir.is_dir():
        return None
    snaps = sorted(udir.glob("universe_snapshot_*.json"))
    if not snaps:
        return None
    return snaps[-1].stem.replace("universe_snapshot_", "")


def previous_cutoffs(cutoff):
    from src.fetch.sec_universe import universe_dir

    prices = settings.DATA_DIR / "market_data"
    return sorted((day for snap in universe_dir().glob("universe_snapshot_*.json")
                   if (day := snap.stem.rsplit("_", 1)[-1]) < cutoff
                   and (prices / f"preliminary_market_data_snapshot_{day}.parquet").is_file()), reverse=True)


def _eval_cache_key(strat: Dict[str, Any], cutoff: str, limit: int, deep_prof=None) -> str:
    """Hash covering extraction inputs (hygiene, mandate, score input specs, recency, business_model).
    Changing pillar weights, curves, thresholds or exits REUSES this extraction cache in < 1 second!"""
    from src.financials.config import load_config as fin_config
    from src.scoring.inputs import specs

    from src.fetch.sec_universe import universe_dir
    from src.screening import filter as screening
    from src.screening.facts_cache import code_signature
    inputs = [settings.FACTS_ZIP_PATH, universe_dir() / f"universe_snapshot_{cutoff}.json",
              settings.DATA_DIR / "market_data" / f"preliminary_market_data_snapshot_{cutoff}.parquet",
              settings.SEC_DIR / "sic_codes.json"]
    payload = {
        "fin_ver": fin_config().version,
        "cutoff": cutoff,
        "limit": int(limit),
        "sources": [(p.name, p.stat().st_size, p.stat().st_mtime_ns) for p in inputs if p.is_file()],
        "screen": hashlib.sha256(Path(screening.__file__).read_bytes()).hexdigest(),
        "extraction": code_signature(),
        "coverage": True,
        "hygiene": strat["hygiene"],
        "mandate": strat["mandate"],
        "inputs": specs(strat),
        "recency": strat["quality"]["recency"],
        "business_model": strat["quality"]["business_model"],
        "veto": deep_prof if strat.get("use_deep_entry_veto") else None,
    }
    raw = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:14]


def _extract_screen_rows(
    strat: Dict[str, Any],
    deep_prof: Optional[Dict[str, Any]],
    cutoff: str,
    limit: int = 0,
    force: bool = False,
) -> Tuple[List[Dict[str, Any]], bool, int]:
    """Extracts `(rows, used_cache, total_sec_universe)` offline from local SEC universe + companyfacts.zip."""
    key = _eval_cache_key(strat, cutoff, limit, deep_prof)
    cpath = lab_cache_dir() / f"screen_{cutoff}_{key}.pkl"
    if cpath.is_file() and not force:
        with cpath.open("rb") as fh:
            cached = pickle.load(fh)
        return cached["rows"], True, int(cached["total_sec"])

    from src.fetch.sec_universe import load_universe
    from src.financials import store
    from src.scoring.inputs import specs
    from src.screening.filter import apply_entry_veto, screen_company
    from src.screening.offline import OfflineNetworkGuard
    from src.screening.providers.yfinance_provider import YFinanceProvider

    with OfflineNetworkGuard():
        universe = load_universe(cutoff)
        if limit > 0:
            universe = universe[:limit]
        total_sec = len(universe)
        has_facts = store.prepare(universe, cutoff)
        listed = [u for u in universe if has_facts.get(u["symbol"])]
        prices = YFinanceProvider().get_market_data([u["symbol"] for u in listed], data_cutoff=cutoff)

        veto_profile = deep_prof if strat.get("use_deep_entry_veto") else None
        spec = {
            "hygiene": strat["hygiene"],
            "mandate": strat["mandate"],
            "inputs": specs(strat),
            "entry_veto_profile": veto_profile,
            "recency": strat["quality"]["recency"],
            "business_model": strat["quality"]["business_model"],
        }
        info = {u["symbol"]: u for u in listed}
        extra = {
            t["filename"]: {
                "market": {s: prices.get(s, {}) for s in t["symbols"]},
                "sic": {s: str(info[s].get("sic") or "") for s in t["symbols"]},
                "name": {s: str(info[s].get("name", "")) for s in t["symbols"]},
                "cutoff": cutoff,
                "strategy": spec,
            }
            for t in store.targets(listed)
        }
        decisions: Dict[str, Dict[str, Any]] = {}
        for _t, per_symbol in store.map_companies(screen_company, listed, cutoff, extra):
            for sym, (d, _st) in per_symbol.items():
                u = info[sym]
                decisions[sym] = dict(
                    d,
                    available=[name for name, status in _st.items() if status == "OK"] if d["universe"] else [],
                    ticker=sym,
                    cik=str(u.get("cik", "")).zfill(10),
                    name=u["name"],
                    sic=str(u.get("sic") or ""),
                )
        rows = [decisions[s] for s in sorted(decisions)]
        if veto_profile:
            apply_entry_veto(rows, veto_profile)

    with cpath.open("wb") as fh:
        pickle.dump({"total_sec": total_sec, "rows": rows}, fh, protocol=pickle.HIGHEST_PROTOCOL)
    return rows, False, total_sec


def _compute_metric_distributions(
    uni: List[Dict[str, Any]],
    strat: Dict[str, Any],
) -> Dict[str, Dict[str, Any]]:
    """Empirical quantiles (P10/P25/P50/P75/P90/P98) & 10-bin histogram for every quality metric over `uni`."""
    out: Dict[str, Dict[str, Any]] = {}
    n_uni = max(1, len(uni))
    for pid, p in (strat["quality"].get("pillars") or {}).items():
        for mid, _m in (p.get("metrics") or {}).items():
            ik = mid
            vals = []
            for r in uni:
                tup = (r.get("inputs") or {}).get(ik)
                if tup and tup[0] is not None:
                    fv = _safe_float(tup[0])
                    if fv is not None:
                        vals.append(fv)
            arr = np.array(vals, dtype=float)
            if len(arr) >= 5:
                qs = [float(np.percentile(arr, q)) for q in (10, 25, 50, 75, 90, 98)]
                lo_c, hi_c = float(np.percentile(arr, 2)), float(np.percentile(arr, 98))
                clipped = np.clip(arr, lo_c, hi_c) if hi_c > lo_c else arr
                counts, edges = np.histogram(clipped, bins=10)
                hist_bins = [round((float(edges[i]) + float(edges[i + 1])) / 2.0, 4) for i in range(len(counts))]
                hist_counts = [int(c) for c in counts]
            else:
                qs = [None] * 6
                hist_bins, hist_counts = [], []
            out[mid] = {
                "pillar": pid,
                "input_key": ik,
                "n": int(len(arr)),
                "coverage_pct": round(len(arr) / n_uni * 100.0, 1),
                "quantiles": {
                    "p10": round(qs[0], 4) if qs[0] is not None else None,
                    "p25": round(qs[1], 4) if qs[1] is not None else None,
                    "p50": round(qs[2], 4) if qs[2] is not None else None,
                    "p75": round(qs[3], 4) if qs[3] is not None else None,
                    "p90": round(qs[4], 4) if qs[4] is not None else None,
                    "p98": round(qs[5], 4) if qs[5] is not None else None,
                },
                "hist_bins": hist_bins,
                "hist_counts": hist_counts,
            }
    return out


def _catalog_sample(rows, cutoff):
    from src.financials.catalog import catalog

    population = [r for r in rows if r["universe"]]
    counts = Counter(name for row in population for name in row["available"])
    return {"cutoff": cutoff, "companies": len(population), "counts": {k: counts[k] for k in catalog()}}


def _first_difference(before, after, cutoff):
    """Compare economic outputs, not identity, prose, timestamps or incidental sort order."""
    for cik in sorted(before.keys() | after.keys()):
        a, b = before.get(cik, {}), after.get(cik, {})
        for key in ("in_universe", "passed", "failure_type", "missing", "branches", "penalty_factor",
                    "quality", "valuation", "vprof", "combined", "gate"):
            if a.get(key) != b.get(key):
                detail = (b.get("reasons") or a.get("reasons") or [b.get("gate_reason")])[0]
                if key == "quality":
                    for pillar, values in b.get("pillars", {}).items():
                        previous = a.get("pillars", {}).get(pillar, {})
                        if previous != values:
                            detail = f"{pillar}: {previous.get('score')} → {values.get('score')}"
                            break
                return {"cutoff": cutoff, "cik": cik, "ticker": (b or a)["ticker"], "rule": key,
                        "before": a.get(key), "after": b.get(key),
                        "detail": detail}
    return None


def _evaluation_fingerprint(draft):
    payload = {k: draft[k] for k in ("strategy", "deep_profile")}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _contrast_effect(source_id, cutoff, inspector, sel):
    """Replay only known 10-K blocks from the source FAST run, including any displaced slot."""
    from contextlib import closing
    from src.db import connect, db_path
    from src.scoring.selection import gate_for

    if not source_id or not db_path().is_file():
        return None
    with closing(connect()) as conn:
        checks = dict(conn.execute(
            "SELECT cik, ten_k_check FROM fast_company_result WHERE fast_run_id = "
            "(SELECT id FROM fast_run WHERE strategy_id=? AND data_cutoff=? AND is_control=0 "
            "ORDER BY id DESC LIMIT 1) AND ten_k_check NOT IN ('', 'None', 'NOT_CHECKED')",
            (source_id, cutoff),
        ))
    if not checks:
        return None
    candidates = sorted((r for r in inspector.values() if r.get("gate") in ("auto", "manual")),
                        key=lambda r: (-r["combined"], r["ticker"]))
    changed = []
    used = 0
    for r in candidates:
        held = checks.get(r["cik"]) == "BLOCKED"
        gate, used = gate_for(r["quality"], r["combined"], True, held, sel, used)
        if gate != r["gate"]:
            changed.append({"ticker": r["ticker"], "cik": r["cik"], "before": r["gate"], "after": gate})
    return {"checked": len(checks), "changes": changed}


def _overlap_with_active_strategies(top: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Top-20 overlap (by CIK) of this draft against each active strategy's latest FAST run in SQLite."""
    from src.db import connect, db_path
    from src import strategy_registry as SR

    if not top or not db_path().is_file():
        return []
    mine = {str(c["cik"]).zfill(10): c["ticker"] for c in top[:20]}
    out: List[Dict[str, Any]] = []
    conn = connect()
    try:
        for spec in SR.all_strategies(include_inactive=False):
            run = conn.execute(
                "SELECT id, data_cutoff FROM fast_run WHERE strategy_id=? AND is_control=0 "
                "ORDER BY data_cutoff DESC, id DESC LIMIT 1",
                (spec.strategy_id,),
            ).fetchone()
            if not run:
                continue
            rows = conn.execute(
                "SELECT fr.cik FROM fast_company_result fr "
                "WHERE fr.fast_run_id=? AND fr.passed_filter=1 AND fr.combined IS NOT NULL "
                "ORDER BY fr.combined DESC LIMIT 20",
                (run["id"],),
            ).fetchall()
            other = {str(r["cik"]).zfill(10) for r in rows if r["cik"]}
            shared = sorted(mine[c] for c in set(mine) & other)
            pct = round(len(shared) / max(1, min(len(mine), len(other))) * 100.0, 1) if other else 0.0
            out.append({
                "strategy_id": spec.strategy_id,
                "label": spec.display_name,
                "cutoff": run["data_cutoff"],
                "shared_count": len(shared),
                "shared_tickers": shared,
                "overlap_pct": pct,
            })
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return out


def _distress_and_signals(
    survivors: List[Dict[str, Any]],
    strat: Dict[str, Any],
    cutoff: str,
) -> Tuple[Dict[str, str], Dict[str, Dict[str, Any]], bool]:
    """`(blocked ticker -> reason, integrity signals by ticker, snapshot found)` as the live FAST computes them."""
    from src.fetch.sec_documents import load_documentary_snapshot
    from src.scoring import integrity
    from src.screening import distress
    from src.screening.offline import OfflineNetworkGuard

    with OfflineNetworkGuard():
        snap = load_documentary_snapshot(cutoff)
    if snap is None:
        return {}, {}, False
    entities = snap.get("entities") or {}
    lookback = (strat.get("penalties") or {}).get("lookback_years", 3)
    blocked: Dict[str, str] = {}
    for r in survivors:
        d = distress.evaluate(entities.get(r["cik"]), cutoff, r["name"])
        if d.status == distress.BLOCKED:
            blocked[r["ticker"]] = str(d.reason)
    signals = {
        r["ticker"]: integrity.signals(entities.get(r["cik"]), cutoff, lookback)
        for r in survivors if r["ticker"] not in blocked
    }
    return blocked, signals, True


def evaluate_draft_today(
    slug: str,
    cutoff: Optional[str] = None,
    limit: int = 0,
    force: bool = False,
    historical_cutoffs: Iterable[str] = (),
) -> Dict[str, Any]:
    """Runs the real FAST filter & scorer on the latest local SEC snapshot for a Lab draft."""
    from src import strategy as S, strategy_registry as SR
    from src.deep import config as DC

    t0 = time.perf_counter()
    draft = load_draft(slug)
    if draft is None:
        raise ValueError(f"Borrador «{slug}» no encontrado.")
    v = validate_draft(draft)
    if not v["valid"]:
        raise ValueError("Estrategia inválida: " + " | ".join(v["errors"]))

    cut = cutoff or latest_local_cutoff()
    if not cut:
        raise RuntimeError("No hay ningún corte local de universo SEC en `data/universe/`. Ejecuta `honey_money run` primero.")

    strat, profile = draft["strategy"], draft["deep_profile"]
    ref = SR.get_strategy(draft.get("source_strategy_id"))
    source = S.load(ref.cli_key) if ref and ref.has_deep_profile else None
    comparison = {"available": bool(source), "first": None}
    samples = []
    for day in sorted({d for d in historical_cutoffs if d < cut} | {cut}):
        result, inspector = _evaluate_at(strat, profile, day, limit, force)
        samples.append(result["catalog_sample"])
        if source and not comparison["first"]:
            _, original = _evaluate_at(source, DC.strategy_profile(source["strategy_id"]), day, limit, False)
            comparison["first"] = _first_difference(
                {r["cik"]: r for r in original.values()}, {r["cik"]: r for r in inspector.values()}, day)

    result.update(slug=slug, elapsed_s=round(time.perf_counter() - t0, 2),
                  fingerprint=_evaluation_fingerprint(draft), comparison=comparison,
                  known_contrast=_contrast_effect(draft.get("source_strategy_id"), cut, inspector, strat["selection"]),
                  historical_samples=samples[:-1])
    _write_json_atomic(_inspect_path(slug), inspector)
    _write_json_atomic(_eval_path(slug), result)
    return result


def _evaluate_at(strat, profile, cut, limit, force):
    from src import strategy as S
    from src.scoring.engine import score_universe
    from src.screening.sectors import industry_of

    rows, used_cache, total_sec = _extract_screen_rows(strat, profile, cut, limit=limit, force=force)

    uni = [r for r in rows if r.get("universe")]
    survivors = [r for r in rows if r.get("passed")]
    # Same steps as the live FAST (src/pipeline.py): distress block and integrity penalties from the
    # documentary snapshot of the cutoff, when it is on disk. The 10-K contrast is not run here.
    blocked, signals, has_docs = _distress_and_signals(survivors, strat, cut)
    for r in survivors:
        if r["ticker"] in blocked:
            r.update(passed=False, failure_type="DISTRESS", reasons=[blocked[r["ticker"]]])
    survivors = [r for r in survivors if r["ticker"] not in blocked]
    surv_tickers = [r["ticker"] for r in survivors]

    records, _rel_fit = score_universe(uni, strat, surv_tickers, signals=signals)
    records.sort(key=lambda x: (x["selection"].get("combined") is not None, x["selection"].get("combined") or -1.0), reverse=True)

    counts = Counter("PASS" if r.get("passed") else str(r.get("failure_type") or "FAIL") for r in rows)
    reason_counts: Counter = Counter()
    for r in rows:
        if not r.get("passed"):
            for rsn in (r.get("reasons") or [])[:2]:
                reason_counts[str(rsn)] += 1

    gate_counts = Counter(str(rec["selection"].get("gate") or "blocked") for rec in records)
    top_companies: List[Dict[str, Any]] = []
    rec_by_ticker: Dict[str, Dict[str, Any]] = {}
    for rank, rec in enumerate(records, start=1):
        tk = rec["ticker"].upper()
        rec_by_ticker[tk] = rec
        if rank <= 30:
            q_blk = rec["quality"]
            v_blk = rec["valuation"]
            s_blk = rec["selection"]
            pil_scores = {
                pid: round(float(pv["score"]), 1) if pv.get("score") is not None else None
                for pid, pv in (q_blk.get("pillars") or {}).items()
            }
            top_companies.append({
                "rank": rank,
                "ticker": tk,
                "cik": rec["cik"],
                "name": rec["name"],
                "sector": (rec.get("classification") or {}).get("industry") or "",
                "quality": round(float(q_blk["score"]), 1) if q_blk.get("score") is not None else None,
                "valuation": round(float(v_blk["score"]), 1) if v_blk.get("score") is not None else None,
                "vprof": round(float(v_blk["profitable_score"]), 1) if v_blk.get("profitable_score") is not None else None,
                "combined": round(float(s_blk["combined"]), 1) if s_blk.get("combined") is not None else None,
                "gate": s_blk.get("gate") or "blocked",
                "covered": bool(q_blk.get("covered")),
                "penalty_factor": round(float(q_blk.get("penalty_factor", 1.0)), 2),
                "pillars": pil_scores,
            })

    distributions = _compute_metric_distributions(uni, strat)
    overlap = _overlap_with_active_strategies(top_companies)

    # Build compact per-ticker inspector cache (instant lookup in Pestaña 5)
    inspector: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        tk = str(r["ticker"]).upper()
        rec = rec_by_ticker.get(tk)
        entry: Dict[str, Any] = {
            "ticker": tk,
            "cik": r["cik"],
            "name": r["name"],
            "sic": r.get("sic", ""),
            "profile": r.get("profile", ""),
            "sector": (r.get("classification") or {}).get("industry") or industry_of(r.get("sic", "")),
            "in_universe": bool(r.get("universe")),
            "branches": list(r.get("branches") or []),
            "passed": bool(r.get("passed")),
            "failure_type": r.get("failure_type"),
            "reasons": list(r.get("reasons") or []),
            "missing": list(r.get("missing") or []),
            "calculated": (
                {k: _safe_float(v) for k, v in r["calculated"].items() if _safe_float(v) is not None}
                if isinstance(r.get("calculated"), dict) else {}
            ),
        }
        if rec is not None:
            q_blk = rec["quality"]
            v_blk = rec["valuation"]
            s_blk = rec["selection"]
            pil_det = {}
            for pid, pv in (q_blk.get("pillars") or {}).items():
                ms_det = {}
                for mid, mv in (pv.get("metrics") or {}).items():
                    ms_det[mid] = {
                        "value": _safe_float(mv.get("value")),
                        "score": round(float(mv["score"]), 1) if mv.get("score") is not None else None,
                        "weight": mv.get("weight"),
                        "status": mv.get("status"),
                    }
                pil_det[pid] = {
                    "score": round(float(pv["score"]), 1) if pv.get("score") is not None else None,
                    "weight": pv.get("weight"),
                    "metrics": ms_det,
                }
            entry.update({
                "quality": q_blk.get("score"),
                "quality_before_penalties": q_blk.get("quality_before_penalties"),
                "valuation": v_blk.get("score"),
                "vprof": v_blk.get("profitable_score"),
                "combined": s_blk.get("combined"),
                "gate": s_blk.get("gate"),
                "gate_reason": s_blk.get("reason"),
                "penalty_factor": q_blk.get("penalty_factor", 1.0),
                "penalties": list(q_blk.get("penalties") or []),
                "pillars": pil_det,
            })
        inspector[tk] = entry

    instant_set = _instant_metric_names()
    new_metrics = sorted(set(S.metric_names(strat)) - instant_set)
    sample = _catalog_sample(rows, cut)
    result = {
        "cutoff": cut,
        "evaluated_at": _now_iso(),
        "catalog_sample": sample,
        "without_data": sorted({m for m in S.metric_names(strat) if not sample["counts"].get(m)}
                               | {mid for mid, dist in distributions.items() if not dist["n"]}),
        "manual_candidates": [dict(cik=r["cik"], ticker=r["ticker"], combined=r["combined"])
                              for r in inspector.values() if r.get("gate") == "manual"],
        "used_cache": used_cache,
        "new_metrics_from_companyfacts": new_metrics,
        "documentary_snapshot": has_docs,
        "funnel": {
            "total_sec": total_sec,
            "with_facts": len(rows),
            "passed_hygiene": len(uni),
            "passed_mandate": len(survivors) + len(blocked),
            "distress_blocked": len(blocked),
            "auto_selected": int(gate_counts.get("auto", 0)),
            "manual_eligible": int(gate_counts.get("manual", 0)),
            "blocked": int(gate_counts.get("blocked", 0)),
            "counts": dict(counts),
            "top_failures": [{"reason": rsn, "count": cnt} for rsn, cnt in reason_counts.most_common(6)],
        },
        "top_companies": top_companies,
        "distributions": distributions,
        "overlap": overlap,
    }
    return result, inspector


def inspect_company(slug: str, query: str) -> Optional[Dict[str, Any]]:
    """Instant per-company rule & score X-ray from the draft's latest evaluation."""
    ip = _inspect_path(slug)
    if not ip.is_file():
        return None
    if (load_draft(slug) or {}).get("last_eval_stale"):
        return None
    q = str(query or "").strip().upper()
    if not q:
        return None
    data = json.loads(ip.read_text(encoding="utf-8"))
    if q in data:
        return data[q]
    # Substring match by company name or CIK
    for item in data.values():
        if q in str(item.get("name", "")).upper() or q == str(item.get("cik", "")):
            return item
    return None


def auto_calibrate_curves(slug: str, metric_id: Optional[str] = None) -> Dict[str, Any]:
    """Sets `[x, score]` anchor points (`0, 20, 40, 60, 80, 100`) from real empirical universe quantiles
    (`P10, P25, P50, P75, P90, P98`) computed over the strategy's own hygiene universe."""
    draft = load_draft(slug)
    if draft is None:
        raise ValueError(f"Borrador «{slug}» no encontrado.")
    ev = draft.get("last_eval")
    if not ev or not ev.get("distributions") or ev.get("fingerprint") != _evaluation_fingerprint(draft):
        ev = evaluate_draft_today(slug)
    dists = ev.get("distributions") or {}

    strat = draft["strategy"]
    cat = {it["name"]: it for it in metric_catalog()["items"]}
    updated: List[str] = []
    for pid, p in (strat["quality"].get("pillars") or {}).items():
        for mid, m in (p.get("metrics") or {}).items():
            if metric_id and mid != metric_id:
                continue
            sc = m.get("score") or {}
            if sc.get("normalization") not in ("absolute", "blend"):
                continue
            dist = dists.get(mid)
            if not dist or dist.get("n", 0) < 10:
                continue
            qs = dist["quantiles"]
            raw_xs = [qs[k] for k in ("p10", "p25", "p50", "p75", "p90", "p98")]
            if any(x is None for x in raw_xs):
                continue
            # Determine direction from metric score or catalog hint
            cat_name = m["input"].get("metric") or m["input"].get("series") or ""
            hib = sc.get("higher_is_better")
            if hib is None:
                hib = (cat.get(cat_name) or {}).get("higher_is_better", True)
            scores = [0.0, 20.0, 40.0, 60.0, 80.0, 100.0] if hib else [100.0, 80.0, 60.0, 40.0, 20.0, 0.0]
            # Guarantee strictly increasing x
            pts: List[List[float]] = []
            for x_v, s_v in zip(raw_xs, scores):
                xv = round(float(x_v), 4)
                if pts and xv <= pts[-1][0]:
                    xv = round(pts[-1][0] + 0.001, 4)
                pts.append([xv, s_v])
            sc["curve"] = pts
            m["score"] = sc
            updated.append(mid)

    save_draft(slug, draft)
    return {"updated": updated, "count": len(updated)}


# ---------------------------------------------------------------------------
# Historical backtest (Pestaña 6: Quick cached mode & Full survivorship mode)
# ---------------------------------------------------------------------------

def _study_cost_bps(cfg: Dict[str, Any], draft: Dict[str, Any]) -> Tuple[float, str]:
    """One-way trading cost of the strategy the draft was cloned from, as set in the historical study.
    A draft cloned from a custom strategy takes the highest cost of the study (prudent)."""
    by_sid = {str(s.get("strategy_id") or "").upper(): s for s in cfg.get("strategies") or []}
    src = by_sid.get(str(draft.get("source_strategy_id") or "").upper())
    if src is not None and src.get("cost_bps") is not None:
        return float(src["cost_bps"]), str(src.get("strategy_id"))
    costs = [float(s["cost_bps"]) for s in by_sid.values() if s.get("cost_bps") is not None]
    return (max(costs) if costs else 15.0), "max"


def study_reference_status() -> Dict[str, Any]:
    """Current status of the local `strategy_comparison` reference study via the shared Track Record reader."""
    from src.study import track_record as TR

    return TR._study_public_status(TR.inspect_comparison_study())


def _load_reference_benchmarks_with_status() -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Approved operating policy of each strategy in the saved historical study (A1), plus shared validity status."""
    from src.study import track_record as TR

    inspected = TR.inspect_comparison_study()
    status_pub = TR._study_public_status(inspected)
    res = inspected.get("data")
    if not isinstance(res, dict):
        # Fallback for minimal synthetic test fixtures that lack `fridays`/`benchmarks`
        p = settings.DATA_DIR / "studies" / "strategy_comparison" / "results.json"
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("strategies"), dict):
                    res = raw
            except (OSError, ValueError):
                res = None
    if not isinstance(res, dict):
        return [], status_pub
    study_ver = str((res.get("meta") or {}).get("study_version") or "")
    out: List[Dict[str, Any]] = []
    for skey, sdata in (res.get("strategies") or {}).items():
        if not isinstance(sdata, dict):
            continue
        ap = sdata.get("approved_policy") or {}
        a1 = ap.get("a1") or {}
        if not a1:
            continue
        ops = ap.get("ops") or {}
        policies = (sdata.get("policy_by_threshold") or {}).values()
        automatic = next((p for p in policies if p.get("automatic_threshold") is not None
                          and p["threshold"] == p["automatic_threshold"]), None)
        out.append({
            "key": skey,
            "label": (sdata.get("meta") or {}).get("label") or skey,
            "strategy_version": sdata.get("strategy_version"),
            "study_version": study_ver,
            "generated_at": status_pub.get("generated_at"),
            "study_status": status_pub["status"],
            "is_current": status_pub["is_current"],
            "threshold": ap.get("threshold"),
            "automatic_threshold": automatic["threshold"] if automatic else None,
            "automatic_cagr": automatic["a1"]["cagr"] if automatic else None,
            "cagr": a1.get("cagr"),
            "max_drawdown": a1.get("max_drawdown"),
            "sharpe": a1.get("sharpe"),
            "alpha_spy": (a1.get("alpha") or {}).get("SPY"),
            "beat_5y": (((a1.get("rolling") or {}).get("SPY") or {}).get("5y") or {}).get("beat_rate"),
            "turnover": ops.get("annual_turnover"),
            "avg_positions": ops.get("avg_positions"),
        })
    return out, status_pub


def _load_reference_benchmarks() -> List[Dict[str, Any]]:
    """Approved operating policy of each strategy in the saved historical study (A1), for side-by-side display."""
    return _load_reference_benchmarks_with_status()[0]


def run_backtest(
    slug: str,
    mode: str = "quick",
    start: Optional[str] = None,
    end: Optional[str] = None,
    rebuild: bool = False,
    workers: int = 6,
    offline: bool = False,
) -> Dict[str, Any]:
    """Runs weekly point-in-time historical simulation (2012–2026) for a Lab draft.

    - `mode="quick"`: annual 10-K snapshots, FAST-only entries.
    - `mode="full"`: 10-K + 10-Q snapshots, FAST-only and FAST + mechanical DEEP (`--no-llm`) entries.
    Both use observed prices for the main curves. Full runs also stress unpriced issuers separately.
    """
    from src.study import compare as C
    from src.study import weekly as W
    from src import strategy as S

    t0 = time.perf_counter()
    draft = load_draft(slug)
    if draft is None:
        raise ValueError(f"Borrador «{slug}» no encontrado.")
    v = validate_draft(draft)
    if not v["valid"]:
        raise ValueError("Estrategia inválida: " + " | ".join(v["errors"]))

    from src.paths import config_dir
    base_cfg_path = config_dir() / "studies" / "strategy_comparison.json"
    cfg = copy.deepcopy(json.loads(base_cfg_path.read_text(encoding="utf-8")))

    strat = draft["strategy"]
    deep_prof = draft["deep_profile"]
    meta = strat.get("metadata") or {}
    hyg = strat.get("hygiene") or {}
    sel = strat.get("selection") or {}
    em = strat.get("exit_monitoring") or {}

    mcap_lo = (hyg.get("market_cap_usd") or [None, None])[0]
    # Use the same pre-screen as the multi-strategy study, then apply each draft's actual size limits.
    cand_floor = min(float(s["candidate_min_market_cap_usd"]) for s in cfg["strategies"])
    cand_floor = min(cand_floor, float(mcap_lo or 0))
    bench = str(meta.get("benchmark") or "SPY").upper()
    if bench not in cfg["benchmarks"]["labels"]:
        raise ValueError(f"Índice no disponible / Unsupported benchmark: {bench}")
    cost_bps, cost_source = _study_cost_bps(cfg, draft)
    source = next((s for s in cfg["strategies"] if s["strategy_id"] == cost_source), None)

    # The draft's own exit rules, as the live app applies them (src/monitoring/triggers.py).
    d_mode = em.get("deterioration_mode", "quality_or_mandate")
    _sim_mode_map = {
        "combined_below": "fast_combined",
        "quality_or_mandate": "fast_quality",
        "quality_only": "fast_quality_only",
        "mandate_only": "fast_mandate_only",
    }
    sim_exit_mode = _sim_mode_map[d_mode]
    val_exp = float(em.get("overextension_vprof_below") or 0.0)
    val_basis = "profitable" if em.get("overextension_vprof_below") else "all"
    sma_w = int(em.get("overextension_sma_weeks") or 0) if val_exp else 0
    step1_w = int(em["overextension_step1_sma_weeks"]) if (val_exp and sma_w > 0 and em.get("overextension_step1_sma_weeks")) else None
    split = C._parse_split(em.get("overextension_exit_split")) if step1_w else None
    persist_f = int(em.get("deterioration_persist_runs") or 1) if d_mode != "combined_below" else 1
    q_drop = (float(em["quality_drop_from_entry"]) if d_mode in ("quality_only", "quality_or_mandate")
              and em.get("quality_drop_from_entry") else None)
    agile_on = sim_exit_mode == "fast_quality" and bool((em.get("agile_deterioration") or {}).get("enabled"))
    veto = list(((deep_prof.get("checklist") or {}).get("entry_veto_any_red") or [])) if strat.get("use_deep_entry_veto") else []
    if d_mode == "combined_below" and em.get("combined_below") is not None:
        cfg["exit"]["fast_combined_below"] = float(em["combined_below"])
    exit_policy = {"sma_weeks": sma_w} if sma_w else {}
    if step1_w:
        cfg["exit"]["sma_weeks_available"] = sorted({*cfg["exit"].get("sma_weeks_available", []), step1_w})

    th = float(sel["auto_threshold"])
    study_th = float(source["exit_policy"]["threshold"]) if source else None
    cfg["strategies"] = [{
        "key": slug,
        "label": meta.get("display_name") or strat["strategy_id"],
        "primary_benchmark": bench,
        "strategy_id": strat["strategy_id"],
        "cost_bps": cost_bps,
        "candidate_min_market_cap_usd": cand_floor,
        "primary_threshold": th,
        "exit_policy": exit_policy,
    }]
    cfg["entry"]["thresholds"] = sorted({th, study_th if study_th is not None else th})

    is_quick = mode != "full"
    ds = W.prepare_dataset(
        cfg,
        start=start,
        end=end,
        rebuild=rebuild,
        offline=offline,
        workers=workers,
        strategies_override={slug: strat},
        profiles_override={slug: deep_prof},
        skip_delisted=is_quick,
        skip_deep=is_quick,
        annual_only=is_quick,
    )

    fridays = ds["study_fridays"]
    spy_nav = ds["bench_adj"]["SPY"]
    spy_nav_norm = spy_nav / spy_nav[0] if len(spy_nav) and spy_nav[0] > 0 else np.ones(len(fridays))
    bench_nav = ds["bench_adj"][bench]
    bil_nav = ds["bench_adj"]["BIL"]

    agile_fn = None
    if agile_on:
        from src.study import exit_study as ES
        timelines = ES.load_or_build_timelines(ds, rebuild=rebuild, workers=workers,
                                               thresholds={slug: min(cfg["entry"]["thresholds"])})
        agile_fn = C._make_agile_deterioration_fn(ds, timelines, slug)

    evaluate = None if is_quick else W.deep_for_week(ds)

    def _simulate(deep_entry: bool, cash: np.ndarray, threshold: float, **stress) -> Dict[str, Any]:
        return C.simulate_portfolio(
            ds, slug, threshold=threshold, deep_entry=deep_entry, exit_mode=sim_exit_mode,
            cash_adj=cash, val_expensive_below=val_exp, cost_bps=cost_bps,
            sma_weeks=sma_w, val_basis=val_basis,
            entry_veto_any_red=(veto or None) if deep_entry else None,
            deep_fn=(lambda i, w: evaluate(slug, i, w)) if deep_entry else None,
            deterioration_persist_filings=persist_f, quality_drop_from_entry=q_drop,
            extra_deterioration_fn=agile_fn,
            step1_sma_weeks=step1_w, overextension_exit_split=split,
            **stress,
        )

    def _pack_sim(sim_res: Dict[str, Any]) -> Dict[str, Any]:
        nav = sim_res["nav"]
        ops = sim_res.get("ops") or {}
        b_keys = sorted({"SPY", bench})
        m = C.equity_metrics(nav, fridays, {"SPY": spy_nav, bench: bench_nav}, bil_nav, b_keys, [1, 3, 5], [2020, 2022])
        dd = C.drawdown_stats(nav, fridays)
        return {
            "cagr": m["cagr"],
            "total_return": m["total_return"],
            "volatility": m["volatility"],
            "sharpe": m["sharpe"],
            "max_drawdown": m["max_drawdown"],
            "alpha_spy": (m.get("alpha") or {}).get("SPY"),
            "alpha_bench": (m.get("alpha") or {}).get(bench),
            "beat_5y_spy": (((m.get("rolling") or {}).get("SPY") or {}).get("5y") or {}).get("beat_rate"),
            "alpha_12_18": C._subperiod_alpha(nav, fridays, spy_nav, "2012-01-01", "2018-12-31"),
            "alpha_19_26": C._subperiod_alpha(nav, fridays, spy_nav, "2019-01-01", "2026-12-31"),
            "calendar_years": m["calendar_years"],
            "avg_positions": ops.get("avg_positions"),
            "annual_turnover": ops.get("annual_turnover"),
            "n_trades": len(sim_res.get("trades") or []),
            "manual_entries": [{k: t[k] for k in ("ticker", "cik", "entry_date", "entry_combined")}
                               for t in sim_res.get("trades") or [] if t["entry_combined"] < th],
            "cash_only_weeks": round(ops.get("pct_weeks_empty", 0) * len(fridays)),
            "mean_exposure": 1 - ops["avg_cash_pct"],
            "idle_share": ops.get("avg_cash_pct"),
            "series": {
                "dates": fridays[::4] + ([fridays[-1]] if (len(fridays) - 1) % 4 != 0 else []),
                "nav": C._downsample_series(nav[::4], 4) + ([round(float(nav[-1]), 4)] if (len(nav) - 1) % 4 != 0 else []),
                "dd": C._downsample_series(dd["series"][::4], 4) + ([round(float(dd["series"][-1]), 4)] if (len(dd["series"]) - 1) % 4 != 0 else []),
            },
        }

    spy_metrics = C.equity_metrics(spy_nav_norm, fridays, {"SPY": spy_nav}, bil_nav, ["SPY"], [1, 3, 5], [2020, 2022])
    spy_dd = C.drawdown_stats(spy_nav_norm, fridays)
    spy_series = {
        "nav": C._downsample_series(spy_nav_norm[::4], 4) + ([round(float(spy_nav_norm[-1]), 4)] if (len(spy_nav_norm) - 1) % 4 != 0 else []),
        "dd": C._downsample_series(spy_dd["series"][::4], 4) + ([round(float(spy_dd["series"][-1]), 4)] if (len(spy_dd["series"]) - 1) % 4 != 0 else []),
    }

    sdata = ds["scored"]["strategies"][slug]
    policies = {}
    for threshold in cfg["entry"]["thresholds"]:
        tiers = {}
        for deep_entry in ([False] if is_quick else [False, True]):
            tier = {
                "label": "FAST + DEEP entrada" if deep_entry else "Solo FAST",
                "a1": _pack_sim(_simulate(deep_entry, bil_nav, threshold)),
                "a2": _pack_sim(_simulate(deep_entry, spy_nav, threshold)),
            }
            if not is_quick:
                candidates = C._dedupe_delisted(sdata["delisted_primary"], threshold, deep_entry)
                quality_only = C._dedupe_delisted_quality(sdata["delisted_quality_only"], threshold, deep_entry)
                tier["unpriced_candidates"] = len(candidates)
                tier["quality_only"] = len({r["cik"] for r in quality_only} - {r["cik"] for r in candidates})
                tier["stress"] = []
                for loss in cfg["survivorship"]["stress_returns"]:
                    stress = {"assumed_return": loss}
                    for key, cash in (("a1", bil_nav), ("a2", spy_nav)):
                        sim = _simulate(deep_entry, cash, threshold, delisted_inject=candidates,
                                        delisted_stress_return=float(loss))
                        stress[key] = {"cagr": _pack_sim(sim)["cagr"], "entered": sim["ops"].get("delisted_entered", 0)}
                    tier["stress"].append(stress)
            tiers["e2_deep_entry" if deep_entry else "e1_fast"] = tier
        policies[f"{threshold:g}"] = tiers

    if ds.get("deep_eval") is not None:
        ds["deep_eval"].close()

    instant_set = _instant_metric_names()
    out = {
        "slug": slug,
        "fingerprint": _evaluation_fingerprint(draft),
        "strategy_id": strat["strategy_id"],
        "display_name": meta.get("display_name") or strat["strategy_id"],
        "mode": "quick" if is_quick else "full",
        "period": {"start": fridays[0], "end": fridays[-1], "weeks": len(fridays)},
        "threshold": th,
        "study_threshold": study_th,
        "policy_by_threshold": policies,
        "benchmark": bench,
        "cost_bps": cost_bps,
        "cost_source": cost_source,
        "rules": {
            "exit_mode": sim_exit_mode,
            "combined_below": cfg["exit"]["fast_combined_below"] if sim_exit_mode == "fast_combined" else None,
            "persist_filings": persist_f if sim_exit_mode != "fast_combined" else None,
            "quality_drop_from_entry": q_drop,
            "agile_deterioration": agile_on,
            "overextension_vprof_below": val_exp or None,
            "overextension_sma_weeks": [w for w in (step1_w, sma_w) if w] if val_exp else [],
            "overextension_exit_split": list(split) if split else None,
            "entry_veto": veto if not is_quick else [],
            "filings": "10-K" if is_quick else "10-K + 10-Q",
        },
        "elapsed_s": round(time.perf_counter() - t0, 1),
        "ran_at": _now_iso(),
        "counts": ds["counts"],
        "new_metrics_from_companyfacts": sorted(set(S.metric_names(strat)) - instant_set),
        "spy": {
            "cagr": spy_metrics["cagr"],
            "max_drawdown": spy_metrics["max_drawdown"],
            "sharpe": spy_metrics["sharpe"],
            "calendar_years": spy_metrics["calendar_years"],
            "series": spy_series,
        },
        "escalones": policies[f"{th:g}"],
        "references": _load_reference_benchmarks_with_status()[0],
        "references_status": _load_reference_benchmarks_with_status()[1],
    }
    _write_json_atomic(_backtest_path(slug), out)
    return out
