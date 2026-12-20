"""Extraction of one company's facts from its companyfacts JSON.

For every concept of config/financial_data.json and every period, ONE value:
- only facts filed on or before the cutoff, in the reporting currency (or shares);
- for each tag and period, the latest filed version;
- among tags, those of the latest report that gives the period (restatements win), and of them
  the first one in the concept's order of precedence; tags are never added together, except the
  concept's "parts" when none of its total tags is reported.

Result (CompanyFacts):
- annual:    {concept: {fiscal year end: Fact}} from annual reports (10-K, 20-F, 40-F);
- quarters:  {concept: [discrete quarters, latest first]} for flows, rebuilt from quarterly and
             year-to-date facts (12 to 17 week quarters, so 52-53 week years fit);
- instants:  {concept: {date: Fact}} balance sheet values of every report;
- latest_period_end: end of the latest period the company has reported. A value only counts
  as current if its date is within one quarter of it (see `is_current`);
- rejected:  {concept: [values left out as implausible, with the reason]} (see `plausibility` in
             the configuration): scale errors (x1000), spikes and impossible signs.
"""
import math
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

from src.financials.config import Concept, load_config, param

CORE_FLOWS = ("revenue", "operating_income", "net_income", "operating_cash_flow")


@lru_cache(maxsize=None)
def to_date(s: str) -> date:
    return date.fromisoformat(s[:10])


def days_between(start: str, end: str) -> int:
    return (to_date(end) - to_date(start)).days


@dataclass(slots=True)
class Fact:
    val: float
    end: str
    start: Optional[str] = None
    tag: str = ""
    form: str = ""
    filed: str = ""
    accn: str = ""
    fy: Optional[int] = None
    how: str = "reported"           # reported | parts | partial | derived
    raw: Optional[float] = None     # shares before the split adjustment
    split_factor: float = 1.0

    @property
    def days(self) -> int:
        return days_between(self.start, self.end) if self.start else 0


@dataclass
class CompanyFacts:
    cik: str
    standard: str                   # us-gaap | ifrs-full
    currency: str
    filer_category: str             # DOMESTIC_SEC_FILER | FOREIGN_PRIVATE_ISSUER | NO_RECENT_ANNUAL_REPORT
    latest_period_end: Optional[str]
    fiscal_years: List[Tuple[int, str, str]]                       # (fiscal year, start, end), latest first
    annual: Dict[str, Dict[str, Fact]] = field(default_factory=dict)
    quarters: Dict[str, List[Fact]] = field(default_factory=dict)
    periods: Dict[str, List[Fact]] = field(default_factory=dict)   # year-to-date and annual flows, latest end first
    equivalent_tags: Dict[str, set] = field(default_factory=dict)  # tag pairs reported with the same value
    instants: Dict[str, Dict[str, Fact]] = field(default_factory=dict)
    split_events: List[Dict[str, Any]] = field(default_factory=list)
    ipo_date: Optional[str] = None
    rejected: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    cover_classes: List[Dict[str, Any]] = field(default_factory=list)   # shares by class on the latest cover

    @property
    def has_data(self) -> bool:
        return bool(self.annual or self.quarters or self.instants)

    @property
    def is_foreign(self) -> bool:
        return self.filer_category == "FOREIGN_PRIVATE_ISSUER"

    def is_current(self, end: Optional[str]) -> bool:
        """True if a value dated `end` belongs to the company's latest period (one quarter of tolerance)."""
        if not end or not self.latest_period_end:
            return False
        return days_between(end, self.latest_period_end) <= param("staleness_tolerance_days")


# ---------------------------------------------------------------------------
# Raw facts
# ---------------------------------------------------------------------------

def _forms() -> Tuple[set, set]:
    return set(param("annual_report_forms")), set(param("interim_report_forms"))


def _filer_category(facts_root: Dict[str, Any], cutoff: str) -> str:
    """Latest annual form filed by the cutoff: 10-K -> domestic; 20-F / 40-F -> foreign private issuer
    (a company that moved from 20-F to 10-K, like Atlassian, is domestic from then on)."""
    latest: Tuple[str, str] = ("", "")
    nodes = list(facts_root.get("dei", {}).values())
    nodes += [facts_root.get(tax, {}).get(tag, {}) for tax in ("us-gaap", "ifrs-full")
              for tag in ("Assets", "NetIncomeLoss", "ProfitLoss")]
    for node in nodes:
        for items in node.get("units", {}).values():
            for u in items:
                form = str(u.get("form") or "")
                if not (form.startswith("10-K") or form.startswith("20-F") or form.startswith("40-F")):
                    continue
                filed = str(u.get("filed") or "")[:10]
                if filed > cutoff:
                    continue
                if (filed, form) > latest:
                    latest = (filed, form)
    if not latest[1]:
        return "NO_RECENT_ANNUAL_REPORT"
    if latest[1].startswith("10-K"):
        return "DOMESTIC_SEC_FILER"
    return "FOREIGN_PRIVATE_ISSUER"


def _standard_and_currency(facts_root: Dict[str, Any], cutoff: str) -> Tuple[str, str]:
    """Taxonomy and currency of the latest Assets / revenue facts filed by the cutoff."""
    best: Tuple[str, str, str] = ("", "us-gaap", "USD")
    for tax, tags in (("us-gaap", ("Assets", "Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax")),
                      ("ifrs-full", ("Assets", "Revenue"))):
        node = facts_root.get(tax, {})
        for tag in tags:
            for unit, items in node.get(tag, {}).get("units", {}).items():
                for u in items:
                    filed = str(u.get("filed") or "")[:10]
                    if filed <= cutoff and filed > best[0]:
                        best = (filed, tax, unit)
    return best[1], best[2]


def _raw_facts(node: Dict[str, Any], unit_ok, forms: set, cutoff: str, tag: str) -> List[Dict[str, Any]]:
    out = []
    for unit, items in node.get("units", {}).items():
        if not unit_ok(unit):
            continue
        for u in items:
            if u.get("val") is None or not u.get("end"):
                continue
            filed = str(u.get("filed") or "")[:10]
            if filed > cutoff or str(u.get("form") or "") not in forms:
                continue
            start = u.get("start")
            out.append({
                "val": float(u["val"]), "start": start if start and start != u["end"] else None, "end": u["end"],
                "filed": filed, "form": u.get("form", ""), "accession_number": u.get("accn", ""),
                "fy": u.get("fy"), "source_tag": tag,
            })
    return out


def _latest_version(raw: List[Dict[str, Any]]) -> Dict[Tuple, Dict[str, Any]]:
    """{(start, end): latest filed fact} of one tag (amendment wins a tie)."""
    best: Dict[Tuple, Dict[str, Any]] = {}
    for f in raw:
        key = (f["start"], f["end"])
        rank = (f["filed"], "/A" in f["form"], f["accession_number"])
        cur = best.get(key)
        if cur is None or rank > (cur["filed"], "/A" in cur["form"], cur["accession_number"]):
            best[key] = f
    return best


def _to_fact(f: Dict[str, Any], how: str = "reported") -> Fact:
    shares_adj = f.get("shares_adjusted")
    return Fact(
        val=float(shares_adj if shares_adj is not None else f["val"]), end=f["end"], start=f["start"],
        tag=f["source_tag"], form=f["form"], filed=f["filed"], accn=f["accession_number"], fy=f.get("fy"), how=how,
        raw=float(f.get("shares_raw", f["val"])) if shares_adj is not None else None,
        split_factor=float(f.get("split_adjustment_factor") or 1.0),
    )


def _scale_related(a: float, b: float) -> bool:
    """True if two values differ by one of the scale factors (x1000, x1000000) of the configuration."""
    cfg = param("plausibility")
    lo, hi = sorted((abs(a), abs(b)))
    if lo == 0:
        return False
    return any(abs(hi / lo / f - 1.0) <= cfg["scale_tolerance"] for f in cfg["scale_factors"])


def _rate(f: Fact) -> float:
    """Size of a value comparable across periods of different length (flows per day)."""
    return abs(f.val) / f.days if f.start and f.days > 0 else abs(f.val)


def _resolve_scale_conflicts(out: Dict[Tuple, Fact], conflicts: Dict[Tuple, List[Dict[str, Any]]],
                             rejected: List[Dict[str, Any]], reference: Optional[List[float]] = None) -> None:
    """Two total tags of one report differ by x1000: the one closest to the company's other periods wins
    (the periods without a conflict; else `reference`, the rates of the concept in every report)."""
    ref = sorted(_rate(f) for k, f in out.items() if k not in conflicts and f.val) or sorted(reference or [])
    for key, cands in conflicts.items():
        if not ref:
            out.pop(key, None)
            rejected.append({"start": key[0], "end": key[1], "val": cands[0]["val"],
                             "tag": "/".join(c["source_tag"] for c in cands),
                             "reason": "scale conflict between tags of one report, no other period to compare"})
            continue
        median = ref[len(ref) // 2]
        facts = [_to_fact(c) for c in cands]
        best = min(facts, key=lambda f: abs(math.log(max(_rate(f), 1e-12) / median)))
        for f in facts:
            if f is not best and _scale_related(f.val, best.val):
                rejected.append({"start": f.start, "end": f.end, "val": f.val, "tag": f.tag,
                                 "reason": f"scale error: {f.tag} is x{abs(f.val / best.val):,.0f} of {best.tag} in the same report"})
        out[key] = best


def _series_groups(sel: Dict[Tuple, Fact]) -> List[List[Tuple[Tuple, Fact]]]:
    """The values of one concept as series of comparable periods (instants; flows by length), oldest first."""
    groups: Dict[int, List[Tuple[Tuple, Fact]]] = {}
    for k, f in sel.items():
        groups.setdefault(round(f.days / 91) if f.start else -1, []).append((k, f))
    return [sorted(g, key=lambda kf: kf[1].end) for g in groups.values()]


def _implausible(name: str, sel: Dict[Tuple, Fact], assets: float = 0.0) -> Dict[Tuple, str]:
    """{period: reason} of the values of one concept that are left out (sign, spike, scale)."""
    cfg = param("plausibility")
    bad: Dict[Tuple, str] = {}
    if name in cfg["nonnegative"]:
        floor = cfg["negative_materiality_to_assets"] * abs(assets)
        for k, f in sel.items():
            if f.val < 0 and abs(f.val) >= floor:
                bad[k] = f"negative value ({f.val:,.0f}) of a concept that cannot be negative"
    if name not in cfg["scale_concepts"]:
        return bad
    spike = cfg["spike_factor"]
    lo, hi = cfg["scale_band"]
    near = cfg["scale_neighbour_max"]
    for series in _series_groups({k: f for k, f in sel.items() if k not in bad}):
        rates = [_rate(f) for _, f in series]
        for i, (k, f) in enumerate(series):
            r = rates[i]
            if r == 0:
                continue
            if 0 < i < len(series) - 1 and rates[i - 1] > 0 and rates[i + 1] > 0:
                up = r / rates[i - 1] >= spike and r / rates[i + 1] >= spike
                down = rates[i - 1] / r >= spike and rates[i + 1] / r >= spike
                if up or down:
                    bad[k] = (f"spike: x{r / rates[i - 1]:,.4g} against the period before and "
                              f"x{r / rates[i + 1]:,.4g} against the one after")
                    continue
            for side in ((i - 1, i - 2), (i + 1, i + 2)):
                if not all(0 <= j < len(series) for j in side):
                    continue
                n1, n2 = rates[side[0]], rates[side[1]]
                if n1 <= 0 or n2 <= 0 or max(n1, n2) / min(n1, n2) > near:
                    continue
                if all(lo <= r / n <= hi for n in (n1, n2)) or all(lo <= n / r <= hi for n in (n1, n2)):
                    bad[k] = f"scale error: x{r / n1:,.4g} against the two adjacent periods"
                    break
    return bad


def _share_scale(name: str, sel: Dict[Tuple, Fact], implied: Dict[Tuple, float],
                 rejected: Dict[str, List[Dict[str, Any]]]) -> None:
    """Weighted average shares reported in thousands (or x1000) in some reports: corrected when net income /
    diluted EPS of the same period gives the same number x1000 (the error is then certain)."""
    for k, f in sel.items():
        ref = implied.get(k)
        if not ref or not f.val:
            continue
        for factor in param("plausibility")["scale_factors"]:
            for scale in (factor, 1.0 / factor):
                if 0.8 <= f.val * scale / ref <= 1.25:
                    rejected.setdefault(name, []).append({
                        "start": f.start, "end": f.end, "val": f.val, "tag": f.tag, "action": "corrected",
                        "reason": f"shares x{1 / scale:,.4g} of net income / diluted EPS: corrected"})
                    f.val *= scale
                    if f.raw is not None:
                        f.raw *= scale
                    break
            else:
                continue
            break


def _implied_shares(raw_by_concept, standard: str, cfg) -> Dict[Tuple, float]:
    """{period: net income / diluted EPS} where both are reported and EPS is not tiny."""
    sel = {}
    for name in ("net_income", "eps_diluted"):
        by_tag = raw_by_concept.get(name)
        sel[name] = _select(cfg.concepts[name], {t: _latest_version(v) for t, v in by_tag.items()}, standard) if by_tag else {}
    out = {}
    for k, eps in sel["eps_diluted"].items():
        ni = sel["net_income"].get(k)
        if ni is not None and abs(eps.val) >= 0.05 and ni.val:
            out[k] = abs(ni.val / eps.val)
    return out


def _reject(name: str, sel: Dict[Tuple, Fact], rejected: Dict[str, List[Dict[str, Any]]],
            assets: float = 0.0) -> Dict[Tuple, Fact]:
    bad = _implausible(name, sel, assets)
    seen = {(r["start"], r["end"]) for r in rejected.get(name, []) if r.get("action") != "corrected"}
    for k, reason in bad.items():
        f = sel[k]
        if (f.start, f.end) not in seen:
            rejected.setdefault(name, []).append({"start": f.start, "end": f.end, "val": f.val, "tag": f.tag,
                                                  "reason": reason})
            seen.add((f.start, f.end))
    return {k: f for k, f in sel.items() if k not in bad}


def _select(concept: Concept, by_tag: Dict[str, Dict[Tuple, Dict[str, Any]]], taxonomy: str,
            rejected: Optional[List[Dict[str, Any]]] = None, reference: Optional[List[float]] = None) -> Dict[Tuple, Fact]:
    """One fact per period: first total tag by precedence; else the parts added together.
    Two total tags of one report that differ by a scale factor are resolved against the other periods."""
    totals = [t for t in concept.tags.get(taxonomy, ()) if t in by_tag] + [t for t in by_tag if t.startswith("custom:")]
    if concept.kind == "shares_instant" and "dei" in concept.tags:
        totals = [t for t in concept.tags["dei"] if t in by_tag] + totals
    parts = [t for t in concept.parts.get(taxonomy, ()) if t in by_tag]
    periods = {k for t in totals + parts for k in by_tag[t]}
    out: Dict[Tuple, Fact] = {}
    conflicts: Dict[Tuple, List[Dict[str, Any]]] = {}
    check_scale = concept.name in param("plausibility")["scale_concepts"]
    for key in sorted(periods, key=lambda k: tuple(str(x) for x in k)):   # fixed order: the result never depends on set order
        # the latest report that gives the period wins (restatements); within it, precedence
        latest = max(by_tag[t][key]["filed"] for t in totals + parts if key in by_tag[t])
        same_report = [by_tag[t][key] for t in totals if key in by_tag[t] and by_tag[t][key]["filed"] == latest]
        if check_scale and len(same_report) > 1 and any(
                _scale_related(a["val"], b["val"]) for i, a in enumerate(same_report) for b in same_report[i + 1:]):
            conflicts[key] = same_report
        own = [f for f in same_report if f["source_tag"].startswith("custom:")]
        if concept.custom_sum and len(own) > 1 and len(own) == len(same_report):   # the company splits it in lines
            fact = _to_fact(own[0], how="parts")
            fact.val = sum(f["val"] for f in own)
            fact.tag = "+".join(f["source_tag"] for f in own)
            out[key] = fact
            continue
        if concept.largest_total and same_report:
            main = [f for f in same_report if f["source_tag"] not in concept.fallback_tags] or same_report
            chosen = max(main, key=lambda f: abs(f["val"]))
        else:
            chosen = same_report[0] if same_report else None
        if chosen is not None:
            out[key] = _to_fact(chosen)
            continue
        present = [by_tag[t][key] for t in parts if key in by_tag[t] and by_tag[t][key]["filed"] == latest]
        if not present:
            continue
        if len(present) == len(concept.parts[taxonomy]):
            fact = _to_fact(present[0], how="parts")
            fact.val = sum(p["val"] for p in present)
            fact.tag = "+".join(p["source_tag"] for p in present)
            fact.filed = max(p["filed"] for p in present)
            out[key] = fact
        elif len(present) == 1:
            out[key] = _to_fact(present[0], how="partial" if concept.single_part == "partial" else "reported")
    if conflicts:
        _resolve_scale_conflicts(out, conflicts, rejected if rejected is not None else [], reference)
    return out


# ---------------------------------------------------------------------------
# Quarters
# ---------------------------------------------------------------------------

def equivalent_tags(by_tag: Dict[str, Dict[Tuple, Dict[str, Any]]], tolerance: float = 0.01) -> set:
    """Pairs of tags that the company reports with the same value for a same period: for it they are
    the same line, so one period can be subtracted from the other."""
    pairs = set()
    tags = list(by_tag)
    for i, a in enumerate(tags):
        for b in tags[i + 1:]:
            for key in by_tag[a].keys() & by_tag[b].keys():
                va, vb = by_tag[a][key]["val"], by_tag[b][key]["val"]
                if abs(va - vb) <= tolerance * max(abs(va), abs(vb), 1.0):
                    pairs.add((a, b))
                    pairs.add((b, a))
                    break
    return pairs


def comparable(a: Fact, b: Fact, equivalent: set) -> bool:
    """Same line: same tag, tags reported with the same value, or the total and the sum of all its parts."""
    if a.tag == b.tag or (a.tag, b.tag) in equivalent:
        return True
    whole = ("reported", "derived", "parts")
    return "parts" in (a.how, b.how) and a.how in whole and b.how in whole


def discrete_quarters(periods: List[Fact], is_average: bool = False, equivalent: Optional[set] = None) -> List[Fact]:
    """Discrete quarters, latest first: reported quarters, or the difference of two year-to-date
    periods with the same start (for the fourth quarter: the fiscal year minus nine months).
    Two periods are only subtracted if they carry the same tag, or tags the company reports with
    the same value (`equivalent`): never two different lines."""
    equivalent = equivalent or set()
    q_lo, q_hi = param("quarter_period_days")
    flows = [(p, to_date(p.start).toordinal(), p.days) for p in periods if p.start]
    by_end: Dict[str, List[Tuple[Fact, int, int]]] = {}
    by_start: Dict[int, List[Tuple[Fact, int, int]]] = {}
    for item in flows:
        by_end.setdefault(item[0].end, []).append(item)
        by_start.setdefault(item[1], []).append(item)
    quarters: List[Fact] = []
    for end in sorted(by_end, reverse=True):
        cands = by_end[end]
        explicit = [c for c in cands if q_lo <= c[2] <= q_hi]
        if explicit:
            quarters.append(max(explicit, key=lambda c: (c[2], c[0].filed))[0])
            continue
        ytds = sorted((c for c in cands if c[2] > q_hi), key=lambda c: c[0].filed, reverse=True)
        if not ytds:
            continue
        ytd, ytd_start, ytd_days = min(ytds, key=lambda c: c[2])
        prior = None
        for s in range(ytd_start - 5, ytd_start + 6):
            for p, _, p_days in by_start.get(s, ()):
                if (p.end < ytd.end and q_lo <= ytd_days - p_days <= q_hi and comparable(ytd, p, equivalent)
                        and (prior is None or p.end > prior[0].end)):
                    prior = (p, p_days)
        if prior is None:
            continue
        p, p_days = prior
        gap = ytd_days - p_days
        val = ((ytd.val * ytd_days - p.val * p_days) / gap) if is_average else (ytd.val - p.val)
        quarters.append(Fact(val=val, end=ytd.end, start=p.end, tag=ytd.tag, form=ytd.form, filed=ytd.filed,
                             accn=ytd.accn, how="derived" if ytd.how == "reported" else ytd.how))
    quarters += _fourth_quarters(flows, quarters, equivalent, is_average)
    quarters.sort(key=lambda q: q.end, reverse=True)
    final: List[Fact] = []
    for q in quarters:  # one quarter per ~3 months (quarters are sorted latest first)
        if not final or days_between(q.end, final[-1].end) >= 45:
            final.append(q)
    return final


def _fourth_quarters(flows, quarters: List[Fact], equivalent: set, is_average: bool) -> List[Fact]:
    """Last quarter of a fiscal year without a nine-month period: the year minus its three quarters,
    when they are the same line as the year and cover it without gaps."""
    a_lo, a_hi = param("annual_period_days")
    gap = param("ttm_max_gap_days")
    have = {q.end for q in quarters}
    out = []
    for fy, _, fy_days in flows:
        if not (a_lo <= fy_days <= a_hi) or fy.end in have:
            continue
        inside = sorted((q for q in quarters if q.start and fy.start <= q.start and q.end < fy.end
                         and days_between(q.end, fy.end) >= 45 and comparable(fy, q, equivalent)), key=lambda q: q.end)
        if len(inside) != 3 or abs(days_between(fy.start, inside[0].start)) > gap:
            continue
        if any(abs(days_between(a.end, b.start)) > gap for a, b in zip(inside, inside[1:])):
            continue
        last_days = days_between(inside[-1].end, fy.end)
        if is_average:
            val = (fy.val * fy_days - sum(q.val * q.days for q in inside)) / last_days if last_days > 0 else None
        else:
            val = fy.val - sum(q.val for q in inside)
        if val is not None:
            out.append(Fact(val=val, end=fy.end, start=inside[-1].end, tag=fy.tag, form=fy.form, filed=fy.filed,
                            accn=fy.accn, how="derived" if fy.how == "reported" else fy.how))
    return out


# ---------------------------------------------------------------------------
# Fiscal years
# ---------------------------------------------------------------------------

def _fiscal_year_label(f: Fact) -> int:
    """A fiscal year that ends in January or February is mostly the previous calendar year (retailers, and
    52-53 week years that end on the first days of January). The "fy" of the fact is not used: the latest
    version of a fact comes from a later report, whose fiscal year it carries (EXEL: the year ended
    2025-01-03 is re-reported in the 10-K of 2026 with fy 2025, and collided with the year ended 2026-01-02)."""
    end = to_date(f.end)
    return end.year - 1 if end.month in (1, 2) else end.year


def _fiscal_years(annual_flows: Dict[str, Dict[Tuple, Fact]]) -> List[Tuple[int, str, str]]:
    by_label: Dict[int, Tuple[str, str]] = {}
    for c in CORE_FLOWS:
        for f in annual_flows.get(c, {}).values():
            label = _fiscal_year_label(f)
            if label not in by_label or f.end > by_label[label][1]:
                by_label[label] = (f.start, f.end)
    years = sorted(((fy, s, e) for fy, (s, e) in by_label.items()), key=lambda x: x[2], reverse=True)
    return years[:12]


def _match_end(target: str, ends, tolerance: int = 7) -> Optional[str]:
    if target in ends:
        return target
    near = [e for e in ends if abs(days_between(e, target)) <= tolerance]
    return min(near, key=lambda e: abs(days_between(e, target))) if near else None


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------

def extract(data: Dict[str, Any], cutoff: Optional[str], cik: str = "") -> CompanyFacts:
    from src.financials.splits import normalize_share_facts, resolve_company_splits

    cfg = load_config()
    cutoff = (cutoff or "9999-12-31")[:10]
    root = data.get("facts", {})
    filer = _filer_category(root, cutoff)
    standard, currency = _standard_and_currency(root, cutoff)
    annual_forms, interim_forms = _forms()
    if filer != "FOREIGN_PRIVATE_ISSUER":
        interim_forms = {f for f in interim_forms if not f.startswith("6-K")}
    all_forms = annual_forms | interim_forms

    # Split events (for share counts)
    split_raw = []
    for qualified in param("split_ratio_tags"):
        tax, tag = qualified.split(":")
        split_raw += _raw_facts(root.get(tax, {}).get(tag, {}), lambda u: True, all_forms | {"8-K"}, cutoff, tag)
    share_raw_all: Dict[str, List[Dict[str, Any]]] = {}

    raw_by_concept: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    for c in cfg.concepts.values():
        by_tag: Dict[str, List[Dict[str, Any]]] = {}
        taxes = [standard] + (["dei"] if c.kind == "shares_instant" else [])
        for tax in taxes:
            for tag in c.tags.get(tax, ()) + c.parts.get(tax, ()):
                node = root.get(tax, {}).get(tag)
                if not node:
                    continue
                if c.is_shares:
                    unit_ok = lambda u: u == "shares"
                elif c.kind in ("per_share", "per_share_instant"):
                    unit_ok = lambda u, cur=currency: u == f"{cur}/shares"
                else:
                    unit_ok = lambda u, cur=currency: u == cur
                raw = _raw_facts(node, unit_ok, all_forms, cutoff, tag)
                if raw:
                    by_tag[tag] = raw
        for pattern in c.custom_patterns:    # the company's own tags (XBRL of its reports, src/fetch/sec_xbrl.py)
            for tag, node in sorted(root.get("custom", {}).items()):
                if f"custom:{tag}" not in by_tag and re.search(pattern, tag, re.I) and not (
                        c.custom_exclude and re.search(c.custom_exclude, tag, re.I)):
                    raw = _raw_facts(node, lambda u, cur=currency: u == cur, all_forms, cutoff, f"custom:{tag}")
                    if raw:
                        by_tag[f"custom:{tag}"] = raw
        if by_tag:
            raw_by_concept[c.name] = by_tag
            if c.is_shares:
                share_raw_all[c.name] = [f for v in by_tag.values() for f in v]

    split_events, ipo_date = resolve_company_splits(
        cik, split_raw, share_facts=[f for v in share_raw_all.values() for f in v], data_cutoff=cutoff)
    basis = {"shares_diluted_weighted_avg": "DILUTED_WEIGHTED_AVG", "shares_basic_weighted_avg": "BASIC_WEIGHTED_AVG",
             "shares_outstanding_point_in_time": "POINT_IN_TIME_OUTSTANDING"}
    for name, by_tag in raw_by_concept.items():
        if cfg.concepts[name].is_shares:
            for tag in list(by_tag):
                by_tag[tag] = normalize_share_facts(
                    by_tag[tag], split_events, share_basis=basis.get(name, "DILUTED_WEIGHTED_AVG"),
                    data_cutoff=cutoff, ipo_date=None)

    out = CompanyFacts(cik=cik, standard=standard, currency=currency, filer_category=filer,
                       latest_period_end=None, fiscal_years=[], split_events=split_events, ipo_date=ipo_date)
    a_lo, a_hi = param("annual_period_days")
    assets_raw = [f for v in raw_by_concept.get("total_assets", {}).values() for f in v]
    assets = max(assets_raw, key=lambda f: (f["end"], f["filed"]))["val"] if assets_raw else 0.0
    implied = _implied_shares(raw_by_concept, standard, cfg)
    annual_flows: Dict[str, Dict[Tuple, Fact]] = {}
    annual_instants: Dict[str, Dict[str, Fact]] = {}
    for name, by_tag_raw in raw_by_concept.items():
        c = cfg.concepts[name]
        latest_all = {t: _latest_version(v) for t, v in by_tag_raw.items()}
        latest_annual = {t: _latest_version([f for f in v if f["form"] in annual_forms]) for t, v in by_tag_raw.items()}
        latest_annual = {t: v for t, v in latest_annual.items() if v}
        conflicts_rejected: List[Dict[str, Any]] = []
        sel_all = _select(c, latest_all, standard, conflicts_rejected)
        sel_annual = _select(c, latest_annual, standard, [], [_rate(f) for f in sel_all.values() if f.val])
        if conflicts_rejected:
            out.rejected.setdefault(name, []).extend(conflicts_rejected)
        if c.kind == "shares_avg":
            _share_scale(name, sel_all, implied, out.rejected)
            _share_scale(name, sel_annual, implied, {})
        sel_all = _reject(name, sel_all, out.rejected, assets)
        sel_annual = _reject(name, sel_annual, out.rejected, assets)
        if c.is_flow:
            periods = [f for f in sel_all.values() if f.start]
            if periods and c.kind == "per_share":  # not additive: only reported quarters
                q_lo, q_hi = param("quarter_period_days")
                out.quarters[name] = sorted((f for f in periods if q_lo <= f.days <= q_hi), key=lambda f: f.end, reverse=True)
            elif periods:
                eq = equivalent_tags(latest_all)
                qs = discrete_quarters(periods, is_average=(c.kind == "shares_avg"), equivalent=eq)
                if name in param("plausibility")["nonnegative"]:
                    floor = param("plausibility")["negative_materiality_to_assets"] * abs(assets)
                    for q in (q for q in qs if q.val < 0 and abs(q.val) >= floor):
                        out.rejected.setdefault(name, []).append({
                            "start": q.start, "end": q.end, "val": q.val, "tag": q.tag,
                            "reason": "negative quarter deduced from two year-to-date periods"})
                    qs = [q for q in qs if q.val >= 0 or abs(q.val) < floor]
                out.quarters[name] = [q for q in qs if not (c.is_shares and ipo_date and q.start and q.start < ipo_date)]
                out.equivalent_tags[name] = eq
                q_hi = param("quarter_period_days")[1]
                out.periods[name] = [
                    p for p in sorted((f for f in periods if f.days > q_hi), key=lambda f: (f.end, f.days), reverse=True)
                    if not (c.is_shares and ipo_date and p.start and p.start < ipo_date)
                ]
            yearly = {
                k: f for k, f in sel_annual.items()
                if f.start and a_lo <= f.days <= a_hi and not (c.is_shares and ipo_date and f.start < ipo_date)
            }
            if yearly:
                annual_flows[name] = yearly
        else:
            inst = {
                f.end: f for k, f in sel_all.items()
                if not f.start and not (c.is_shares and ipo_date and f.end < ipo_date)
            }
            if inst:
                out.instants[name] = inst
            yearly_inst = {
                f.end: f for k, f in sel_annual.items()
                if not f.start and not (c.is_shares and ipo_date and f.end < ipo_date)
            }
            if yearly_inst:
                annual_instants[name] = yearly_inst

    out.fiscal_years = _fiscal_years(annual_flows)
    for fy, start, end in out.fiscal_years:
        for name, periods in annual_flows.items():
            by_end = {}
            for f in periods.values():
                by_end.setdefault(f.end, []).append(f)
            m = _match_end(end, by_end)
            if m:
                f = max(by_end[m], key=lambda x: (x.days, x.filed))
                out.annual.setdefault(name, {})[end] = f
        for name, inst in annual_instants.items():
            m = _match_end(end, inst)
            if m:
                out.annual.setdefault(name, {})[end] = inst[m]

    ends = [q.end for c in CORE_FLOWS for q in out.quarters.get(c, [])[:1]]
    ends += [e for e in out.instants.get("total_assets", {})]
    ends += [e for _, _, e in out.fiscal_years[:1]]
    out.latest_period_end = max(ends) if ends else None
    out.cover_classes = _cover_classes(data.get("cover") or [], cutoff, split_events)
    return out


def split_factor_after(
    split_events: List[Dict[str, Any]],
    filed: str,
    cutoff: str,
    symbol: Optional[str] = None,
) -> float:
    """Product of the share-adjusting split events effective in (filed, cutoff]: what brings a share count presented
    on `filed` to the basis of the cutoff (divide a per-share amount by it). Same rule as the share series.
    When `symbol` is provided, symbol-scoped events for other share classes are ignored."""
    from src.financials.splits import SEC_EVENT_TYPES

    filed, cutoff = str(filed or "")[:10], str(cutoff or "9999-12-31")[:10]
    want = str(symbol or "").strip().upper()
    factor = 1.0
    for ev in split_events or []:
        eff = str(ev.get("effective_date") or "")[:10]
        ratio = float(ev.get("ratio") or 1.0)
        if not (ev.get("event_type", "split") in SEC_EVENT_TYPES and ratio > 0 and filed < eff <= cutoff):
            continue
        ev_sym = str(ev.get("symbol") or ev.get("ticker") or "").strip().upper()
        if want and ev_sym and ev_sym != want:
            continue
        factor *= ratio
    return factor


def conflicting_class_splits(
    split_events: List[Dict[str, Any]],
    filed: str,
    cutoff: str,
    cover_classes: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """True when share classes of the same issuer have different cumulative split factors in (filed, cutoff]."""
    from src.financials.splits import SEC_EVENT_TYPES

    filed_s, cutoff_s = str(filed or "")[:10], str(cutoff or "9999-12-31")[:10]
    syms = set()
    for ev in split_events or []:
        eff = str(ev.get("effective_date") or "")[:10]
        if ev.get("event_type", "split") in SEC_EVENT_TYPES and filed_s < eff <= cutoff_s:
            ev_sym = str(ev.get("symbol") or ev.get("ticker") or "").strip().upper()
            if ev_sym:
                syms.add(ev_sym)
    if not syms:
        return False
    for c in cover_classes or []:
        cs = str(c.get("symbol") or "").strip().upper()
        if cs:
            syms.add(cs)
    if len(syms) < 2:
        return False
    factors = [split_factor_after(split_events, filed_s, cutoff_s, symbol=s) for s in sorted(syms)]
    lo, hi = min(factors), max(factors)
    return lo > 0 and (hi / lo) > 1.0 + 1e-6


def _cover_classes(cover: List[Dict[str, Any]], cutoff: str,
                   split_events: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Shares of each class of stock on the cover of the latest report filed on or before the cutoff, brought to the
    share basis of the cutoff (a split after the report multiplies them; `shares_raw` keeps the cover's figure).
    Each class applies only its own split factor (never transferred across classes)."""
    seen = [c for c in cover if c.get("filed", "") <= cutoff and c.get("shares")]
    if not seen:
        return []
    last = max(c["filed"] for c in seen)
    out = []
    for c in seen:
        if c["filed"] != last:
            continue
        factor = split_factor_after(split_events or [], last, cutoff, symbol=c.get("symbol"))
        row = {k: c.get(k) for k in ("member", "shares", "date", "symbol", "filed")}
        row["shares_raw"] = row["shares"]
        row["shares"] = row["shares"] * factor
        row["split_factor"] = factor
        out.append(row)
    return out
