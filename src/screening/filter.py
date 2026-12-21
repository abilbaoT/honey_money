"""Filter of a strategy: hygiene (what is not analysed) and mandate (the strategy's hard rules).

decide() runs in the worker processes on one company of the catalog; the result says whether it passes
and, if not, why:
    HYGIENE       left out by the hygiene of the strategy (sector profile, foreign issuer, size)
    DATA_QUALITY  a required metric, or a metric a rule needs, has no value
    ECONOMIC      a rule of the mandate fails
A company that passes the hygiene belongs to the universe of the strategy: the score computes its inputs
(src/scoring/inputs.py) for the percentiles and the price regression, whether it passes the mandate or not.
"""
from typing import Any, Dict

from src.screening import rules
from src.screening.sectors import industry_of, profile_of


ENTRY_VETO = "ENTRY_VETO"


def apply_entry_veto(rows, profile):
    """Run the DEEP entry checks that can be resolved from the cutoff's XBRL and peer universe."""
    from src.deep import signals
    from src.deep.run import peers

    industries = {r["cik"]: r["veto_industry"] for r in rows if "veto_industry" in r}
    for row in rows:
        if not row["passed"]:
            continue
        own = row["veto_industry"]
        label, comparable = peers(row["cik"], industries)
        measured = row["veto_signals"] + signals.industry_signals(own, comparable, label)
        slowdown = signals.structural_slowdown(measured)
        if slowdown is not None:
            measured.append(slowdown)
        checks, _ = signals.checklist(measured, profile)
        hits = signals.entry_veto_hits(checks, profile)
        if hits:
            row.update(passed=False, failure_type=ENTRY_VETO, reasons=[hit["label"] for hit in hits])


def _hygiene(c, profile: str, hyg: Dict[str, Any], sic: str = ""):
    """(failure type, reason) or None if the company belongs to the universe of the strategy."""
    if profile in hyg.get("exclude_profiles", []):
        return "HYGIENE", f"sector profile {profile} is not analysed by this strategy"
    exc_ind = hyg.get("exclude_industries")
    if exc_ind:
        ind = industry_of(sic)
        if ind in exc_ind:
            return "HYGIENE", f"industry {ind} is not analysed by this strategy"
    if hyg.get("exclude_foreign_issuers") and c.facts.is_foreign:
        return "HYGIENE", "foreign private issuer (20-F / 40-F), out of scope"
    sic_s = "" if sic is None else str(sic)
    cik_s = str(getattr(c.facts, "cik", "") or "").zfill(10) if getattr(c.facts, "cik", None) else ""
    exc_ciks = hyg.get("exclude_ciks") or {}
    if cik_s and cik_s in exc_ciks:
        return "HYGIENE", exc_ciks[cik_s]
    if sic_s and sic_s in (hyg.get("exclude_sic_codes") or ()):
        return "HYGIENE", f"SIC {sic_s} is excluded by this strategy"
    for ex in hyg.get("exclude_sic_when", []):
        matched = (sic_s in ex.get("sic_codes", ())) or (
            bool(ex.get("sic_prefixes")) and sic_s.startswith(tuple(ex["sic_prefixes"]))
        )
        if matched and rules.evaluate(ex["rule"], c, profile).passed:
            return "HYGIENE", ex["reason"]
    lo, hi = hyg.get("market_cap_usd", [None, None])
    if lo is not None or hi is not None:
        mc = c.get("market_cap")
        if not mc.ok:
            return "DATA_QUALITY", f"market_cap missing ({mc.status}: {mc.note})"[:240]
        if (lo is not None and mc.value < lo) or (hi is not None and mc.value > hi):
            return "HYGIENE", f"market cap {mc.value / 1e6:,.0f} M$ outside {lo}-{hi}"
    lacking = [f"{n} missing ({c.get(n).status})" for n in hyg.get("required_metrics", []) if not c.get(n).ok]
    if lacking:
        return "DATA_QUALITY", "; ".join(lacking)
    return None


def decide(c, sic: str, strategy: Dict[str, Any], name: str = "") -> Dict[str, Any]:
    """strategy: {"hygiene", "mandate", "inputs" (specs), "recency", "business_model"} (see pipeline)."""
    from src.scoring.inputs import compute_all
    from src.scoring.quality import business_model

    profile = profile_of(sic, c.value("revenue_ttm"), name, c)
    out = {"profile": profile, "passed": False, "universe": False, "failure_type": "", "reasons": [], "missing": [],
           "branches": []}
    h = _hygiene(c, profile, strategy["hygiene"], sic)
    if h:
        out.update(failure_type=h[0], reasons=[h[1]])
        return out
    res = rules.evaluate(strategy["mandate"], c, profile)
    out.update(passed=res.passed, universe=True, missing=res.missing, branches=res.branches, soft=res.soft,
               reasons=res.failed or res.missing,
               failure_type="" if res.passed else ("ECONOMIC" if res.status == rules.FAIL else "DATA_QUALITY"))
    out["classification"] = {
        "profile": profile, "industry": industry_of(sic),
        "business_model": business_model(c.value("asset_turnover"), c.value("capex_to_revenue"), strategy["business_model"]),
        "life_cycle_dickinson": c.value("life_cycle_dickinson"), "life_cycle_adjusted": c.value("life_cycle_adjusted"),
    }
    out["profile_metrics"] = {
        k: c.value(k) for k in ("market_cap", "revenue_cagr_3y", "revenue_growth_ttm_yoy",
                                "dividend_yield_ttm", "shareholder_yield_ttm")
    }
    out["inputs"] = {k: (v, s, n[:160]) for k, (v, s, n) in compute_all(c, strategy["inputs"], strategy["recency"]).items()}
    return out



def screen_company(t: Dict[str, Any], facts) -> Dict[str, tuple]:
    """Worker function (src/financials/store.map_companies): {symbol: (decision, {metric: catalog status})}."""
    from src.financials.catalog import Company
    from src.financials.coverage import statuses
    from src.monitoring.holding import publication

    extra = t["extra"]
    out = {}
    for sym, market in extra["market"].items():
        c = Company(facts, dict(market, classes_included=t["classes_included"]), sym, extra["cutoff"])
        d = decide(c, extra["sic"].get(sym, ""), extra["strategy"], extra.get("name", {}).get(sym, ""))
        d["publication"] = publication(facts)
        d["inflection"] = d["failure_type"] == "ECONOMIC" and any(
            rule.get("metric") == "revenue_growth_spike_ratio"
            and rules.evaluate(rule, c, d["profile"]).status == rules.FAIL
            for rule in extra["strategy"]["mandate"].get("all", ())
        )
        if extra["strategy"].get("entry_veto_profile") and d["universe"]:
            from src.deep import signals
            from src.deep.run import ff48_of

            sic = extra["sic"].get(sym, "")
            d["veto_industry"] = dict(signals.industry_row({}, facts), sic4=sic, ff48=ff48_of(sic),
                                      ff12=d["classification"]["industry"])
            if d["passed"]:
                d["veto_signals"] = signals.company_signals(facts)
                acquisitions = c.get("acquisitions_to_revenue_3y")
                if acquisitions.ok:
                    d["veto_signals"].append(signals.Signal("acquisitions_to_revenue_3y", acquisitions.value,
                                                            acquisitions.as_of, acquisitions.note))
        values = c.all_values()
        d["calculated"] = sorted(n for n, v in values.items() if v.ok and "calculated:" in v.note)   # estimated, not reported
        out[sym] = (d, statuses(values))
    return out
