"""Validator of the thesis, antithesis and smell test (Python, no LLM).

Rejects:
- claims without evidence, or citing facts or signals that are not in the evidence pack
  (the pack only holds facts whose quote was found in a document filed on or before the cutoff);
- percentages in the text that match neither a cited signal nor a number of a cited fact;
- scenarios out of order, out of bounds or above the base rates without a cited justification;
- unexplained red/amber signals, objections without a resolution, an advantage outside the closed list,
  missing pricing_power when required by strategy, and invalidation rules or scenario signposts Python
  cannot compute;
- advice words from config/deep.json writing.forbidden_words anywhere in the text.
"""
import re
from dataclasses import replace
from datetime import date, timedelta
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from src.contracts import (
    OBJECTION_RESOLUTIONS,
    match_allowed_enum,
    normalize_moat_strength,
    normalize_moat_type,
    normalize_resolution,
    normalize_slowdown_verdict,
)
from src.deep import numbers as N, valuation as V
from src.deep.config import load

PCT = re.compile(r"([+-]?\d+(?:[.,]\d+)?)\s?%")
NUM = re.compile(r"[+-]?\d+(?:[.,]\d+)?")
TEXT_KEYS = ("summary", "headline", "explanation", "why", "text", "narrative", "argument", "objection", "response", "plan",
             "premortem", "belief", "claim", "vector", "connection", "description", "evidence_of_hikes", "assessment",
             "rationale")
_NEG_CUE = re.compile(
    r"\b(?:cay[oó]|ca[ií]da|descendi[oó]|descenso|baj[oó]|bajada|disminuy[oó]|disminuci[oó]n|retrocedi[oó]|retroceso|"
    r"contracci[oó]n|contrajo|reducci[oó]n|redujo|recorte|recort[oó]|p[eé]rdida|negativ[oa]s?|declin\w*|fell|drop\w*|"
    r"decreas\w*|down|contract\w*|shrank|shrunk|lower|minus|negative|compresi[oó]n|compression)\b",
    re.I,
)
_POS_CUE = re.compile(
    r"\b(?:creci[oó]|crecimiento|subi[oó]|subida|aument[oó]|aumento|avanz[oó]|avance|expansi[oó]n|expandi[oó]|gan[oó]|"
    r"positiv[oa]s?|grew|growth|rose|risen|increas\w*|up|expand\w*|higher|plus|positive)\b",
    re.I,
)
_CLAUSE_BREAK = re.compile(r"[.;\n]|\b(?:pero|aunque|mientras|frente\s+a|vs\.?|versus|but|while|whereas|compared\s+to)\b", re.I)
_USD_AMT = re.compile(
    r"(?:\$\s*(-?\d[\d,]*(?:[.,]\d+)?)\s*(billions?|millions?|thousands?|mil\s+millones|millones?|bn|b|m|k)\b"
    r"|(-?\d[\d,]*(?:[.,]\d+)?)\s*(M\$|B\$|MM\$|millones?\s+de\s+d[oó]lares|mil\s+millones?\s+de\s+d[oó]lares|billions?\s+of\s+dollars|millions?\s+of\s+dollars)\b)",
    re.I,
)
_USD_SCALE = {
    "k": 1e3, "thousand": 1e3, "thousands": 1e3,
    "m": 1e6, "million": 1e6, "millions": 1e6, "millon": 1e6, "millón": 1e6, "millones": 1e6,
    "m$": 1e6, "mm$": 1e6, "millones de dólares": 1e6, "millones de dolares": 1e6, "millions of dollars": 1e6,
    "b": 1e9, "bn": 1e9, "billion": 1e9, "billions": 1e9, "b$": 1e9,
    "mil millones": 1e9, "mil millones de dólares": 1e9, "mil millones de dolares": 1e9, "billions of dollars": 1e9,
}
_YEAR_RE = re.compile(r"\b(?:FY\s*)?(20\d{2})\b", re.I)


def _num(s: str) -> float:
    t = s.strip()
    if "," in t and "." in t:
        if t.rfind(",") > t.rfind("."):
            t = t.replace(".", "").replace(",", ".")
        else:
            t = t.replace(",", "")
    elif "," in t:
        parts = t.split(",")
        if len(parts) == 2 and len(parts[1]) == 3 and parts[0].lstrip("+-").isdigit():
            t = "".join(parts)
        else:
            t = t.replace(",", ".")
    return float(t)


def _context_sign(text: str, start: int, end: int, raw: str) -> int:
    """Return -1, +1, or 0 for a percentage match based on explicit sign or immediate directional wording."""
    if raw.startswith("-"):
        return -1
    if raw.startswith("+"):
        return 1
    win = text[max(0, start - 60):start]
    breaks = list(_CLAUSE_BREAK.finditer(win))
    if breaks:
        win = win[breaks[-1].end():]
    neg = list(_NEG_CUE.finditer(win))
    pos = list(_POS_CUE.finditer(win))
    if not neg and not pos:
        return 0
    neg_pos = neg[-1].end() if neg else -1
    pos_pos = pos[-1].end() if pos else -1
    return -1 if neg_pos > pos_pos else 1


def _parse_usd_number(num_s: str, is_spanish_unit: bool) -> float:
    t = num_s.strip()
    if is_spanish_unit and "," not in t and re.match(r"^[+-]?\d{1,3}(?:\.\d{3})+$", t):
        t = t.replace(".", "")
    return _num(t)


def _quote_table_numbers(quote: str) -> List[float]:
    """Raw numeric tokens from a literal quote, excluding bare 4-digit calendar years (1900-2099)."""
    if not quote:
        return []
    out: List[float] = []
    for m in re.finditer(r"(?<![A-Za-z0-9.,])([+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?|[+-]?\d+(?:\.\d+)?)(?![A-Za-z0-9.,])", quote):
        tok = m.group(1)
        # Skip bare 4-digit years without comma (e.g. 2025) unless immediately preceded by '$'.
        prefix = quote[max(0, m.start() - 2):m.start()]
        if re.fullmatch(r"(?:19|20)\d{2}", tok) and "$" not in prefix:
            continue
        try:
            out.append(abs(float(tok.replace(",", ""))))
        except ValueError:
            continue
    return out


def _extract_usd_amounts(text: str) -> List[float]:
    out: List[float] = []
    if not text:
        return out
    for m in _USD_AMT.finditer(text):
        num_s = m.group(1) or m.group(3)
        unit_raw = (m.group(2) or m.group(4) or "").strip().lower()
        unit_s = re.sub(r"\s+", " ", unit_raw).replace("ó", "o")
        scale = _USD_SCALE.get(unit_s)
        if not num_s or not scale:
            continue
        is_es = any(k in unit_s for k in ("millon", "m$", "b$", "mm$", "dolar"))
        try:
            out.append(_parse_usd_number(num_s, is_es) * scale)
        except ValueError:
            continue
    return out


def _quote_year_pcts(quote: str) -> Dict[int, List[float]]:
    """Extract {year: [pct_values]} when a quote explicitly lays out multi-year columns or year-labeled pairs."""
    if not quote:
        return {}
    by_year: Dict[int, List[float]] = {}
    # 1. Inline pairs like "2024: 18.5%, 2025: 6.2%" or "2025 (41.0%) vs 2024 (45.0%)"
    for m in re.finditer(r"\b(?:FY\s*)?(20\d{2})\s*[:(]\s*([+-]?\d+(?:[.,]\d+)?)\s*%", quote, re.I):
        by_year.setdefault(int(m.group(1)), []).append(_num(m.group(2)))
    # 2. Multi-line (or flattened single-line) table header with >= 2 years followed by matching count of percentages
    lines = [ln.strip() for ln in quote.splitlines() if ln.strip()]
    for i, ln in enumerate(lines):
        yrs = [int(y) for y in _YEAR_RE.findall(ln)]
        if len(yrs) >= 2 and len(set(yrs)) == len(yrs):
            # Check following lines first, then same line after the last year token
            matched = False
            for nxt in lines[i + 1:i + 4]:
                pcts = [_num(m.group(1)) for m in PCT.finditer(nxt)]
                if len(pcts) == len(yrs):
                    for y, pv in zip(yrs, pcts):
                        by_year.setdefault(y, []).append(pv)
                    matched = True
            if not matched:
                last_y_m = list(_YEAR_RE.finditer(ln))[-1]
                tail_pcts = [_num(m.group(1)) for m in PCT.finditer(ln[last_y_m.end():])]
                if len(tail_pcts) == len(yrs):
                    for y, pv in zip(yrs, tail_pcts):
                        by_year.setdefault(y, []).append(pv)
    return by_year if len(by_year) >= 2 else {}


def _claims(node: Any, path: str = "") -> Iterator[Tuple[str, Dict[str, Any]]]:
    """Every object that carries (or should carry) evidence."""
    if isinstance(node, dict):
        if ("evidence" in node or path in ("scenarios.bear", "scenarios.base", "scenarios.bull")
                or (path and any(node.get(k) for k in TEXT_KEYS if k != "description"))):
            yield path, node
        for k, v in node.items():
            yield from _claims(v, f"{path}.{k}" if path else k)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _claims(v, f"{path}[{i}]")


class Pack:
    """The evidence a thesis may cite: facts and read data {F<n>|D<n>: (statement, quote)}, signals
    {S:<name>: value} and news headlines {N<n>} (only in market_view; they carry no numbers).
    Only the literal quote can substantiate a percentage. `details`
    ({S:<name>: text written by Python}) adds the numbers of a signal's detail (e.g. the industry median)."""

    def __init__(self, facts: Dict[str, Tuple[str, str]], signals: Dict[str, Optional[float]],
                 details: Optional[Dict[str, str]] = None,
                 news: Optional[set] = None):
        self.news = news or set()
        self.facts = facts
        self.signals = signals
        self.details = details or {}

    def numbers_of(self, ref: str) -> List[float]:
        return [v for v, _ in self.signed_numbers_of(ref)]

    def signed_numbers_of(self, ref: str) -> List[Tuple[float, int]]:
        if ref in self.facts:
            _, q = self.facts[ref]
            out: List[Tuple[float, int]] = []
            for m in PCT.finditer(q):
                v = _num(m.group(1))
                out.append((v, _context_sign(q, m.start(), m.end(), m.group(1))))
            for m in re.finditer(r"([+-]?\d+(?:[.,]\d+)?)\s*(?:basis points|bps)\b", q, re.I):
                v = _num(m.group(1)) / 100
                out.append((v, _context_sign(q, m.start(), m.end(), m.group(1))))
            return out
        v = self.signals.get(ref)
        out = []
        if isinstance(v, (int, float)):
            sgn = -1 if v < -1e-9 else (1 if v > 1e-9 else 0)
            out += [(v * 100, sgn), (v, sgn)]
        det = self.details.get(ref, "")
        for m in NUM.finditer(det):
            try:
                nv = _num(m.group(0))
            except ValueError:
                continue
            out.append((nv, _context_sign(det, m.start(), m.end(), m.group(0))))
        return out

    def usd_amounts_of(self, ref: str) -> List[float]:
        if ref in self.facts:
            stmt, q = self.facts[ref]
            out = _extract_usd_amounts(q)
            # Financial table rows often put "(In millions)" in the header and bare numbers in the row quote.
            # Admit a statement's scaled USD amount ONLY if its unscaled mantissa literally appears in `quote`.
            stmt_usds = _extract_usd_amounts(stmt)
            if stmt_usds:
                q_nums = _quote_table_numbers(q)
                for amt in stmt_usds:
                    a = abs(amt)
                    if any(
                        abs(qn - a / scale) <= max(0.05, 0.01 * (a / scale))
                        for scale in (1.0, 1e3, 1e6, 1e9)
                        for qn in q_nums
                    ):
                        out.append(amt)
            return out
        out = _extract_usd_amounts(self.details.get(ref, ""))
        v = self.signals.get(ref)
        if isinstance(v, (int, float)) and abs(v) >= 1e5:
            out.append(float(v))
        return out


def _strings(node: Any, path: str = "") -> Iterator[Tuple[str, str]]:
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _strings(v, f"{path}.{k}" if path else k)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _strings(v, f"{path}[{i}]")
    elif isinstance(node, str):
        yield path, node


def check_forbidden(content: Any) -> List[str]:
    """Advice words (writing.forbidden_words / forbidden_words_en) in any text of an LLM answer."""
    from src import i18n

    words = i18n.pick_list(load()["writing"], "forbidden_words")
    errors = []
    for path, text in _strings(content):
        low = text.lower()
        errors += [f"{path}: no se usa la palabra «{w}»" for w in words if re.search(rf"\b{re.escape(w)}\b", low)]
    return errors


def _pct_ok(p: float, allowed: List[float]) -> bool:
    """Compared without sign: a fall is often written in words ("cae un 54.3%")."""
    p = abs(p)
    return any(abs(p - abs(a)) <= 1.0 or (a and abs(p / abs(a) - 1) <= 0.02) for a in allowed)


def _pct_matches_signed(p: float, claim_sign: int, allowed: List[Tuple[float, int]]) -> Tuple[bool, bool]:
    """Return (magnitude_ok, sign_ok). Rejects clear sign inversion when both claim and evidence carry direction."""
    ap = abs(p)
    matches = [(a, s) for a, s in allowed if abs(ap - abs(a)) <= 1.0 or (a and abs(ap / abs(a) - 1) <= 0.02)]
    if not matches:
        return False, True
    if claim_sign == 0:
        return True, True
    # Pass if any matching evidence number is neutral/unsigned OR matches the claim's direction.
    if any(s == 0 or s == claim_sign for _, s in matches):
        return True, True
    return True, False


def _usd_ok(amount: float, allowed: List[float]) -> bool:
    aa = abs(amount)
    return any(abs(aa - abs(b)) <= max(1e6, 0.03 * abs(b)) for b in allowed)


def check_claims(
    content: Dict[str, Any],
    pack: Pack,
    *,
    extra_allowed_signed: Optional[List[Tuple[float, int]]] = None,
    extra_allowed_usd: Optional[List[float]] = None,
) -> List[str]:
    errors = []
    for path, claim in _claims(content):
        ev = claim.get("evidence") or []
        if not isinstance(ev, list) or not ev or not all(isinstance(e, str) for e in ev):
            errors.append(f"{path}: afirmación sin evidencia")
            continue
        news_ok = path.startswith("market_view")
        unknown = [e for e in ev if e not in pack.facts and e not in pack.signals and not (news_ok and e in pack.news)]
        if unknown:
            errors.append(f"{path}: cita evidencia que no existe o no es válida: {', '.join(map(str, unknown))}")
        allowed_signed = [pair for e in ev for pair in pack.signed_numbers_of(e)]
        allowed_usd = [u for e in ev for u in pack.usd_amounts_of(e)]
        if extra_allowed_signed:
            allowed_signed += extra_allowed_signed
        if extra_allowed_usd:
            allowed_usd += extra_allowed_usd
        year_maps = [_quote_year_pcts(pack.facts[e][1]) for e in ev if e in pack.facts]
        year_maps = [ym for ym in year_maps if ym]
        is_milestone = path.startswith("milestones[")
        if is_milestone and isinstance(claim.get("threshold"), (int, float)):
            thr = float(claim["threshold"])
            sgn = -1 if thr < -1e-9 else (1 if thr > 1e-9 else 0)
            allowed_signed += [(thr, sgn), (thr * 100, sgn)]
        for key in TEXT_KEYS:
            if is_milestone and key == "description":
                continue
            txt = str(claim.get(key, ""))
            if not txt:
                continue
            for m in PCT.finditer(txt):
                p = _num(m.group(1))
                c_sign = _context_sign(txt, m.start(), m.end(), m.group(1))
                mag_ok, sign_ok = _pct_matches_signed(p, c_sign, allowed_signed)
                if not mag_ok:
                    errors.append(f"{path}.{key}: la cifra {m.group(0)} no cuadra con la evidencia citada")
                elif not sign_ok:
                    errors.append(f"{path}.{key}: la cifra {m.group(0)} invierte el signo de la evidencia citada")
                elif year_maps:
                    # Check if claim names a single year in the same clause and grabs a value from another year column
                    clause = txt[max(0, m.start() - 60):min(len(txt), m.end() + 40)]
                    yrs_in_clause = sorted({int(y) for y in _YEAR_RE.findall(clause)})
                    if len(yrs_in_clause) == 1:
                        target_y = yrs_in_clause[0]
                        ap = abs(p)
                        # Only flag if all cited evidence with multi-year tables has target_y, none puts p in target_y,
                        # and at least one puts p in another year (and no non-table ref backs p).
                        non_table_allowed = [
                            pair for e in ev
                            if e not in pack.facts or not _quote_year_pcts(pack.facts[e][1])
                            for pair in pack.signed_numbers_of(e)
                        ]
                        backed_elsewhere = _pct_matches_signed(p, c_sign, non_table_allowed)[0]
                        if not backed_elsewhere and all(target_y in ym for ym in year_maps):
                            in_target = any(
                                any(abs(ap - abs(v)) <= 0.5 for v in ym[target_y])
                                for ym in year_maps
                            )
                            other_y = next(
                                (y for ym in year_maps for y, vals in ym.items()
                                 if y != target_y and any(abs(ap - abs(v)) <= 0.5 for v in vals)),
                                None,
                            )
                            if not in_target and other_y is not None:
                                errors.append(
                                    f"{path}.{key}: la cifra {m.group(0)} corresponde a {other_y}, no a {target_y}"
                                )
            # Check explicit scaled currency amounts when cited evidence has no matching amount
            claim_usds = _extract_usd_amounts(txt)
            if claim_usds:
                # Only enforce when the claim cites document facts/data or USD-carrying signals (not pure news/ratio claims)
                has_doc_or_usd = any(e in pack.facts for e in ev) or bool(allowed_usd)
                if has_doc_or_usd:
                    for amt in claim_usds:
                        if not _usd_ok(amt, allowed_usd):
                            errors.append(
                                f"{path}.{key}: el importe {amt / 1e6:,.1f} M$ no está respaldado por la evidencia citada"
                            )
    return errors


def check_rules(rules: List[Dict[str, Any]], available: Dict[str, int], where: str) -> List[str]:
    cfg = load()["invalidation"]
    errors = []
    for i, r in enumerate(rules or []):
        tag = f"{where}[{i}]"
        if r.get("metric") not in cfg["metrics"]:
            errors.append(f"{tag}: métrica desconocida {r.get('metric')!r}")
        elif available.get(r["metric"], 0) < 5:
            errors.append(f"{tag}: Python no tiene datos suficientes de {r['metric']} para esta empresa")
        if r.get("operator") not in cfg["operators"]:
            errors.append(f"{tag}: operador {r.get('operator')!r} no válido")
        if not isinstance(r.get("threshold"), (int, float)):
            errors.append(f"{tag}: umbral no numérico")
        if not (isinstance(r.get("periods"), int) and 1 <= r["periods"] <= cfg["max_periods"]):
            errors.append(f"{tag}: periodos debe ser un entero entre 1 y {cfg['max_periods']}")
    return errors


def check_rule_set(rules: List[Dict[str, Any]], where: str) -> List[str]:
    """The final set (thesis + antithesis): at most max_rules, one rule per metric and at most the
    allowed number of rules of each group of related metrics (e.g. margins)."""
    inv = load()["invalidation"]
    errors = []
    if len(rules) > inv["max_rules"]:
        errors.append(f"{where}: el conjunto final tiene {len(rules)} criterios; el máximo es {inv['max_rules']}")
    metrics = [r.get("metric") for r in rules]
    for m in sorted({m for m in metrics if metrics.count(m) > 1}):
        errors.append(f"{where}: más de un criterio sobre {m}")
    for name, g in inv["groups"].items():
        used = [m for m in metrics if m in g["metrics"]]
        if len(used) > g["max"]:
            errors.append(f"{where}: {len(used)} criterios de {name} ({', '.join(used)}); son redundantes, el máximo es {g['max']}")
    return errors


def check_signposts(sp: Dict[str, Any], available: Dict[str, int]) -> List[str]:
    lo, hi = load()["thesis"]["signposts_per_scenario"]
    errors = []
    for k in ("bear", "base", "bull"):
        rules = (sp or {}).get(k) or []
        if not lo <= len(rules) <= hi:
            errors.append(f"signposts.{k}: debe tener de {lo} a {hi} señales")
        metrics = [r.get("metric") for r in rules]
        if len(set(metrics)) < len(metrics):
            errors.append(f"signposts.{k}: más de una señal sobre la misma métrica")
        errors += check_rules(rules, available, f"signposts.{k}")
    return errors


def _scenario_tg(s: Dict[str, Any], pol: V.Policy) -> float:
    if s.get("terminal_growth") is not None:
        return float(s["terminal_growth"])
    return pol.terminal_growth


def _scenario_spec(s: Dict[str, Any], pol: V.Policy) -> Tuple[float, float, Optional[float], float, float, float]:
    """(growth_input, fcf_margin, half_life_or_None, cagr_5y, cagr_2_5, terminal_growth) of one scenario dict."""
    m = float(s["fcf_margin"])
    tg = _scenario_tg(s, pol)
    p_s = replace(pol, terminal_growth=tg)
    if s.get("year1_growth") is not None and s.get("half_life_years") is not None:
        g1, hl = float(s["year1_growth"]), float(s["half_life_years"])
        dummy = V.Base(revenue=100.0, margin=0.1, net_debt=0.0, shares=1.0, price=1.0)
        rows = V.project(dummy, g1, m, p_s, half_life=hl, recovery=N.scenario_recovery(s))
        c5 = V.cagr_5y(rows, 100.0, p_s.explicit_years)
        c25 = V.cagr_years_2_to_5(rows, p_s.explicit_years)
        return g1, m, hl, (c5 if c5 is not None else g1), (c25 if c25 is not None else g1), tg
    g = float(s["revenue_growth"])
    return g, m, None, g, g, tg


def _default_policy() -> V.Policy:
    """Policy when the caller gives none: the default strategy profile's discount rate."""
    from src.deep.config import default_profile
    v = load()["valuation"]
    return V.Policy(float(default_profile()["scenarios"]["discount_rate"]), v["terminal_growth"], v["explicit_years"], v["fade_years"])


def _scenario_bounds(metric: str, sc: Dict[str, Any], start_margin: Optional[float],
                     margins_now: Optional[Dict[str, float]],
                     pol: Optional[V.Policy] = None) -> Optional[Tuple[float, float, float]]:
    """(bear, base, bull) reference level for a scenario metric, or None if not a scenario metric."""
    p = pol or _default_policy()
    try:
        specs = [_scenario_spec(sc[k], p) for k in ("bear", "base", "bull")]
        bg, ng, ug = (sp[3] for sp in specs)      # 5-year CAGR (or constant growth)
        bm, nm, um = (sp[1] for sp in specs)
    except (KeyError, TypeError, ValueError):
        return None
    if metric in ("revenue_yoy", "revenue_ttm_yoy"):
        return bg, ng, ug
    if metric == "fcf_after_sbc_margin_ttm":
        return bm, nm, um
    if metric in ("gross_margin", "operating_margin") and start_margin is not None and margins_now and margins_now.get(metric) is not None:
        cur = margins_now[metric]
        return cur + (bm - start_margin), cur + (nm - start_margin), cur + (um - start_margin)
    return None


_OPPOSITE = {("<", ">"), ("<", ">="), ("<=", ">"), ("<=", ">="), (">", "<"), (">", "<="), (">=", "<"), (">=", "<=")}


def check_milestones(milestones: Any, sc: Dict[str, Any], inv_rules: List[Dict[str, Any]], cutoff: str,
                     available: Dict[str, int], segment_metrics: Optional[set] = None,
                     start_margin: Optional[float] = None, margins_now: Optional[Dict[str, float]] = None,
                     pol: Optional[V.Policy] = None) -> List[str]:
    cfg_m, inv = load()["milestones"], load()["invalidation"]
    lo_n, hi_n = cfg_m["thesis_count"]
    ms = milestones if isinstance(milestones, list) else []
    errors: List[str] = []
    if not lo_n <= len(ms) <= hi_n:
        errors.append(f"milestones: debe tener de {lo_n} a {hi_n} hitos del motor de la tesis")
    allowed = set(inv["metrics"]) | {"revenue_ttm_yoy"} | (segment_metrics or set())
    cut_d = date.fromisoformat(cutoff[:10])
    max_d = cut_d + timedelta(days=int(cfg_m["max_horizon_months"] * 30.5) + 5)
    for i, m in enumerate(ms):
        tag = f"milestones[{i}]"
        if not isinstance(m, dict):
            errors.append(f"{tag}: formato no válido")
            continue
        metric = m.get("metric")
        if metric not in allowed:
            errors.append(f"{tag}: métrica desconocida {metric!r}")
        elif not str(metric).startswith("segment:") and available.get(metric, 0) < 5:
            errors.append(f"{tag}: Python no tiene datos suficientes de {metric} para esta empresa")
        if m.get("operator") not in inv["operators"]:
            errors.append(f"{tag}: operador {m.get('operator')!r} no válido")
        if not isinstance(m.get("threshold"), (int, float)):
            errors.append(f"{tag}: umbral no numérico")
        if not (isinstance(m.get("periods"), int) and 1 <= m["periods"] <= inv["max_periods"]):
            errors.append(f"{tag}: periodos debe ser un entero entre 1 y {inv['max_periods']}")
        dl = str(m.get("deadline") or "")
        try:
            dd = date.fromisoformat(dl[:10])
            if not (cut_d < dd <= max_d):
                errors.append(f"{tag}: deadline ({dl}) debe ser posterior al corte ({cutoff}) y como mucho hasta {max_d.isoformat()}")
        except ValueError:
            errors.append(f"{tag}: deadline ({dl!r}) debe tener formato YYYY-MM-DD")
        if not str(m.get("connection") or "").strip():
            errors.append(f"{tag}: falta la frase de conexión con el escenario normal (connection)")
        if not (m.get("evidence") or []):
            errors.append(f"{tag}: falta evidencia citada")
        if isinstance(m.get("threshold"), (int, float)) and metric in cfg_m["scenario_metrics"]:
            bnds = _scenario_bounds(metric, sc, start_margin, margins_now, pol)
            if bnds is not None:
                bear_v, base_v, _ = bnds
                lo_v, hi_v = min(bear_v, base_v), max(bear_v, base_v)
                if not (lo_v - 1e-6 <= float(m["threshold"]) <= hi_v + 1e-6):
                    errors.append(f"{tag}: el umbral de {metric} ({m['threshold']:.3f}) debe estar entre el bajista ({bear_v:.3f}) y el normal ({base_v:.3f})")
        for ir in inv_rules or []:
            if (ir.get("metric") == metric and isinstance(m.get("threshold"), (int, float))
                    and isinstance(ir.get("threshold"), (int, float))
                    and abs(float(m["threshold"]) - float(ir["threshold"])) < 1e-6
                    and (m.get("operator"), ir.get("operator")) in _OPPOSITE):
                errors.append(f"{tag}: repite un criterio de invalidación sobre {metric} con el signo cambiado")
    return errors


def check_skeleton(sc: Dict[str, Any], inv_rules: List[Dict[str, Any]], sp: Dict[str, Any],
                   start_margin: Optional[float] = None, margins_now: Optional[Dict[str, float]] = None,
                   pol: Optional[V.Policy] = None) -> List[str]:
    """Checks Round 6 A skeleton: invalidation on or below bear for scenario metrics; signposts
    ordered bear < base < bull (or reversed for days) and inside their scenario bands."""
    cfg_m = load()["milestones"]
    lower_better = set(cfg_m["lower_is_better"])
    errors: List[str] = []
    for i, r in enumerate(inv_rules or []):
        m = r.get("metric")
        if m in cfg_m["scenario_metrics"] and r.get("operator") in ("<", "<=") and isinstance(r.get("threshold"), (int, float)):
            bnds = _scenario_bounds(m, sc, start_margin, margins_now, pol)
            if bnds is not None and float(r["threshold"]) > bnds[0] + 1e-6:
                errors.append(f"invalidation[{i}]: umbral de {m} ({r['threshold']:.3f}) está por encima del camino bajista ({bnds[0]:.3f})")
    by_metric: Dict[str, Dict[str, float]] = {}
    for k in ("bear", "base", "bull"):
        for i, r in enumerate((sp or {}).get(k) or []):
            m, th = r.get("metric"), r.get("threshold")
            if not (m and isinstance(th, (int, float))):
                continue
            by_metric.setdefault(m, {})[k] = float(th)
            if m in ("revenue_yoy", "revenue_ttm_yoy", "fcf_after_sbc_margin_ttm"):
                bnds = _scenario_bounds(m, sc, start_margin, margins_now, pol)
                if bnds is not None:
                    bv, nv, uv = bnds
                    if k == "bear" and float(th) > (bv + nv) / 2 + 1e-6:
                        errors.append(f"signposts.bear[{i}]: {m} ({th:.3f}) queda por encima de la banda bajista (<= {(bv + nv) / 2:.3f})")
                    elif k == "base" and not (bv - 1e-6 <= float(th) <= uv + 1e-6):
                        errors.append(f"signposts.base[{i}]: {m} ({th:.3f}) queda fuera de la banda del normal ({bv:.3f}..{uv:.3f})")
                    elif k == "bull" and float(th) < (nv + uv) / 2 - 1e-6:
                        errors.append(f"signposts.bull[{i}]: {m} ({th:.3f}) queda por debajo de la banda alcista (>= {(nv + uv) / 2:.3f})")
    for m, vals in by_metric.items():
        seq = [(k, vals[k]) for k in ("bear", "base", "bull") if k in vals]
        for (k1, v1), (k2, v2) in zip(seq, seq[1:]):
            ok = (v1 > v2) if m in lower_better else (v1 < v2)
            if not ok:
                errors.append(f"signposts: {m} no está ordenado entre {k1} ({v1:g}) y {k2} ({v2:g})")
    return errors


def _call_maybe_hl(fn: Callable, g: float, m: float, hl: Optional[float], tg: Optional[float] = None,
                   rec: Optional[float] = None):
    import inspect
    params = inspect.signature(fn).parameters
    n = len(params)
    if "rec" in params:
        return fn(g, m, hl, tg, rec=rec)
    if n >= 4:
        return fn(g, m, hl, tg)
    return fn(g, m, hl) if (hl is not None and n >= 3) else fn(g, m)


def check_thesis(t: Dict[str, Any], pack: Pack, flagged: List[str], available: Dict[str, int],
                 above_price: Optional[Callable] = None,
                 base_rates: Optional[Callable[[str, float, float], List[Tuple[str, float, str]]]] = None,
                 has_slowdown: bool = True,
                 cutoff: Optional[str] = None,
                 segment_metrics: Optional[set] = None,
                 start_margin: Optional[float] = None,
                 margins_now: Optional[Dict[str, float]] = None,
                 coherence_checks: Optional[Callable] = None,
                 pol: Optional[V.Policy] = None,
                 required_fields: Optional[List[Dict[str, Any]]] = None,
                 terminal_growth_bounds: Optional[Tuple[float, float]] = None) -> List[str]:
    cfg = load()
    p = pol or _default_policy()
    errors = check_claims(t, pack) + check_forbidden(t)
    explained = {e.get("signal") for e in t.get("signal_explanations", [])}
    for s in flagged:
        if s not in explained:
            errors.append(f"signal_explanations: falta explicar la señal {s}")
    th = cfg["thesis"]
    verdict = t.get("verdict") or {}
    ans_raw = verdict.get("answer")
    ans = normalize_slowdown_verdict(ans_raw) if ans_raw is not None else None
    if has_slowdown:
        if ans not in th["verdicts"]:
            errors.append(f"verdict.answer: debe ser uno de {list(th['verdicts'])}")
        else:
            verdict["answer"] = ans
    elif ans_raw is not None:
        if ans not in th["verdicts"]:
            errors.append(f"verdict.answer: debe ser null o uno de {list(th['verdicts'])}")
        else:
            verdict["answer"] = ans
    if not str(verdict.get("headline") or "").strip():
        errors.append("verdict.headline: falta la tesis en una frase")
    moat = t.get("moat") or {}
    m_type = normalize_moat_type(moat.get("type"))
    if m_type not in th["moat_types"]:
        errors.append(f"moat.type: debe ser uno de {th['moat_types']}")
    else:
        moat["type"] = m_type
    m_str = normalize_moat_strength(moat.get("strength"))
    if m_str not in th["moat_strengths"]:
        errors.append(f"moat.strength: debe ser uno de {th['moat_strengths']}")
    else:
        moat["strength"] = m_str
    for spec in required_fields or []:
        key = spec["key"]
        obj = t.get(key) or {}
        if not isinstance(obj, dict):
            errors.append(f"{key}: falta el bloque obligatorio en esta estrategia")
            continue
        ef = spec.get("enum_field")
        if ef:
            matched_ef = match_allowed_enum(obj.get(ef), spec.get("enum_values") or [])
            if matched_ef is None:
                errors.append(f"{key}.{ef}: debe ser uno de {spec.get('enum_values')}")
        for sf, allowed_vals in (spec.get("subfields") or {}).items():
            if match_allowed_enum(obj.get(sf), allowed_vals) is None:
                errors.append(f"{key}.{sf}: debe ser uno de {allowed_vals}")
        tf = spec.get("text_field")
        if tf and not str(obj.get(tf) or "").strip():
            errors.append(f"{key}.{tf}: falta explicar {spec.get('label', key)}")
        if spec.get("require_evidence") and not (obj.get("evidence") or []):
            errors.append(f"{key}: falta evidencia citada")
    if not (t.get("market_view") or {}).get("belief"):
        errors.append("market_view: falta qué cree el mercado")
    if not t.get("market_test"):
        errors.append("market_test: falta la evidencia que contradice o confirma lo que cree el mercado")
    if not t.get("disruption"):
        errors.append("disruption: falta al menos un vector de disrupción (o explicar por qué no lo hay)")
    sc = t.get("scenarios") or {}
    bounds = cfg["valuation"]["assumption_bounds"]
    lo_m, hi_m = bounds["fcf_margin"]
    try:
        if terminal_growth_bounds is not None:
            lo_tg, hi_tg = float(terminal_growth_bounds[0]), min(float(terminal_growth_bounds[1]), p.discount_rate - 0.02)
            for k in ("bear", "base", "bull"):
                tg_v = (sc.get(k) or {}).get("terminal_growth")
                if not isinstance(tg_v, (int, float)) or not (lo_tg - 1e-9 <= float(tg_v) <= hi_tg + 1e-9):
                    errors.append(f"scenarios.{k}.terminal_growth: debe ser una fracción entre {lo_tg:.3f} y {hi_tg:.3f}")
        specs = [_scenario_spec(sc[k], p) for k in ("bear", "base", "bull")]
        g_in = [sp[0] for sp in specs]
        m = [sp[1] for sp in specs]
        hl = [sp[2] for sp in specs]
        c5 = [sp[3] for sp in specs]
        c25 = [sp[4] for sp in specs]
        tgs = [sp[5] for sp in specs]
        uses_hl = all(h is not None for h in hl)
        if not (c5[0] < c5[1] < c5[2] and m[0] < m[1] < m[2]):
            errors.append("scenarios: no se cumple bajista < normal < alcista")
        if terminal_growth_bounds is not None and not (tgs[0] <= tgs[1] <= tgs[2]):
            errors.append("scenarios: el crecimiento terminal debe ser no decreciente (bajista <= normal <= alcista)")
        if uses_hl and not (g_in[0] <= g_in[1] <= g_in[2]):
            errors.append("scenarios: el crecimiento del año 1 debe ser no decreciente (bajista <= normal <= alcista)")
        recs = [N.scenario_recovery(sc[k]) for k in ("bear", "base", "bull")]
        if uses_hl:
            lo_g1, hi_g1 = bounds["year1_growth"]
            lo_hl, hi_hl = bounds["half_life_years"]
            lo_r, hi_r = bounds["recovery_growth"]
            if any(not lo_g1 <= x <= hi_g1 for x in g_in) or any(not lo_hl <= x <= hi_hl for x in hl) or any(not lo_m <= x <= hi_m for x in m) \
                    or any(r is not None and not lo_r <= r <= hi_r for r in recs):
                errors.append("scenarios: supuesto fuera de los límites de config/deep.json")
        else:
            lo_g, hi_g = bounds["revenue_growth"]
            if any(not lo_g <= x <= hi_g for x in g_in) or any(not lo_m <= x <= hi_m for x in m):
                errors.append("scenarios: supuesto fuera de los límites de config/deep.json")
        bvp = t.get("bear_vs_price") or {}
        if above_price is not None and _call_maybe_hl(above_price, g_in[0], m[0], hl[0], tgs[0], recs[0]) and not (bvp.get("text") and bvp.get("evidence")):
            errors.append("bear_vs_price: el escenario bajista vale más que el precio (es más optimista que lo que "
                          "descuenta el mercado); explica por qué, con evidencia")
        just = t.get("base_rate_justification") or {}
        for k, gg, mm in zip(("bear", "base", "bull"), c25 if uses_hl else c5, m):
            for var, pct, level in (base_rates(k, gg, mm) if base_rates else []):
                if level == "reject":
                    errors.append(f"scenarios.{k}.{var}: supera el percentil {pct:.0%} de las tasas base; el máximo admitido es el "
                                  f"{cfg['base_rates']['reject_percentile']:.0%}")
                elif not ((just.get(k) or {}).get("text") and (just.get(k) or {}).get("evidence")):
                    errors.append(f"base_rate_justification.{k}: {var} supera el percentil {pct:.0%} de las tasas base; "
                                  f"justifícalo con evidencia")
        if coherence_checks is not None:
            cj = t.get("coherence_justification") or {}
            for key, msg in _call_maybe_hl(coherence_checks, g_in[1], m[1], hl[1], tgs[1], recs[1]):
                item = cj.get(key) or {}
                if not (item.get("text") and item.get("evidence")):
                    errors.append(f"coherence_justification.{key}: {msg}; justifícalo con evidencia")
    except (KeyError, TypeError, ValueError):
        errors.append("scenarios: faltan los tres escenarios con supuestos numéricos (year1_growth, half_life_years y fcf_margin)")
    rules = t.get("invalidation") or []
    inv = cfg["invalidation"]
    if not inv["min_rules"] <= len(rules) <= inv["thesis_max_rules"]:
        errors.append(f"invalidation: debe tener de {inv['min_rules']} a {inv['thesis_max_rules']} criterios")
    extra_errs = []
    if cutoff is not None:
        extra_errs += check_milestones(t.get("milestones"), sc, rules, cutoff, available, segment_metrics, start_margin, margins_now, p)
        extra_errs += check_skeleton(sc, rules, t.get("signposts") or {}, start_margin, margins_now, p)
    return (errors + check_rules(rules, available, "invalidation") + check_rule_set(rules, "invalidation")
            + check_signposts(t.get("signposts"), available) + extra_errs)


def check_antithesis(a: Dict[str, Any], thesis: Dict[str, Any], pack: Pack, available: Dict[str, int],
                     pol: Optional[V.Policy] = None,
                     terminal_growth_bounds: Optional[Tuple[float, float]] = None) -> List[str]:
    p = pol or _default_policy()
    errors = check_claims(a, pack) + check_forbidden(a)
    for i, o in enumerate(a.get("objections", [])):
        if o.get("material"):
            res_norm = normalize_resolution(o.get("resolution"))
            if res_norm not in OBJECTION_RESOLUTIONS:
                errors.append(f"objections[{i}]: objeción material sin resolución válida")
            else:
                o["resolution"] = res_norm
    if not a.get("objections"):
        errors.append("objections: el pre-mortem no plantea ninguna objeción")
    adj, bear = a.get("bear_adjustment") or {}, (thesis.get("scenarios") or {}).get("bear") or {}
    if adj.get("terminal_growth") is not None and terminal_growth_bounds is not None:
        lo_tg, hi_tg = float(terminal_growth_bounds[0]), min(float(terminal_growth_bounds[1]), p.discount_rate - 0.02)
        if not isinstance(adj["terminal_growth"], (int, float)) or not (lo_tg - 1e-9 <= float(adj["terminal_growth"]) <= hi_tg + 1e-9):
            errors.append(f"bear_adjustment.terminal_growth: debe ser null o una fracción entre {lo_tg:.3f} y {hi_tg:.3f}")
    if adj.get("recovery_growth") is not None:
        lo_r, hi_r = load()["valuation"]["assumption_bounds"]["recovery_growth"]
        if not isinstance(adj["recovery_growth"], (int, float)) or not (lo_r - 1e-9 <= float(adj["recovery_growth"]) <= hi_r + 1e-9):
            errors.append(f"bear_adjustment.recovery_growth: debe ser null o una fracción entre {lo_r:.3f} y {hi_r:.3f}")
    try:
        bg, bm, bhl, _, _, btg = _scenario_spec(bear, p)
        cg = float(adj["year1_growth"]) if adj.get("year1_growth") is not None else (
            float(adj["revenue_growth"]) if adj.get("revenue_growth") is not None and bhl is None else bg
        )
        chl = float(adj["half_life_years"]) if adj.get("half_life_years") is not None and bhl is not None else bhl
        cm = float(adj["fcf_margin"]) if adj.get("fcf_margin") is not None else bm
        ctg = float(adj["terminal_growth"]) if adj.get("terminal_growth") is not None else btg
        dummy = V.Base(revenue=100.0, margin=max(0.05, bm), net_debt=0.0, shares=1.0, price=1.0)
        brec = N.scenario_recovery(bear)
        crec = float(adj["recovery_growth"]) if adj.get("recovery_growth") is not None and bhl is not None else brec
        if any(adj.get(k) is not None for k in ("year1_growth", "half_life_years", "revenue_growth", "fcf_margin", "terminal_growth", "recovery_growth")):
            if V.value_per_share(dummy, cg, cm, replace(p, terminal_growth=ctg), half_life=chl, recovery=crec) > V.value_per_share(dummy, bg, bm, replace(p, terminal_growth=btg), half_life=bhl, recovery=brec) + 1e-9:
                errors.append("bear_adjustment: el ajuste es más optimista que el escenario bajista de la tesis")
    except (KeyError, TypeError, ValueError):
        pass
    extra = a.get("extra_invalidation") or []
    return (errors + check_rules(extra, available, "extra_invalidation")
            + check_rule_set(list(thesis.get("invalidation") or []) + list(extra), "extra_invalidation"))


def check_smell_test(ans: Dict[str, Any], sc_before: Dict[str, Dict[str, Any]], pack: Pack,
                     pol: Optional[V.Policy] = None,
                     terminal_growth_bounds: Optional[Tuple[float, float]] = None) -> List[str]:
    """Validates the one-shot smell test (keep: true|false, optional cited adjustments keeping order and bounds)."""


    p = pol or _default_policy()
    to_check = {k: v for k, v in ans.items() if k != "adjustments"} if ans.get("keep") is True else ans
    errors = check_claims(to_check, pack) + check_forbidden(to_check)
    if not isinstance(ans.get("keep"), bool):
        errors.append("keep: debe ser true o false")
    if not str(ans.get("assessment") or "").strip():
        errors.append("assessment: falta la valoración de la prueba de olfato")
    if not (ans.get("evidence") or []):
        errors.append("smell_test: falta evidencia citada")
    if ans.get("keep") is False:
        adjs = ans.get("adjustments") or {}
        any_change = False
        for k in ("bear", "base", "bull"):
            a = adjs.get(k) or {}
            if not isinstance(a, dict):
                continue
            if a.get("terminal_growth") is not None and terminal_growth_bounds is not None:
                lo_tg, hi_tg = float(terminal_growth_bounds[0]), min(float(terminal_growth_bounds[1]), p.discount_rate - 0.02)
                if not isinstance(a["terminal_growth"], (int, float)) or not (lo_tg - 1e-9 <= float(a["terminal_growth"]) <= hi_tg + 1e-9):
                    errors.append(f"adjustments.{k}.terminal_growth: debe ser null o una fracción entre {lo_tg:.3f} y {hi_tg:.3f}")
            if any(a.get(f) is not None for f in ("year1_growth", "recovery_growth", "half_life_years", "revenue_growth", "fcf_margin", "terminal_growth")):
                any_change = True
                if not str(a.get("why") or "").strip():
                    errors.append(f"adjustments.{k}.why: falta justificar el cambio")
                if not (a.get("evidence") or []):
                    errors.append(f"adjustments.{k}: falta evidencia citada para el cambio")
        if not any_change:
            errors.append("adjustments: keep es false pero no hay ningún ajuste numérico")
        else:
            bounds = load()["valuation"]["assumption_bounds"]
            lo_m, hi_m = bounds["fcf_margin"]
            try:
                sc_after = N.apply_smell_test(sc_before, ans)
                specs = [_scenario_spec(sc_after[k], p) for k in ("bear", "base", "bull")]
                g_in, m, hl, c5, tgs = [sp[0] for sp in specs], [sp[1] for sp in specs], [sp[2] for sp in specs], [sp[3] for sp in specs], [sp[5] for sp in specs]
                uses_hl = all(h is not None for h in hl)
                if not (c5[0] < c5[1] < c5[2] and m[0] < m[1] < m[2]):
                    errors.append("adjustments: tras los cambios no se cumple bajista < normal < alcista")
                if terminal_growth_bounds is not None and not (tgs[0] <= tgs[1] <= tgs[2]):
                    errors.append("adjustments: el crecimiento terminal debe quedar no decreciente (bajista <= normal <= alcista)")
                if uses_hl:
                    lo_g1, hi_g1 = bounds["year1_growth"]
                    lo_hl, hi_hl = bounds["half_life_years"]
                    lo_r, hi_r = bounds["recovery_growth"]
                    recs = [N.scenario_recovery(sc_after[k]) for k in ("bear", "base", "bull")]
                    if not (g_in[0] <= g_in[1] <= g_in[2]):
                        errors.append("adjustments: el año 1 debe quedar no decreciente (bajista <= normal <= alcista)")
                    if (any(not lo_g1 <= x <= hi_g1 for x in g_in) or any(not lo_hl <= x <= hi_hl for x in hl)
                            or any(not lo_m <= x <= hi_m for x in m)
                            or any(r is not None and not lo_r <= r <= hi_r for r in recs)):
                        errors.append("adjustments: supuesto ajustado fuera de los límites de config/deep.json")
            except (KeyError, TypeError, ValueError):
                errors.append("adjustments: supuestos ajustados no válidos")
    return errors
