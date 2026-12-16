"""Point-in-time panel of a study (config/studies/<id>.json) from companyfacts.zip.

companyfacts.zip keeps the facts of every company that ever filed in XBRL, also those acquired, merged or
bankrupt, so a panel built from it has no survivorship bias. Three passes:

1. scan: name, public float (dei:EntityPublicFloat) and largest annual revenue of every company (cached);
   the SIC codes the panel needs are fetched once into data/sec_edgar/sic_codes.json.
2. extract (worker processes): every company at every cohort date with the single extraction of FAST
   (src/financials, only facts filed up to the date). All companies with revenue give a light row (sector
   aggregates); the companies of the universe (hygiene and size of the study) also give the candidate
   variables at t0 and the outcomes at t0 + each horizon.
3. sector variables and base rates over the whole panel of each cohort.

Output: data/studies/<id>/panel.parquet (+ light.parquet).
"""
import bisect
import json
import logging
import math
import zipfile
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from src.paths import config_dir
from src.screening.config.settings import settings

logger = logging.getLogger(__name__)

CONFIG_DIR = config_dir() / "studies"


def load_config(study: str) -> Dict[str, Any]:
    p = Path(study)
    if not p.is_file():
        p = CONFIG_DIR / f"{study.replace('-', '_')}.json"
    return json.loads(p.read_text(encoding="utf-8"))


def out_dir(cfg: Dict[str, Any]) -> Path:
    d = settings.DATA_DIR / "studies" / cfg["study_id"].lower()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _add_years(d: str, years: int) -> str:
    y, m, dd = (int(x) for x in d[:10].split("-"))
    return date(y + years, m, min(dd, 28) if m == 2 else dd).isoformat()


def _days(a: str, b: str) -> int:
    return (date.fromisoformat(b[:10]) - date.fromisoformat(a[:10])).days


# ---------------------------------------------------------------------------
# Pass 1: scan
# ---------------------------------------------------------------------------

_W: Dict[str, Any] = {}


def _init(zip_path: str) -> None:
    _W.clear()
    _W["zip"] = zipfile.ZipFile(zip_path)


def _scan_chunk(names: List[str]) -> List[Dict[str, Any]]:
    from src.financials.config import load_config as fin_config

    rev_tags = list(fin_config().concepts["revenue"].tags.get("us-gaap", []))
    out = []
    for n in names:
        try:
            d = json.loads(_W["zip"].read(n))
        except (KeyError, ValueError):
            continue
        facts = d.get("facts", {})
        gaap = facts.get("us-gaap", {})
        max_rev = 0.0
        for t in rev_tags:
            for f in gaap.get(t, {}).get("units", {}).get("USD", []):
                if f.get("form") in ("10-K", "10-K/A") and f.get("start") and _days(f["start"], f["end"]) > 300:
                    max_rev = max(max_rev, float(f["val"]))
        floats = [(f["end"], f.get("filed", ""), float(f["val"]))
                  for f in facts.get("dei", {}).get("EntityPublicFloat", {}).get("units", {}).get("USD", [])
                  if f.get("end") and f.get("val")]
        out.append({"cik": n[3:13], "name": d.get("entityName") or "", "us_gaap": bool(gaap),
                    "max_revenue": max_rev, "floats": json.dumps(sorted(floats))})
    return out


def scan(cfg: Dict[str, Any]) -> pd.DataFrame:
    from src.screening.parallel import chunked, parallel_map

    zp = settings.FACTS_ZIP_PATH
    fname = f"scan_{zp.stat().st_size}.parquet"
    for cand in [out_dir(cfg) / fname, settings.CACHE_DIR / "study" / fname,
                 *sorted((settings.DATA_DIR / "studies").glob(f"*/{fname}"))]:
        if cand.is_file():
            return pd.read_parquet(cand)
    path = settings.CACHE_DIR / "study" / fname
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zp) as z:
        names = [i.filename for i in z.infolist() if i.filename.startswith("CIK")]
    logger.info(f"Scanning {len(names)} companies of {zp.name} (name, public float, revenue)...")
    rows: List[Dict[str, Any]] = []
    for res in parallel_map(_scan_chunk, chunked(names, max_chunk=200), initializer=_init, initargs=(str(zp),)):
        rows.extend(res)
    df = pd.DataFrame(rows)
    df.to_parquet(path, index=False)
    return df


def float_at(floats: List[Tuple[str, str, float]], t0: str, max_age_days: int) -> Optional[Tuple[str, float]]:
    """(measurement date, public float) of the latest cover filed up to t0 and measured at most max_age_days before."""
    ok = [(end, val) for end, filed, val in floats if filed and filed <= t0 and 0 <= _days(end, t0) <= max_age_days]
    return max(ok) if ok else None


# ---------------------------------------------------------------------------
# Market level (size threshold deflated by the SPY price, without dividends)
# ---------------------------------------------------------------------------

def spy_close(until: str) -> pd.Series:
    """Daily SPY close (split-adjusted, no dividends) from 2009, cached in data/cache/study/spy_close.csv."""
    p = settings.CACHE_DIR / "study" / "spy_close.csv"
    if p.is_file():
        s = pd.read_csv(p, index_col=0, parse_dates=True).iloc[:, 0]
        if s.index.max().date().isoformat() >= until:
            return s
    import yfinance as yf

    raw = yf.download("SPY", start="2009-01-01", auto_adjust=False, progress=False)["Close"]
    s = raw.iloc[:, 0] if isinstance(raw, pd.DataFrame) else raw
    s = s.dropna()
    p.parent.mkdir(parents=True, exist_ok=True)
    s.rename("spy_close").to_csv(p)
    return s


def size_threshold(spy: pd.Series, on: str, cfg_pop: Dict[str, Any]) -> float:
    def level(d: str) -> float:
        return float(spy.loc[:d].iloc[-1])
    return cfg_pop["min_market_cap_usd"] * level(on) / level(cfg_pop["reference_date"])


def _scale_fn(spy: pd.Series, reference_date: str):
    """Fast SPY level(d) / level(reference_date) using bisect over sorted ISO date strings."""
    dates = spy.index.strftime("%Y-%m-%d").tolist()
    vals = spy.values.tolist()
    ref_i = max(0, bisect.bisect_right(dates, reference_date) - 1)
    ref_val = float(vals[ref_i])

    def scale(d: str) -> float:
        i = max(0, bisect.bisect_right(dates, d[:10]) - 1)
        return float(vals[i]) / ref_val

    return scale


# ---------------------------------------------------------------------------
# Pass 2: extraction (worker side)
# ---------------------------------------------------------------------------

def _load(cik: str) -> Optional[Dict[str, Any]]:
    from src.fetch.sec_xbrl import company_path, merge

    try:
        data = json.loads(_W["zip"].read(f"CIK{cik}.json"))
    except (KeyError, ValueError):
        return None
    supp = company_path(cik)
    return merge(data, json.loads(supp.read_text(encoding="utf-8"))) if supp.is_file() else data


def _company(data: Dict[str, Any], cik: str, cutoff: str, memo: Dict[str, Any]):
    from src.financials.catalog import Company
    from src.financials.facts import extract

    if cutoff not in memo:
        memo[cutoff] = Company(extract(data, cutoff, cik), {}, "", cutoff)
    return memo[cutoff]


def _active(c, cutoff: str, max_days: int) -> bool:
    end = c.facts.latest_period_end
    return bool(end) and _days(end, cutoff) <= max_days


def _roic_recent(c) -> Optional[float]:
    """ROIC of the last two fiscal years (loss years included: catalog roic_with_losses_annual)."""
    v = c.get("roic_with_losses_annual")
    vals = [x for _, _, x in v.value[:2] if x is not None] if v.ok else []
    return sum(vals) / len(vals) if vals else None


def _revenue_and_date(c) -> Tuple[Optional[float], Optional[str]]:
    from src.study.variables import revenue_now

    v = c.get("revenue_ttm")
    if v.ok and v.value > 0:
        return v.value, v.as_of
    r = revenue_now(c)
    fys = c.fiscal_years(1)
    return (r, fys[0][2]) if (r and fys) else (None, None)


def _op_margin(c) -> Optional[float]:
    v = c.value("operating_margin_ttm")
    if v is not None:
        return float(v)
    s = c.get("operating_margin_annual")
    vals = [x for _, _, x in s.value if x is not None] if s.ok else []
    return float(vals[0]) if vals else None


def _last_healthy(c) -> Optional[bool]:
    """Best-effort check of whether a company that stopped filing was profitable with manageable debt
    at its final fiscal year (proxy for healthy M&A exit vs distress/delisting)."""
    oi_v = c.get("operating_income_annual")
    ois = [x for _, _, x in oi_v.value if x is not None] if oi_v.ok else []
    if not ois:
        return None
    if ois[0] <= 0:
        return False
    nd_v = c.get("net_debt_annual")
    nds = [x for _, _, x in nd_v.value if x is not None] if nd_v.ok else []
    if nds and nds[0] > 3.0 * ois[0]:
        return False
    return True


def _outcome(data, cik, c0, t0: str, years: int, cfg: Dict[str, Any], memo) -> Dict[str, Any]:
    cut = _add_years(t0, years)
    key = f"h{years}"
    if cut > _W["data_end"]:
        return {}
    c = _company(data, cik, cut, memo)
    alive = _active(c, cut, cfg["population"]["active_max_days"])
    out: Dict[str, Any] = {f"{key}_alive": alive}
    if not alive:
        out[f"{key}_gone_profitable"] = _last_healthy(c)
        return out
    r0, d0 = _revenue_and_date(c0)
    r1, d1 = _revenue_and_date(c)
    if r0 and r1 and d0 and d1 and _days(d0, d1) > 300:
        out[f"{key}_rev_cagr"] = (r1 / r0) ** (365.25 / _days(d0, d1)) - 1.0
    roic0, roic1 = _roic_recent(c0), _roic_recent(c)
    out[f"{key}_roic_end"] = roic1
    if roic0 is not None and roic1 is not None:
        out[f"{key}_roic_change"] = roic1 - roic0
    om0, om1 = _op_margin(c0), _op_margin(c)
    out[f"{key}_op_margin_end"] = om1
    if om0 is not None and om1 is not None:
        out[f"{key}_op_margin_change"] = om1 - om0
    oi0, oi1 = c0.value("operating_income_ttm"), c.value("operating_income_ttm")
    if oi0 and oi1 and oi0 > 0 and oi1 > 0 and d0 and d1:
        out[f"{key}_oi_cagr"] = (oi1 / oi0) ** (365.25 / max(_days(d0, d1), 300)) - 1.0
    s0, s1 = c0.value("diluted_shares_ttm"), c.value("diluted_shares_ttm")
    if s0 and s1 and s0 > 0 and s1 > 0 and d0 and d1:
        from src.financials import splits as fin_splits

        sf = 1.0
        for ev in fin_splits.sec_events(cik, cut):
            if str(ev.get("effective_date") or "")[:10] > t0[:10]:
                ratio = float(ev.get("ratio", 1.0))
                if ratio > 0:
                    sf *= ratio
        s0_adj = s0 * sf
        span_yrs = max(_days(d0, d1), 300) / 365.25
        out[f"{key}_shares_cagr"] = (s1 / s0_adj) ** (1.0 / span_yrs) - 1.0
        if r0 and r1:
            out[f"{key}_rev_per_share_cagr"] = ((r1 / s1) / (r0 / s0_adj)) ** (1.0 / span_yrs) - 1.0
    return out


def _variables(c, cfg: Dict[str, Any]) -> Dict[str, Any]:
    from src.scoring.inputs import compute
    from src.study.variables import VARIABLES

    out: Dict[str, Any] = {}
    for vid, v in cfg["variables"]["items"].items():
        if "spec" in v:
            val = compute(c, v["spec"], cfg["recency"])[0]
        elif "study" in v:
            val = VARIABLES[v["study"]](c, cfg["recency"])
        else:
            continue          # sector variables: pass 3
        out[vid] = float(val) if isinstance(val, (int, float)) and math.isfinite(val) else None
    return out


def _extract_one(t: Dict[str, Any], cfg: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    from src.screening.sectors import profile_of

    data = _load(t["cik"])
    if data is None:
        return [], []
    pop = cfg["population"]
    memo: Dict[str, Any] = {}
    light, full = [], []
    for t0 in cfg["cohorts"]["dates"]:
        c = _company(data, t["cik"], t0, memo)
        if not _active(c, t0, pop["active_max_days"]):
            continue
        rev, _ = _revenue_and_date(c)
        if not rev:
            continue
        g3 = c.value("revenue_cagr_3y_or_annual")
        light.append({"cik": t["cik"], "t0": t0, "revenue": rev, "rev_cagr_3y": g3})
        size = t["eligible"].get(t0)
        if size is None or c.facts.is_foreign or c.facts.standard != "us-gaap":
            continue
        min_rev = pop.get("min_revenue_usd", 0.0)
        if min_rev and rev < min_rev:
            continue
        profile = profile_of(t["sic"], c.value("revenue_ttm"), t["name"], c)
        if profile in pop["exclude_profiles"]:
            continue
        deflated = size[2] if len(size) > 2 else size[0]
        row = {"cik": t["cik"], "t0": t0, "name": t["name"], "sic": t["sic"], "profile": profile,
               "public_float": size[0], "size_threshold": size[1], "deflated_float": deflated,
               "log_public_float": math.log10(deflated) if deflated > 0 else None, "revenue": rev}
        px = t.get("prices", {}).get(t0)
        if px:                                    # market data of the date: price yields and implied return
            from src.financials.catalog import Company
            c = Company(c.facts, {"price": px[1], "price_effective_at": px[0], "classes_included": [t["ticker"]]},
                        t["ticker"], t0)
            row["market_cap"], row["enterprise_value"] = c.value("market_cap"), c.value("enterprise_value")
        row.update(_variables(c, cfg))
        for h in cfg["cohorts"]["horizons_years"]:
            row.update(_outcome(data, t["cik"], memo[t0], t0, h, cfg, memo))
        full.append(row)
    return light, full


def _extract_chunk(args) -> List[Tuple[List, List]]:
    chunk, cfg, data_end = args
    _W["data_end"] = data_end
    out = []
    for t in chunk:
        try:
            out.append(_extract_one(t, cfg))
        except Exception as e:      # a broken company is logged and left out
            logging.getLogger(__name__).warning(f"CIK {t['cik']}: {type(e).__name__}: {e}")
            out.append(([], []))
    return out


# ---------------------------------------------------------------------------
# Pass 3: sector variables and base rates
# ---------------------------------------------------------------------------

def add_sector_variables(full: pd.DataFrame, light: pd.DataFrame, cfg: Dict[str, Any]) -> pd.DataFrame:
    """sector_growth_3y (same-company revenue growth of the FF48 sector), sector_share and growth_vs_sector."""
    lt = light.dropna(subset=["ff48"])
    lt = lt[lt["ff48"] != ""]
    rows = []
    for (t0, ff), g in lt.groupby(["t0", "ff48"]):
        both = g.dropna(subset=["rev_cagr_3y"])
        both = both[both["rev_cagr_3y"] > -0.99]
        past = (both["revenue"] / (1.0 + both["rev_cagr_3y"]) ** 3).sum()
        growth = (both["revenue"].sum() / past) ** (1 / 3) - 1.0 if (len(both) >= 5 and past > 0) else None
        rows.append({"t0": t0, "ff48": ff, "sector_revenue": g["revenue"].sum(), "sector_growth_3y": growth,
                     "sector_companies": len(g)})
    sec = pd.DataFrame(rows)
    out = full.merge(sec, on=["t0", "ff48"], how="left")
    out["sector_share"] = out["revenue"] / out["sector_revenue"]
    out["growth_vs_sector"] = out["rev_cagr_3y"] - out["sector_growth_3y"]
    return out.drop(columns=["sector_revenue"])


def add_analog_base_rate(df: pd.DataFrame, cfg: Dict[str, Any]) -> pd.DataFrame:
    """Median later growth of earlier observations whose outcome was known at t0 (see config 'analog')."""
    a = cfg["analog"]
    h = a["horizon_years"]
    col = f"h{h}_rev_cagr"
    known = df.dropna(subset=[col, "rev_cagr_3y"])[["t0", "ff48", "ff12", "rev_cagr_3y", col]].copy()
    known["known_at"] = known["t0"].map(lambda d: _add_years(d, h))
    vals = []
    for r in df.itertuples(index=False):
        g0 = getattr(r, "rev_cagr_3y")
        if g0 is None or (isinstance(g0, float) and math.isnan(g0)):
            vals.append(None)
            continue
        pool = known[(known["known_at"] <= r.t0) & ((known["rev_cagr_3y"] - g0).abs() <= a["growth_band"])]
        same = pool[pool["ff48"] == r.ff48]
        if len(same) < a["min_analogs"]:
            same = pool[pool["ff12"] == r.ff12]
        vals.append(float(same[col].median()) if len(same) >= a["min_analogs"] else None)
    df = df.copy()
    df["analog_base_rate"] = vals
    return df


def add_returns(df: pd.DataFrame, px, cfg: Dict[str, Any]) -> pd.DataFrame:
    """Annualized total return of the share and of SPY (plus optional secondary benchmark e.g. IWM),
    and the difference, at each return horizon (only companies with a price history: they still trade today)."""
    from src.study.prices import BENCHMARK, total_return

    last = px.last_date()
    sec = cfg["returns"].get("secondary_benchmark")
    df = df.copy()
    for h in cfg["returns"]["horizons_years"]:
        r, ex, ex_sec = [], [], []
        for row in df.itertuples(index=False):
            end = _add_years(row.t0, h)
            tr = total_return(px, row.ticker, row.t0, end) if (row.ticker and end <= last) else None
            spy = total_return(px, BENCHMARK, row.t0, end) if end <= last else None
            if tr is None or spy is None or tr <= -1:
                r.append(None)
                ex.append(None)
                ex_sec.append(None)
                continue
            a, b = (1 + tr) ** (1 / h) - 1, (1 + spy) ** (1 / h) - 1
            r.append(a)
            ex.append(a - b)
            if sec:
                sb = total_return(px, sec, row.t0, end)
                ex_sec.append(a - ((1 + sb) ** (1 / h) - 1) if (sb is not None and sb > -1) else None)
        df[f"ret_{h}y"], df[f"excess_{h}y"] = r, ex
        if sec:
            df[f"excess_{sec.lower()}_{h}y"] = ex_sec
    return df


def price_history(cfg: Dict[str, Any], tickers):
    from src.study import prices

    sec = cfg.get("returns", {}).get("secondary_benchmark")
    extra = (sec,) if sec else ()
    return prices.load(cfg["study_id"].lower(), tickers, until=cfg["population"]["reference_date"],
                       extra_benchmarks=extra)


def universe_tickers() -> Dict[str, str]:
    """{cik: ticker} of today's universe (companies that still trade)."""
    snaps = sorted((settings.DATA_DIR / "universe").glob("universe_snapshot_*.json"))
    tick: Dict[str, str] = {}
    if snaps:
        for u in json.loads(snaps[-1].read_text(encoding="utf-8")).get("canonical_issuers", []):
            cik, sym = str(u.get("cik", "")).zfill(10), u.get("symbol") or ""
            if sym and cik not in tick:
                tick[cik] = sym
    return tick


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------

def build(cfg: Dict[str, Any], rebuild: bool = False) -> pd.DataFrame:
    """The panel (data/studies/<id>/panel.parquet); the extraction is reused unless rebuild."""
    d = out_dir(cfg)
    panel_path = d / "panel.parquet"
    zp = settings.FACTS_ZIP_PATH
    raw_full, raw_light = d / "raw_universe.parquet", d / "light.parquet"
    if raw_full.is_file() and raw_light.is_file() and not rebuild:
        full, light = pd.read_parquet(raw_full), pd.read_parquet(raw_light)
    else:
        full, light = _extract_all(cfg, zp)
        full.to_parquet(raw_full, index=False)
        light.to_parquet(raw_light, index=False)
    full = add_sector_variables(full, light, cfg)
    full = add_analog_base_rate(full, cfg)
    tick = universe_tickers()
    full["ticker"] = full["cik"].map(lambda c: tick.get(c, ""))
    full = add_returns(full, price_history(cfg, set(full["ticker"])), cfg)
    full.to_parquet(panel_path, index=False)
    (d / "panel_info.json").write_text(json.dumps({
        "study": cfg["study_id"], "version": cfg["version"], "companyfacts": zp.name,
        "companyfacts_date": date.fromtimestamp(zp.stat().st_mtime).isoformat(), "built": date.today().isoformat(),
        "universe_observations": int(len(full)), "light_observations": int(len(light)),
    }, indent=2), encoding="utf-8")
    return full


def _extract_all(cfg: Dict[str, Any], zp: Path) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Pass 2 over every company the panel needs: (universe rows, light rows)."""
    from src.deep.run import ff48_of
    from src.fetch.sec_universe import load_sic_codes, update_sic_codes
    from src.screening.parallel import chunked, parallel_map
    from src.screening.sectors import industry_of

    pop = cfg["population"]
    data_end = date.fromtimestamp(zp.stat().st_mtime).isoformat()
    sc = scan(cfg)
    spy = spy_close(max(pop["reference_date"], cfg["cohorts"]["dates"][-1]))

    # Size of each company at each cohort date (public float vs the deflated min/max thresholds).
    scale = _scale_fn(spy, pop["reference_date"])
    min_cap = pop["min_market_cap_usd"]
    max_cap = pop.get("max_market_cap_usd")
    min_rev = pop.get("min_revenue_usd", 0.0)
    eligible: Dict[str, Dict[str, Tuple[float, float, float]]] = {}
    for r in sc.itertuples(index=False):
        if not r.us_gaap or (min_rev and r.max_revenue < min_rev):
            continue
        floats = [tuple(x) for x in json.loads(r.floats)]
        for t0 in cfg["cohorts"]["dates"]:
            fl = float_at(floats, t0, pop["max_float_age_days"])
            if fl is None:
                continue
            s = scale(fl[0])
            thr = min_cap * s
            deflated = fl[1] / s
            if deflated >= min_cap and (max_cap is None or deflated <= max_cap):
                eligible.setdefault(r.cik, {})[t0] = (fl[1], thr, deflated)
    wanted = sc[(sc["us_gaap"]) & ((sc["max_revenue"] >= pop["scan_min_revenue_usd"]) | sc["cik"].isin(eligible))]
    logger.info(f"Panel: {len(wanted)} companies with revenue >= {pop['scan_min_revenue_usd'] / 1e6:.0f} M$ "
                f"or inside size range; {len(eligible)} reach the size range at some cohort.")
    sic = update_sic_codes(eligible.keys())             # the universe needs its SIC (hygiene)
    sic_known = load_sic_codes() or sic
    from src.study.prices import traded_price

    tick = universe_tickers()
    px = price_history(cfg, {tick[c] for c in eligible if c in tick})

    def prices_of(cik: str) -> Dict[str, Tuple[str, float]]:
        sym = tick.get(cik)
        return {t0: p for t0 in eligible.get(cik, {}) if sym for p in [traded_price(px, sym, t0)] if p}

    tasks = [{"cik": r.cik, "name": r.name, "sic": (sic_known.get(r.cik) or {}).get("sic", ""),
              "eligible": eligible.get(r.cik, {}), "ticker": tick.get(r.cik, ""), "prices": prices_of(r.cik)}
             for r in wanted.itertuples(index=False)]
    light_rows, full_rows = [], []
    done = 0
    for res in parallel_map(_extract_chunk, [(c, cfg, data_end) for c in chunked(tasks, max_chunk=25)],
                            initializer=_init, initargs=(str(zp),)):
        for lt, fl in res:
            light_rows.extend(lt)
            full_rows.extend(fl)
        done += len(res)
        if done % 1000 < len(res):
            logger.info(f"  extracted {done}/{len(tasks)} companies ({len(full_rows)} universe observations)")
    sic_of = {t["cik"]: t["sic"] for t in tasks}
    light = pd.DataFrame(light_rows)
    light["ff48"] = light["cik"].map(lambda c: ff48_of(sic_of.get(c)) if sic_of.get(c) else "")
    full = pd.DataFrame(full_rows)
    full["ff48"] = full["sic"].map(lambda s: ff48_of(s) if s else "")
    full["ff12"] = full["sic"].map(lambda s: industry_of(s) if s else "")
    return full, light
