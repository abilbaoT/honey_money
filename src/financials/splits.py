"""Unified corporate splits registry, reconciliation, and share-series normalizer.

Separates WHAT corporate events occurred (the registry at data/corporate_actions/splits.json,
produced by `federales fetch splits`) from HOW share counts are adjusted (one simple rule):

    A fact filed on date F reflects the share basis active on F.
    To bring it to the basis of `cutoff`, multiply by every SEC split event
    with effective_date in (F, cutoff].

Pre-IPO share periods starting before `ipo_date` (including the partial IPO quarter/year)
are excluded from share series so preferred-share conversions do not look like dilution.
"""
from datetime import date, timedelta
from functools import lru_cache
import json
import math
import os
from pathlib import Path
from statistics import median
from typing import Any, Dict, List, Optional, Sequence, Tuple
import zlib

from src.financials.config import param
from src.screening.config.settings import settings

SEC_EVENT_TYPES = frozenset({"split", "reverse_split", "stock_dividend", "other_class_dividend"})
PORTFOLIO_EVENT_TYPES = frozenset({"split", "reverse_split", "stock_dividend"})
PORTFOLIO_NOTICE_TYPES = frozenset({"other_class_dividend", "spinoff"})

INFERRED_RATIOS = (2.0, 3.0, 4.0, 5.0, 7.0, 10.0, 15.0, 20.0, 25.0, 1.5, 1.25, 0.5, 0.25, 0.2, 0.125, 0.1, 0.05)


def _cfg() -> Dict[str, Any]:
    return param("splits")


def _parse_date(s: Optional[str]) -> Optional[date]:
    if not s or len(s) < 10:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _days(a: str, b: str) -> Optional[int]:
    da, db = _parse_date(a), _parse_date(b)
    return (db - da).days if (da and db) else None


def _abs_days(a: str, b: str) -> int:
    d = _days(a, b)
    return abs(d) if d is not None else 999999


# ---------------------------------------------------------------------------
# Registry persistence & lookup
# ---------------------------------------------------------------------------

def registry_path(path: Optional[Path] = None) -> Path:
    if path is not None:
        return Path(path)
    env = os.getenv("FEDERALES_SPLITS_PATH")
    return Path(env) if env else (settings.DATA_DIR / "corporate_actions" / "splits.json")


@lru_cache(maxsize=4)
def _load_cached(path_str: str, mtime_ns: int, size: int) -> Dict[str, Any]:
    raw = Path(path_str).read_text(encoding="utf-8")
    return json.loads(raw)


def load_registry(path: Optional[Path] = None) -> Dict[str, Any]:
    """Loads the unified splits registry from disk (cached by path, mtime and size)."""
    p = registry_path(path)
    if not p.is_file():
        return {"version": 1, "by_cik": {}}
    st = p.stat()
    return _load_cached(str(p.resolve()), st.st_mtime_ns, st.st_size)


def clear_cache() -> None:
    _load_cached.cache_clear()


def entry_for(cik: str, path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Registry record for one CIK, or None when the registry is missing or does not cover the CIK."""
    if not cik:
        return None
    reg = load_registry(path)
    if not reg.get("by_cik") and not registry_path(path).is_file():
        return None
    cik_z = str(cik).strip().zfill(10)
    by_cik = reg.get("by_cik") or {}
    if cik_z in by_cik:
        return by_cik[cik_z]
    if cik_z in (reg.get("scan_failures") or {}):
        return None   # the scan failed for it: the extraction falls back to the SEC-only discovery
    # Registry exists and scanned companyfacts; an unlisted CIK with no events has an empty record
    if reg.get("scanned_ciks") is not None and cik_z in reg["scanned_ciks"]:
        return {"events": [], "ipo_date": None, "discrepancies": []}
    if reg.get("complete"):
        return {"events": [], "ipo_date": None, "discrepancies": []}
    return None


def entry_crc(cik: str, path: Optional[Path] = None) -> int:
    """Stable CRC32 of a CIK's SEC split/IPO record (0 when the company has no SEC splits or IPO)."""
    rec = entry_for(cik, path)
    if rec is None:
        return 0
    evs = [e for e in rec.get("events", []) if e.get("event_type") in SEC_EVENT_TYPES]
    ipo = rec.get("ipo_date")
    if not evs and not ipo:
        return 0
    payload = json.dumps({"ipo_date": ipo, "events": evs}, sort_keys=True).encode("utf-8")
    return zlib.crc32(payload) & 0xFFFFFFFF


def event_dates(cik: str, path: Optional[Path] = None) -> List[str]:
    """Dates on which a CIK's extracted share counts change (SEC split effective dates and ipo_date),
    so FactsCache invalidates when a cutoff crosses a split or IPO date even without a new filing."""
    rec = entry_for(cik, path)
    if rec is None:
        return []
    dates = [str(e["effective_date"])[:10] for e in rec.get("events", []) if e.get("event_type") in SEC_EVENT_TYPES and e.get("effective_date")]
    if rec.get("ipo_date"):
        dates.append(str(rec["ipo_date"])[:10])
    return sorted(set(dates))


def sec_events(cik: str, cutoff: str = "", path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """SEC share-adjusting events for one CIK effective on or before `cutoff`."""
    rec = entry_for(cik, path)
    if not rec:
        return []
    norm_cut = cutoff[:10] if cutoff and len(cutoff) >= 10 else ""
    out = [
        dict(ev) for ev in (rec.get("events") or [])
        if ev.get("event_type", "split") in SEC_EVENT_TYPES
        and (not norm_cut or str(ev.get("effective_date") or "")[:10] <= norm_cut)
    ]
    out.sort(key=lambda e: str(e.get("effective_date") or ""))
    return out


def portfolio_events(
    cik: str,
    after: str = "",
    up_to: str = "",
    path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Same-class share-multiplying events for portfolio positions in (after, up_to]."""
    rec = entry_for(cik, path)
    if not rec:
        return []
    lo = after[:10] if after else ""
    hi = up_to[:10] if up_to else ""
    out = [
        dict(ev) for ev in (rec.get("events") or [])
        if ev.get("event_type") in PORTFOLIO_EVENT_TYPES
        and (not lo or str(ev.get("effective_date") or "")[:10] > lo)
        and (not hi or str(ev.get("effective_date") or "")[:10] <= hi)
    ]
    out.sort(key=lambda e: str(e.get("effective_date") or ""))
    return out


def portfolio_notices(
    cik: str,
    after: str = "",
    up_to: str = "",
    path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Corporate events that require user action rather than multiplying shares (other-class dividends, spin-offs)."""
    rec = entry_for(cik, path)
    if not rec:
        return []
    lo = after[:10] if after else ""
    hi = up_to[:10] if up_to else ""
    out = [
        dict(ev) for ev in (rec.get("events") or [])
        if ev.get("event_type") in PORTFOLIO_NOTICE_TYPES
        and (not lo or str(ev.get("effective_date") or "")[:10] > lo)
        and (not hi or str(ev.get("effective_date") or "")[:10] <= hi)
    ]
    out.sort(key=lambda e: str(e.get("effective_date") or ""))
    return out


def ipo_date_for(cik: str, cutoff: str = "", path: Optional[Path] = None) -> Optional[str]:
    rec = entry_for(cik, path)
    if not rec or not rec.get("ipo_date"):
        return None
    d = str(rec["ipo_date"])[:10]
    norm_cut = cutoff[:10] if cutoff and len(cutoff) >= 10 else ""
    return d if (not norm_cut or d <= norm_cut) else None


def all_discrepancies(ciks: Optional[Sequence[str]] = None, path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Discrepancies recorded in the registry, optionally filtered to a set of CIKs."""
    reg = load_registry(path)
    want = {str(c).strip().zfill(10) for c in ciks} if ciks is not None else None
    out: List[Dict[str, Any]] = []
    for cik, rec in sorted((reg.get("by_cik") or {}).items()):
        if want is not None and cik not in want:
            continue
        for d in rec.get("discrepancies") or []:
            row = dict(d)
            row.setdefault("cik", cik)
            row.setdefault("ticker", rec.get("ticker", ""))
            out.append(row)
    return out


# ---------------------------------------------------------------------------
# Ratio classification
# ---------------------------------------------------------------------------

def classify_ratio(ratio: float, tol: Optional[float] = None) -> Tuple[str, float]:
    """Classifies a positive ratio != 1 as ('split' | 'reverse_split' | 'stock_dividend' | 'non_exact', clean_ratio)."""
    if not math.isfinite(ratio) or ratio <= 0 or abs(ratio - 1.0) < 1e-4:
        return "non_exact", ratio
    t = _cfg()["exact_ratio_tolerance"] if tol is None else tol
    if ratio < 1.0:
        inv = 1.0 / ratio
        n = round(inv)
        if 2 <= n <= 1000 and abs(inv - n) / inv <= t:
            return "reverse_split", 1.0 / n
        for q in (2, 3, 4, 5, 8, 10):
            p = round(ratio * q)
            if 1 <= p < q and abs((p / q) - ratio) / ratio <= t:
                return "reverse_split", p / q
        return "non_exact", ratio

    # Standard forward splits: N:1 (2..100) or clean small-denominator fractions (3:2, 4:3, 5:4, 5:3, 5:2, 7:4, etc.)
    n = round(ratio)
    if 2 <= n <= 100 and abs(n - ratio) / ratio <= t:
        return "split", float(n)
    for q in (2, 3, 4, 5):
        p = round(ratio * q)
        if p > q and p <= 50 and abs((p / q) - ratio) / ratio <= t:
            clean = p / q
            return ("stock_dividend" if clean <= 1.20 else "split"), clean

    # Integer percentage stock dividends (e.g. 2%, 5%, 10%, 15%)
    pct = (ratio - 1.0) * 100.0
    if 1.0 <= round(pct) <= 25.0 and abs(pct - round(pct)) <= 0.05:
        return "stock_dividend", round(1.0 + round(pct) / 100.0, 4)

    return "non_exact", ratio


def _snap_to_clean_ratio(ratio: float, tol: float = 0.015) -> float:
    """When SEC restatement confirms a ratio close to an exact split/dividend (e.g. 1.249 -> 1.25), returns the clean one."""
    kind, clean = classify_ratio(ratio, tol=tol)
    return clean if kind != "non_exact" else round(ratio, 4)


# ---------------------------------------------------------------------------
# SEC XBRL clustering & comparative restatement evidence
# ---------------------------------------------------------------------------

def _cluster_xbrl_splits(split_facts: List[dict], cutoff: str = "") -> List[Dict[str, Any]]:
    """Clusters raw XBRL StockSplitConversionRatio facts into candidate events (handling inverted tags)."""
    norm_cut = cutoff[:10] if cutoff and len(cutoff) >= 10 else ""
    win = int(_cfg()["xbrl_cluster_window_days"])
    valid: List[dict] = []
    for f in split_facts:
        filed = str(f.get("filed") or "")[:10]
        if norm_cut and filed and filed > norm_cut:
            continue
        end = str(f.get("end") or "")[:10]
        if not end:
            continue
        try:
            v = float(f.get("val"))
        except (TypeError, ValueError):
            continue
        if not (0.001 <= v <= 1000.0) or abs(v - 1.0) < 1e-4:
            continue
        valid.append(f)

    valid.sort(key=lambda x: (str(x.get("end") or "")[:10], str(x.get("filed") or "")[:10]))
    clusters: List[List[dict]] = []
    for f in valid:
        fv = float(f["val"])
        f_end = str(f["end"])[:10]
        placed = False
        for cl in clusters:
            cv = float(cl[0]["val"])
            same = abs(fv / cv - 1.0) <= 0.01 or abs(fv * cv - 1.0) <= 0.01
            if not same:
                continue
            if any(_abs_days(str(item["end"])[:10], f_end) <= win for item in cl):
                cl.append(f)
                placed = True
                break
        if not placed:
            clusters.append([f])

    out: List[Dict[str, Any]] = []
    for cl in clusters:
        # Prefer the value > 1 if both r and 1/r were tagged unless the latest filing says otherwise;
        # later reconciliation with Yahoo/SEC restatements resolves any inversion unambiguously.
        vals = [float(x["val"]) for x in cl]
        latest = max(cl, key=lambda x: (str(x.get("end") or "")[:10], str(x.get("filed") or "")[:10]))
        has_inversion = any(abs(a * b - 1.0) <= 0.01 and abs(a - b) > 0.05 for a in vals for b in vals)
        instant_ends = [str(x["end"])[:10] for x in cl if not x.get("start") or str(x["start"])[:10] == str(x["end"])[:10]]
        eff = max(instant_ends) if instant_ends else max(str(x["end"])[:10] for x in cl)
        filed_dates = [str(x["filed"])[:10] for x in cl if x.get("filed")]
        out.append({
            "effective_date": eff,
            "ratio": float(latest["val"]),
            "all_ratios": sorted({round(v, 6) for v in vals}),
            "has_inversion": has_inversion,
            "first_filed_date": min(filed_dates) if filed_dates else eff,
        })
    out.sort(key=lambda e: e["effective_date"])
    return out


def _sec_restatement_evidence(
    ev_date: str,
    share_facts: List[dict],
    prev_date: str = "",
    next_date: str = "",
    cutoff: str = "",
) -> Dict[str, Any]:
    """Measures actual SEC share-count restatements across `ev_date` (between prev_date and next_date)."""
    norm_cut = cutoff[:10] if cutoff and len(cutoff) >= 10 else ""
    by_period: Dict[Tuple[Optional[str], str], List[Tuple[str, float]]] = {}
    pre_filings: List[str] = []
    post_filings: List[str] = []
    latest_by_filing: Dict[str, Tuple[str, int, float]] = {}

    for sf in share_facts:
        end = str(sf.get("end") or "")[:10]
        filed = str(sf.get("filed") or "")[:10]
        start = str(sf.get("start") or "")[:10] if sf.get("start") else None
        if not end or not filed or (norm_cut and filed > norm_cut):
            continue
        if prev_date and filed < prev_date:
            continue
        if next_date and filed >= next_date:
            continue
        try:
            v = float(sf.get("shares_raw", sf.get("val")))
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(v) and v > 0):
            continue
        if filed < ev_date:
            pre_filings.append(filed)
        else:
            post_filings.append(filed)
        by_period.setdefault((start, end), []).append((filed, v))
        if start:
            dur = _days(start, end) or 0
            if 70 <= dur <= 400:
                prev = latest_by_filing.get(filed)
                if prev is None or end > prev[0] or (end == prev[0] and dur < prev[1]):
                    latest_by_filing[filed] = (end, dur, v)

    restated_ratios: List[float] = []
    for (_, end), obs in by_period.items():
        if end > ev_date:
            continue
        before = [v for fd, v in obs if fd < ev_date]
        after = [v for fd, v in obs if fd >= ev_date]
        if before and after:
            # Take latest before and earliest after to minimize unrelated noise
            b_val = sorted((fd, v) for fd, v in obs if fd < ev_date)[-1][1]
            a_val = sorted((fd, v) for fd, v in obs if fd >= ev_date)[0][1]
            if b_val > 0 and a_val > 0:
                r_obs = a_val / b_val
                if 0.002 <= r_obs <= 500.0:
                    restated_ratios.append(r_obs)

    consecutive_ratio: Optional[float] = None
    if not restated_ratios and pre_filings and post_filings:
        before_fs = sorted(f for f in latest_by_filing if f < ev_date)
        after_fs = sorted(f for f in latest_by_filing if f >= ev_date)
        if before_fs and after_fs:
            fb, fa = before_fs[-1], after_fs[0]
            if _abs_days(fb, fa) <= 420:
                vb, va = latest_by_filing[fb][2], latest_by_filing[fa][2]
                if vb > 0 and va > 0:
                    r_obs = va / vb
                    if 0.002 <= r_obs <= 500.0:
                        consecutive_ratio = r_obs

    return {
        "has_pre_filing": bool(pre_filings),
        "has_post_filing": bool(post_filings),
        "restated_count": len(restated_ratios),
        "restated_ratio": float(median(restated_ratios)) if restated_ratios else None,
        "consecutive_ratio": consecutive_ratio,
    }


def _infer_delisted_splits(
    xbrl_events: List[Dict[str, Any]],
    share_facts: List[dict],
    cutoff: str = "",
) -> List[Dict[str, Any]]:
    """Fallback for delisted companies without Yahoo history (or unregistered synthetic tests):
    uses XBRL tags (validated against SEC restatements) plus comparative restatement inference."""
    norm_cut = cutoff[:10] if cutoff and len(cutoff) >= 10 else ""
    events: List[Dict[str, Any]] = []

    # 1. XBRL events (fixing inverted tags and announcement-date lags when SEC restatements show them)
    for idx, xev in enumerate(xbrl_events):
        eff = xev["effective_date"]
        ratio = float(xev["ratio"])
        prev_d = xbrl_events[idx - 1]["effective_date"] if idx > 0 else ""
        next_d = xbrl_events[idx + 1]["effective_date"] if idx + 1 < len(xbrl_events) else ""
        evid = _sec_restatement_evidence(eff, share_facts, prev_date=prev_d, next_date=next_d, cutoff=norm_cut)
        sec_r = evid["restated_ratio"] or evid["consecutive_ratio"]
        # Drop repeated disclosures of an earlier split with the same ratio when no basis change occurred
        earlier_same = [e for e in events if abs(e["ratio"] - ratio) / max(ratio, 1e-6) <= 0.01]
        if earlier_same and evid["has_pre_filing"] and evid["has_post_filing"] and sec_r is not None:
            if abs(sec_r - 1.0) <= 0.08:
                continue
        if sec_r is not None and abs(sec_r * ratio - 1.0) <= 0.05 and abs(sec_r / ratio - 1.0) > 0.05:
            ratio = 1.0 / ratio
        kind, clean = classify_ratio(ratio)
        ev_type = kind if kind != "non_exact" else ("reverse_split" if ratio < 1 else "split")
        events.append({
            "effective_date": eff,
            "ratio": clean if kind != "non_exact" else ratio,
            "event_type": ev_type,
            "source": "xbrl_delisted",
            "yahoo_ratio": None,
            "xbrl_ratio": ratio,
            "sec_confirmed": bool(sec_r is not None and abs(sec_r / ratio - 1.0) <= 0.05),
        })

    # 2. Comparative restatements not already covered by an XBRL event
    by_period: Dict[Tuple[Optional[str], str], List[Tuple[str, float]]] = {}
    for sf in share_facts:
        end = str(sf.get("end") or "")[:10]
        filed = str(sf.get("filed") or "")[:10]
        start = str(sf.get("start") or "")[:10] if sf.get("start") else None
        if not end or not filed or (norm_cut and filed > norm_cut):
            continue
        try:
            v = float(sf.get("shares_raw", sf.get("val")))
        except (TypeError, ValueError):
            continue
        if math.isfinite(v) and v > 0:
            by_period.setdefault((start, end), []).append((filed, v))

    jumps: List[Tuple[float, str, str, str]] = []  # (ratio, end, prev_filed, restating_filed)
    for (_, end), obs in by_period.items():
        obs.sort(key=lambda x: x[0])
        for (fa, va), (fb, vb) in zip(obs, obs[1:]):
            if fb <= fa or va <= 0 or vb <= 0:
                continue
            r = next((t for t in INFERRED_RATIOS if abs((vb / va) / t - 1.0) <= 0.03), None)
            if r is not None:
                jumps.append((r, end, fa, fb))

    clusters: List[List[Tuple[float, str, str, str]]] = []
    for j in sorted(jumps, key=lambda x: x[3]):
        for cl in clusters:
            if cl[0][0] == j[0] and _abs_days(cl[0][3], j[3]) <= 200:
                cl.append(j)
                break
        else:
            clusters.append([j])

    for cl in clusters:
        if len(cl) < 2:
            continue
        r = cl[0][0]
        first_new = min(j[3] for j in cl)
        last_old = max(j[2] for j in cl if j[2] < first_new) if any(j[2] < first_new for j in cl) else first_new
        eff_dt = _parse_date(last_old)
        eff = (eff_dt + timedelta(days=1)).isoformat() if eff_dt else first_new
        near = [e for e in events if _abs_days(e["effective_date"], eff) <= 400]
        if near:
            # Correct announcement-date lag on an XBRL tag when SEC filings prove the basis changed later
            for e in near:
                lag = _days(e["effective_date"], eff)
                if lag is not None and 0 < lag <= 120 and abs(e["ratio"] / r - 1.0) <= 0.03:
                    e["effective_date"] = eff
            continue
        kind, clean = classify_ratio(r)
        events.append({
            "effective_date": eff,
            "ratio": clean if kind != "non_exact" else r,
            "event_type": kind if kind != "non_exact" else ("reverse_split" if r < 1 else "split"),
            "source": "sec_restatement_delisted",
            "yahoo_ratio": None,
            "xbrl_ratio": None,
            "sec_confirmed": True,
        })

    events.sort(key=lambda e: e["effective_date"])
    return events


# ---------------------------------------------------------------------------
# IPO detection & reconciliation (Yahoo + XBRL + SEC restatements)
# ---------------------------------------------------------------------------

def detect_ipo_date(
    yahoo_first_trade: Optional[str],
    earliest_sec_filing: Optional[str],
    share_facts: List[dict],
    sec_split_events: List[Dict[str, Any]],
) -> Optional[str]:
    """Determines whether a company had an IPO whose pre-listing share counts should be excluded.

    Spin-offs whose carve-out share counts already match post-listing shares (within +/-15%)
    return None so their pre-spin-off per-share history is preserved.
    """
    cfg = _cfg()
    win_start = _parse_date(cfg["price_window_start"])
    min_jump = float(cfg["ipo_min_jump_ratio"])

    if yahoo_first_trade:
        ft = _parse_date(yahoo_first_trade)
        if not ft or not win_start:
            return None
        if (ft - win_start).days <= int(cfg["ipo_window_margin_days"]):
            return None  # already public before our price window
        if earliest_sec_filing:
            esf = _parse_date(earliest_sec_filing)
            if esf and (ft - esf).days > int(cfg["ipo_prior_filing_grace_days"]):
                return None  # already an SEC periodic filer long before Yahoo's first bar

        # Verify share series actually jumps across the listing date (IPO preferred conversion, not flat spin-off carve-out)
        pre_vals: List[float] = []
        post_vals: List[float] = []
        ft_str = ft.isoformat()
        horizon = (ft + timedelta(days=730)).isoformat()
        for sf in share_facts:
            start = str(sf.get("start") or "")[:10]
            end = str(sf.get("end") or "")[:10]
            filed = str(sf.get("filed") or "")[:10]
            if not start or not end:
                continue
            try:
                v = float(sf.get("shares_raw", sf.get("val")))
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(v) and v > 0):
                continue
            # Bring onto a common basis using confirmed splits after `filed`
            fac = 1.0
            for ev in sec_split_events:
                if ev["effective_date"] > filed:
                    fac *= float(ev["ratio"])
            adj_v = v * fac
            if start < ft_str:
                pre_vals.append(adj_v)
            elif ft_str <= start <= horizon:
                post_vals.append(adj_v)

        if not pre_vals:
            return None  # nothing pre-IPO to exclude
        if not post_vals:
            return ft_str
        ratio = median(post_vals) / median(pre_vals)
        if ratio >= min_jump or ratio <= 1.0 / min_jump:
            return ft_str
        return None

    # Delisted company without Yahoo history
    if earliest_sec_filing and earliest_sec_filing >= cfg["delisted_ipo_min_date"]:
        esf = _parse_date(earliest_sec_filing)
        if not esf:
            return None
        approx_ipo = (esf - timedelta(days=45)).isoformat()
        horizon = (esf + timedelta(days=730)).isoformat()
        pre_vals, post_vals = [], []
        for sf in share_facts:
            start = str(sf.get("start") or "")[:10]
            filed = str(sf.get("filed") or "")[:10]
            if not start:
                continue
            try:
                v = float(sf.get("shares_raw", sf.get("val")))
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(v) and v > 0):
                continue
            fac = 1.0
            for ev in sec_split_events:
                if ev["effective_date"] > filed:
                    fac *= float(ev["ratio"])
            adj_v = v * fac
            if start < approx_ipo:
                pre_vals.append(adj_v)
            elif approx_ipo <= start <= horizon:
                post_vals.append(adj_v)
        if pre_vals and post_vals:
            ratio = median(post_vals) / median(pre_vals)
            if ratio >= 1.5 or ratio <= 1.0 / 1.5:
                return approx_ipo
    return None


def detect_residual_jumps(
    share_facts: List[dict],
    sec_split_events: List[Dict[str, Any]],
    ipo_date: Optional[str] = None,
    cutoff: str = "",
) -> List[Dict[str, Any]]:
    """Checks whether normalized share facts still contain unexplained restatement or annual jumps."""
    if not share_facts:
        return []
    copies = [dict(f) for f in share_facts]
    normalized = normalize_share_facts(copies, sec_split_events, data_cutoff=cutoff, ipo_date=ipo_date)
    if not normalized:
        return []

    discrepancies: List[Dict[str, Any]] = []
    # 1. Residual comparative restatement jumps across filings of the exact same tag & period
    by_period: Dict[Tuple[str, Optional[str], str], List[Tuple[str, float]]] = {}
    for f in normalized:
        tag = str(f.get("source_tag") or "")
        start = str(f.get("start") or "")[:10] if f.get("start") else None
        end = str(f.get("end") or "")[:10]
        filed = str(f.get("filed") or "")[:10]
        val = float(f.get("shares_adjusted") or 0.0)
        if start and end and filed and val > 0:
            by_period.setdefault((tag, start, end), []).append((filed, val))

    restatement_hits: List[Tuple[str, float]] = []
    for (_, _, end), obs in by_period.items():
        if len(obs) < 2:
            continue
        obs.sort(key=lambda x: x[0])
        v0, v1 = obs[0][1], obs[-1][1]
        if v0 > 0 and v1 > 0:
            r = v1 / v0
            # Exclude x1000 / x1e6 scale tagging errors (handled by plausibility checks)
            if not (0.002 <= r <= 500.0):
                continue
            if r >= 1.25 or r <= 0.80:
                restatement_hits.append((obs[-1][0], round(r, 3)))
    if len(restatement_hits) >= 2:
        restatement_hits.sort()
        discrepancies.append({
            "kind": "residual_restatement_jump",
            "date": restatement_hits[-1][0],
            "ratio": restatement_hits[-1][1],
            "detail": f"{len(restatement_hits)} periods still restate by x{restatement_hits[-1][1]:.3f} after normalization",
        })

    return discrepancies


def reconcile_company_events(
    cik: str,
    ticker: str,
    yahoo_splits: Optional[List[Tuple[str, float]]],
    yahoo_first_trade: Optional[str],
    sibling_first_trades: Optional[List[str]],
    xbrl_split_facts: List[dict],
    share_facts: List[dict],
    earliest_sec_filing: Optional[str] = None,
    cutoff: str = "",
) -> Dict[str, Any]:
    """Reconciles Yahoo splits, XBRL conversion ratio tags, and SEC share restatements for one CIK.

    yahoo_splits is None when the company has no Yahoo market history (delisted); an empty list []
    means Yahoo has price history with zero split events.
    """
    cfg = _cfg()
    xbrl_win = int(cfg["xbrl_match_window_days"])
    sib_win = int(cfg["sibling_class_window_days"])
    rtol = float(cfg["ratio_match_tolerance"])
    dtol = float(cfg["discrepancy_ratio_tolerance"])

    xbrl_events = _cluster_xbrl_splits(xbrl_split_facts, cutoff=cutoff)
    discrepancies: List[Dict[str, Any]] = []
    events: List[Dict[str, Any]] = []

    if yahoo_splits is None:
        # Delisted company (no Yahoo history): XBRL + comparative restatements fallback
        events = _infer_delisted_splits(xbrl_events, share_facts, cutoff=cutoff)
        sec_only = [e for e in events if e["event_type"] in SEC_EVENT_TYPES]
        ipo_date = detect_ipo_date(None, earliest_sec_filing, share_facts, sec_only)
        discrepancies += detect_residual_jumps(share_facts, sec_only, ipo_date=ipo_date, cutoff=cutoff)
        return {"ticker": ticker, "ipo_date": ipo_date, "events": events, "discrepancies": discrepancies}

    # Listed company with Yahoo history: Yahoo drives ex-dates, filtered/confirmed by SEC/XBRL
    y_sorted = sorted(
        [(str(d)[:10], float(r)) for d, r in yahoo_splits if d and r and math.isfinite(float(r)) and float(r) > 0 and abs(float(r) - 1.0) >= 1e-4],
        key=lambda x: x[0],
    )
    matched_xbrl: set = set()
    sib_dates = [str(d)[:10] for d in (sibling_first_trades or []) if d]

    for idx, (y_date, y_ratio) in enumerate(y_sorted):
        prev_d = y_sorted[idx - 1][0] if idx > 0 else ""
        next_d = y_sorted[idx + 1][0] if idx + 1 < len(y_sorted) else ""
        ratio_kind, clean_y = classify_ratio(y_ratio)

        # Match nearest XBRL event within xbrl_win days
        x_match_idx: Optional[int] = None
        best_gap = xbrl_win + 1
        for xi, xev in enumerate(xbrl_events):
            if xi in matched_xbrl:
                continue
            gap = _abs_days(xev["effective_date"], y_date)
            if gap <= xbrl_win and gap < best_gap:
                best_gap = gap
                x_match_idx = xi
        xev = xbrl_events[x_match_idx] if x_match_idx is not None else None
        if x_match_idx is not None:
            matched_xbrl.add(x_match_idx)

        evid = _sec_restatement_evidence(y_date, share_facts, prev_date=prev_d, next_date=next_d, cutoff=cutoff)
        sec_r = evid["restated_ratio"] if evid["restated_ratio"] is not None else evid["consecutive_ratio"]
        sec_confirms_y = bool(
            sec_r is not None
            and abs(sec_r / y_ratio - 1.0) <= rtol
            and abs(sec_r - 1.0) >= 0.04
            and (sec_r - 1.0) * (y_ratio - 1.0) > 0
            and abs(sec_r - y_ratio) < abs(sec_r - 1.0)
        )
        sec_flat = bool(
            evid["has_pre_filing"] and evid["has_post_filing"]
            and sec_r is not None and abs(sec_r - 1.0) <= 0.08
        )
        sibling_launched = any(_abs_days(sd, y_date) <= sib_win for sd in sib_dates)

        # Check XBRL relationship
        x_ratio: Optional[float] = None
        x_matches_y = False
        x_inverted = False
        if xev is not None:
            x_ratio = float(xev["ratio"])
            if abs(x_ratio / y_ratio - 1.0) <= rtol:
                x_matches_y = True
            elif abs(x_ratio * y_ratio - 1.0) <= rtol:
                x_inverted = True
                discrepancies.append({
                    "kind": "xbrl_inverted_ratio",
                    "date": y_date,
                    "yahoo_ratio": y_ratio,
                    "xbrl_ratio": x_ratio,
                    "detail": f"XBRL tagged inverted ratio {x_ratio} vs Yahoo {y_ratio}; Yahoo ratio kept",
                })
            elif xev.get("has_inversion") and any(abs(v / y_ratio - 1.0) <= rtol for v in xev.get("all_ratios", [])):
                x_ratio = next(v for v in xev["all_ratios"] if abs(v / y_ratio - 1.0) <= rtol)
                x_matches_y = True
            elif abs(x_ratio / y_ratio - 1.0) > dtol:
                discrepancies.append({
                    "kind": "yahoo_xbrl_ratio_mismatch",
                    "date": y_date,
                    "yahoo_ratio": y_ratio,
                    "xbrl_ratio": x_ratio,
                    "detail": f"Yahoo ratio {y_ratio} differs from XBRL {x_ratio} (SEC observed: {sec_r})",
                })

        # Case A: non-exact Yahoo ratio (spin-off factor OR other-class stock dividend)
        if ratio_kind == "non_exact":
            if x_matches_y or sec_confirms_y:
                # Real share-count change with market-priced Yahoo factor (e.g. class C dividend 1.998 -> 2.0)
                if x_matches_y and x_ratio is not None:
                    final_ratio = _snap_to_clean_ratio(x_ratio)
                    src = "yahoo+xbrl"
                else:
                    final_ratio = _snap_to_clean_ratio(sec_r if sec_r is not None else y_ratio)
                    src = "yahoo+sec_restatement"
                ev_type = "other_class_dividend" if (
                    sibling_launched or abs(final_ratio - y_ratio) / final_ratio > 0.0005
                ) else ("reverse_split" if final_ratio < 1.0 else ("stock_dividend" if final_ratio <= 1.20 else "split"))
                events.append({
                    "effective_date": y_date,
                    "ratio": final_ratio,
                    "event_type": ev_type,
                    "source": src,
                    "yahoo_ratio": y_ratio,
                    "xbrl_ratio": x_ratio,
                    "sec_confirmed": True,
                })
            else:
                # Spin-off price adjustment factor (SEC shares did NOT change)
                events.append({
                    "effective_date": y_date,
                    "ratio": y_ratio,
                    "event_type": "spinoff",
                    "source": "yahoo_spinoff_excluded",
                    "yahoo_ratio": y_ratio,
                    "xbrl_ratio": x_ratio,
                    "sec_confirmed": False,
                })
            continue

        # Case B: exact ratio (split, reverse_split, or integer-% stock_dividend)
        final_ratio = clean_y
        if x_matches_y and x_ratio is not None and abs(x_ratio - clean_y) <= 1e-4:
            final_ratio = x_ratio
        elif xev is not None and not x_matches_y and not x_inverted and sec_r is not None:
            # If XBRL and Yahoo disagree and SEC restatement clearly matches XBRL instead of Yahoo
            if abs(sec_r / xev["ratio"] - 1.0) <= rtol and not sec_confirms_y:
                final_ratio = _snap_to_clean_ratio(float(xev["ratio"]))

        if sec_flat and not x_matches_y:
            # Both pre- and post-split SEC filings exist and shares did NOT restate at all!
            if ratio_kind == "stock_dividend":
                events.append({
                    "effective_date": y_date,
                    "ratio": y_ratio,
                    "event_type": "spinoff",
                    "source": "yahoo_unconfirmed_small_excluded",
                    "yahoo_ratio": y_ratio,
                    "xbrl_ratio": x_ratio,
                    "sec_confirmed": False,
                })
                discrepancies.append({
                    "kind": "yahoo_unconfirmed_by_sec",
                    "date": y_date,
                    "yahoo_ratio": y_ratio,
                    "xbrl_ratio": x_ratio,
                    "detail": f"Small Yahoo factor {y_ratio} had no SEC share restatement (observed {sec_r:.3f}); treated as spin-off",
                })
            else:
                discrepancies.append({
                    "kind": "yahoo_split_not_restated_in_sec",
                    "date": y_date,
                    "yahoo_ratio": y_ratio,
                    "xbrl_ratio": x_ratio,
                    "detail": f"Yahoo split {y_ratio} was not reflected in SEC comparative shares (observed {sec_r:.3f}); excluded pending review",
                })
            continue

        if (sibling_launched or abs(final_ratio - y_ratio) / max(final_ratio, 1e-6) > 0.0005) and final_ratio > 1.0:
            ev_type = "other_class_dividend"
        elif final_ratio < 1.0:
            ev_type = "reverse_split"
        elif ratio_kind == "stock_dividend":
            ev_type = "stock_dividend"
        else:
            ev_type = "split"

        if x_matches_y:
            src = "yahoo+xbrl"
            confirmed = True
        elif sec_confirms_y:
            src = "yahoo+sec_restatement"
            confirmed = True
        else:
            src = "yahoo"
            confirmed = False

        events.append({
            "effective_date": y_date,
            "ratio": final_ratio,
            "event_type": ev_type,
            "source": src,
            "yahoo_ratio": y_ratio,
            "xbrl_ratio": x_ratio,
            "sec_confirmed": confirmed,
        })

    # Unmatched XBRL events: include ONLY when SEC comparative restatements actually confirm a share jump
    # and no already-matched Yahoo event explains the same date window.
    for xi, xev in enumerate(xbrl_events):
        if xi in matched_xbrl:
            continue
        x_date = xev["effective_date"]
        x_ratio = float(xev["ratio"])
        if any(_abs_days(e["effective_date"], x_date) <= xbrl_win for e in events):
            continue
        if yahoo_first_trade and x_date < yahoo_first_trade:
            continue  # pre-IPO split (already excluded by IPO cutoff or reflected in IPO filing)
        evid = _sec_restatement_evidence(x_date, share_facts, cutoff=cutoff)
        sec_r = evid["restated_ratio"]
        if sec_r is not None and (abs(sec_r / x_ratio - 1.0) <= rtol or abs(sec_r * x_ratio - 1.0) <= rtol):
            use_ratio = x_ratio if abs(sec_r / x_ratio - 1.0) <= rtol else (1.0 / x_ratio)
            kind, clean = classify_ratio(use_ratio)
            events.append({
                "effective_date": x_date,
                "ratio": clean if kind != "non_exact" else use_ratio,
                "event_type": kind if kind != "non_exact" else ("reverse_split" if use_ratio < 1 else "split"),
                "source": "xbrl+sec_restatement",
                "yahoo_ratio": None,
                "xbrl_ratio": x_ratio,
                "sec_confirmed": True,
            })
            discrepancies.append({
                "kind": "xbrl_missing_in_yahoo",
                "date": x_date,
                "yahoo_ratio": None,
                "xbrl_ratio": use_ratio,
                "detail": f"SEC confirmed XBRL split {use_ratio} on {x_date} missing from Yahoo history",
            })

    events.sort(key=lambda e: e["effective_date"])
    sec_only = [e for e in events if e["event_type"] in SEC_EVENT_TYPES]
    ipo_date = detect_ipo_date(yahoo_first_trade, earliest_sec_filing, share_facts, sec_only)
    discrepancies += detect_residual_jumps(share_facts, sec_only, ipo_date=ipo_date, cutoff=cutoff)
    return {"ticker": ticker, "ipo_date": ipo_date, "events": events, "discrepancies": discrepancies}


# ---------------------------------------------------------------------------
# Extraction entry point & mechanical normalizer
# ---------------------------------------------------------------------------

def resolve_company_splits(
    cik: str,
    split_facts: List[dict],
    share_facts: Optional[List[dict]] = None,
    data_cutoff: str = "",
    path: Optional[Path] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Returns (sec_split_events, ipo_date) for one company at `data_cutoff`.

    Uses the unified registry whenever the CIK is covered; falls back to SEC-only discovery
    only for synthetic/unregistered inputs (e.g. unit tests without a registry file).
    """
    rec = entry_for(cik, path)
    if rec is not None:
        return sec_events(cik, data_cutoff, path), ipo_date_for(cik, data_cutoff, path)
    xbrl_ev = _cluster_xbrl_splits(split_facts or [], cutoff=data_cutoff)
    return _infer_delisted_splits(xbrl_ev, share_facts or [], cutoff=data_cutoff), None


def normalize_share_facts(
    share_facts: List[dict],
    split_events: List[Dict[str, Any]],
    share_basis: str = "DILUTED_WEIGHTED_AVG",
    data_cutoff: str = "",
    ipo_date: Optional[str] = None,
) -> List[dict]:
    """Normalizes share facts to the post-split basis at `data_cutoff`.

    Rule:
    1. Exclude facts with filed > data_cutoff (point-in-time).
    2. If `ipo_date` <= data_cutoff, exclude pre-IPO periods (start < ipo_date for flows,
       end < ipo_date for instants), including the partial IPO quarter/year.
    3. Active splits = SEC split events with effective_date <= data_cutoff.
    4. Each fact filed on F is multiplied by every active split with effective_date > F.
    """
    if not share_facts:
        return []

    norm_cut = data_cutoff[:10] if data_cutoff and len(data_cutoff) >= 10 else ""
    active_ipo = str(ipo_date)[:10] if ipo_date and (not norm_cut or str(ipo_date)[:10] <= norm_cut) else None

    active_splits = [
        ev for ev in (split_events or [])
        if ev.get("event_type", "split") in SEC_EVENT_TYPES
        and (not norm_cut or str(ev.get("effective_date") or "")[:10] <= norm_cut)
        and float(ev.get("ratio", ev.get("split_ratio", 1.0))) > 0
    ]
    active_splits.sort(key=lambda e: str(e.get("effective_date") or ""))

    out: List[dict] = []
    for f in share_facts:
        if f.get("val") is None or not f.get("end"):
            continue
        f_filed = str(f.get("filed") or "")[:10]
        if norm_cut and f_filed and f_filed > norm_cut:
            continue
        f_end = str(f.get("end") or "")[:10]
        f_start = str(f.get("start") or "")[:10] if f.get("start") else None

        if active_ipo:
            if f_start is not None:
                if f_start < active_ipo:
                    continue
            elif f_end < active_ipo:
                continue

        raw_v = float(f.get("shares_raw", f["val"]))
        ref_date = f_filed or f_end
        f_form = str(f.get("form") or "").upper()

        factor = 1.0
        applied: List[Dict[str, Any]] = []
        already_restated = False
        for ev in active_splits:
            ev_eff = str(ev.get("effective_date") or "")[:10]
            ev_ratio = float(ev.get("ratio", ev.get("split_ratio", 1.0)))
            if ev_eff > ref_date:
                factor *= ev_ratio
                applied.append(ev)
            elif f_end <= ev_eff <= ref_date:
                already_restated = True

        if applied:
            status = "ADJUSTED_BY_SPLIT_FACTOR"
        elif already_restated:
            status = "ALREADY_RESTATED_IN_FILING"
        elif "/A" in f_form:
            status = "AMENDED_RESTATED_IN_FILING"
        else:
            status = "UNADJUSTED_NO_SPLIT"

        f["shares_raw"] = raw_v
        f["shares_adjusted"] = round(raw_v * factor, 4)
        f["share_basis"] = share_basis
        f["split_adjustment_factor"] = round(factor, 6)
        f["split_events_applied"] = applied
        f["adjustment_status"] = status
        f["source_facts"] = [
            {
                "source_tag": f.get("source_tag"),
                "concept": f.get("concept"),
                "end": f.get("end"),
                "start": f.get("start"),
                "filed": f.get("filed"),
                "form": f.get("form"),
                "accession_number": f.get("accession_number") or f.get("accn"),
                "val": raw_v,
            }
        ]
        f["val"] = f["shares_adjusted"]
        out.append(f)

    return out
