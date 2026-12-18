"""Sector profile of a company (config/sectors.json): the one definition for the filter and the score."""
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional

from src.paths import config_dir

SECTORS_FILE = config_dir() / "sectors.json"
DEFAULT = "DEFAULT"


@lru_cache(maxsize=1)
def sectors() -> Dict[str, Any]:
    data = json.loads(SECTORS_FILE.read_text(encoding="utf-8"))
    missing = set(data["order"]) ^ set(data["profiles"])
    if missing:
        raise ValueError(f"{SECTORS_FILE.name}: 'order' and 'profiles' differ in {sorted(missing)}")
    return data


def profile_names():
    return tuple(sectors()["order"]) + (DEFAULT,)


def _sic_matches(sic: str, spec: Dict[str, Any]) -> bool:
    return sic.startswith(tuple(spec.get("sic_prefixes", ()))) or sic in spec.get("sic_codes", ())


def _ratio(company, num: str, den: str) -> Optional[float]:
    """num / den of the latest fiscal year that reports num (annual figures: Schedule III comes with the 10-K only)."""
    n = company.annual_latest(num)
    if not n.ok:
        return None
    d = company.annual(den, n.as_of)
    return n.value / d.val if d is not None and d.val > 0 else None


def _holds(cond: Dict[str, Any], company) -> bool:
    if "all" in cond:
        return all(_holds(x, company) for x in cond["all"])
    if "any" in cond:
        return any(_holds(x, company) for x in cond["any"])
    r = _ratio(company, *cond["ratio"])
    return r is not None and r >= cond["min"]


def _no_common_shares(company) -> bool:
    """The cover of the latest report declares 0 common shares and the latest fiscal year has no weighted average
    shares: what is listed is preferred stock or notes (CHS, Qwest, Tennessee Valley Authority)."""
    facts = getattr(company, "facts", None)
    if any(x.get("shares") for x in getattr(facts, "cover_classes", None) or []):
        return False      # the cover by class shows common shares (HLNE, CWH: the undivided figure is 0)
    cover = (getattr(facts, "instants", None) or {}).get("shares_outstanding_point_in_time") or {}
    if not cover or cover[max(cover)].val != 0:
        return False
    fys = company.fiscal_years(1)
    return not fys or all(company.annual(k, fys[0][2]) is None
                          for k in ("shares_diluted_weighted_avg", "shares_basic_weighted_avg"))


def _also_matches(test: Dict[str, Any], sic: str, name: str, revenue_ttm: Optional[float], company) -> bool:
    """One of the `also` tests of a profile on the company's own data (see config/sectors.json)."""
    if "name_pattern" in test:
        cap = test.get("max_revenue_ttm_usd")
        return bool(re.search(test["name_pattern"], name or "", re.I)) and (cap is None or not revenue_ttm or revenue_ttm < cap)
    if test.get("no_common_shares"):
        return company is not None and _no_common_shares(company)
    if "when" in test:
        return company is not None and _sic_matches(sic, test) and _holds(test["when"], company)
    raise ValueError(f"{SECTORS_FILE.name}: unknown test {sorted(test)}")


def profile_of(sic: str, revenue_ttm: Optional[float] = None, name: str = "", company=None) -> str:
    """Sector profile of a company; `name` and `company` (a catalog Company) feed the `also` tests."""
    sic = "" if sic is None or str(sic) in ("None", "nan") else str(sic)
    for prof in sectors()["order"]:
        spec = sectors()["profiles"][prof]
        if _sic_matches(sic, spec):
            cap = spec.get("max_revenue_ttm_usd")
            if cap is None or revenue_ttm is None or revenue_ttm < cap:
                return prof
        if any(_also_matches(t, sic, name, revenue_ttm, company) for t in spec.get("also", ())):
            return prof
    return DEFAULT




INDUSTRIES_FILE = config_dir() / "industries.json"


@lru_cache(maxsize=1)
def industries() -> Dict[str, Any]:
    return json.loads(INDUSTRIES_FILE.read_text(encoding="utf-8"))


def industry_names():
    cfg = industries()
    return tuple(cfg["industries"].keys()) + (cfg["other"],)


def industry_of(sic: str) -> str:
    """Fama-French 12 industry of a SIC code (config/industries.json)."""
    try:
        code = int(str(sic))
    except ValueError:
        return industries()["other"]
    for name, ranges in industries()["industries"].items():
        if any(lo <= code <= hi for lo, hi in ranges):
            return name
    return industries()["other"]
