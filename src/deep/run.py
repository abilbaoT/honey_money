"""DEEP for the companies a FAST run selects: collect → signals → reading → what the company says →
news → thesis → antithesis → numbers → [smell_test] → rules → text of the page → report.

Every strategy-specific decision (questions, danger checklist, framing, extra reading questions,
scenario method, discount rate, buyback benchmark, smell test, primary metrics) comes from
config/deep_strategies/<strategy>.json (prompts in config/deep_prompts/ are common). This engine never
branches on a strategy name.

Resumable: every step stores its result and a new run only does what is missing (an answer still
waiting for the LLM leaves the company at that stage). A finished analysis is never rewritten: its
`inputs_key` is the fingerprint of the documents, the configuration, the strategy profile, the
prompts and the cutoff, and any change creates a new analysis; the latest finished one is current.

Without an LLM (mode «sin LLM» in Ajustes) the analysis stops after the Python figures at stage
`basic` with a basic sheet (`basic_sheet`): dangers, strengths, value without growth and reverse DCF.
"""
import hashlib
import json
import logging
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from src.db import connect, resolve_path, stored_path, upsert
from src.deep import cash_quality as CQ
from src.deep import (argue, base_rates, capital, fmt as F, growth as G, growth_model as GM, insiders, llm, news, numbers as N, read, report, segments,
                      signals as S, stated, tracking, valuation as V, write)
from src.deep.baseline import percentile_of
from src.deep.collect import collect, text_of
from src.deep.config import PROMPTS_DIR, ROOT, load, profile_signals, strategy_profile
from src.deep.fast_reader import FastCompanyResult, FastRun, read_fast_run
from src.deep.invalidation import evaluate, record
from src.screening.config.settings import settings

logger = logging.getLogger(__name__)

_VALUE_SIGNALS = {
    "no_growth_value_per_share",
    "no_growth_value_to_price",
    "margin_of_safety_no_growth",
    "dividend_yield_ttm",
    "dividend_coverage_ttm",
    "dividend_cuts_5y",
    "shareholder_yield_ttm",
}


_NO_GROWTH_SIGNALS = frozenset({"no_growth_value_per_share", "no_growth_value_to_price", "margin_of_safety_no_growth"})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _register(conn: sqlite3.Connection, fast: FastRun, companies: List[FastCompanyResult]) -> int:
    meta = json.loads((fast.run_dir / "run.json").read_text(encoding="utf-8"))
    upsert(conn, "fast_run", {"run_dir": stored_path(fast.run_dir), "strategy_id": fast.strategy_id,
                              "strategy_version": fast.strategy_version, "data_cutoff": fast.data_cutoff,
                              "code_commit": meta.get("code_commit"),
                              "companyfacts_modified": (meta.get("companyfacts_zip") or {}).get("sec_last_modified"),
                              "is_control": int(bool(meta.get("universe_limit")) or "control_" in fast.run_dir.name.lower()),
                              "imported_at": _now()}, ["run_dir"])
    run_id = conn.execute("SELECT id FROM fast_run WHERE run_dir=?", (stored_path(fast.run_dir),)).fetchone()["id"]
    for c in companies:
        upsert(conn, "company", {"cik": c.cik, "ticker": c.ticker, "name": c.name, "sic": c.record.get("sic"),
                                 "industry": c.classification.get("industry")}, ["cik"])
        upsert(conn, "deep_selection", {"fast_run_id": run_id, "cik": c.cik, "rank": c.rank, "quality": c.quality,
                                        "valuation": c.valuation, "combined": c.combined, "reason": c.selection_reason},
               ["fast_run_id", "cik"])
    conn.commit()
    return run_id


# ---------------------------------------------------------------------------
# Industry: 4-digit SIC, else the 48 of Fama and French, else the 12
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _ff48() -> Dict[str, Any]:
    from src.paths import config_dir

    return json.loads((config_dir() / "industries_ff48.json").read_text(encoding="utf-8"))


def ff48_of(sic: Optional[str]) -> str:
    try:
        code = int(str(sic))
    except ValueError:
        return _ff48()["other"]
    return next((k for k, rs in _ff48()["industries"].items() if any(lo <= code <= hi for lo, hi in rs)), _ff48()["other"])


_INDUSTRY_ROWS: Dict[tuple, Dict[str, Dict[str, Any]]] = {}
_REREAD_GRANTS: Dict[tuple, int] = {}


def _industry_rows(run_dir: Path, cutoff: str) -> Dict[str, Dict[str, Any]]:
    """{cik: industry_row with its SIC, FF48 and FF12 industries} for the universe of the strategy of the run.

    Kept for the process while the universe file, the cutoff and the extraction catalog do not change, so the
    rounds of an assistant loop never measure the whole universe again."""
    from src.financials import store
    from src.financials.config import load_config

    uni_path = run_dir / "universe.json"
    key = (str(uni_path.resolve()), uni_path.stat().st_mtime_ns, cutoff, load_config().version)
    if key in _INDUSTRY_ROWS:
        return _INDUSTRY_ROWS[key]
    uni = json.loads(uni_path.read_text(encoding="utf-8"))["companies"]
    entries = [{"cik": u["cik"], "symbol": u["ticker"]} for u in uni]
    meta = {u["cik"]: {"sic4": str(u.get("sic") or ""), "ff48": ff48_of(u.get("sic")),
                       "ff12": (u.get("classification") or {}).get("industry")} for u in uni}
    rows = {t["cik"]: dict(row, **meta[t["cik"]]) for t, row in store.map_companies(S.industry_row, entries, cutoff)}
    _INDUSTRY_ROWS.clear()
    _INDUSTRY_ROWS[key] = rows
    return rows


def peers(cik: str, rows: Dict[str, Dict[str, Any]]) -> Tuple[str, List[Dict[str, Any]]]:
    """The finest industry level with at least industry_min_companies peers with revenue growth."""
    cfg = load()["signals"]
    own = rows.get(cik) or {}
    for level in cfg["industry_levels"]:
        key = own.get(level)
        if not key:
            continue
        ps = [r for k, r in rows.items() if k != cik and r.get(level) == key]
        if sum(p["revenue_ttm_yoy"] is not None for p in ps) >= cfg["industry_min_companies"]:
            label = {"sic4": f"SIC {key}", "ff48": f"{_ff48()['names'].get(key, key)} (Fama-French 48)",
                     "ff12": f"{key} (Fama-French 12)"}[level]
            return label, ps
    return "?", []


def industry_reference(cik: str, rows: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """The company against the median of its industry (growth and margins): the reference the text
    uses to judge them."""
    import statistics

    label, ps = peers(cik, rows)
    own = rows.get(cik) or {}
    out: Dict[str, Any] = {"label": label, "companies": len(ps)}
    for key, own_key in (("growth", "revenue_ttm_yoy"), ("gross_margin", "gross_margin"), ("operating_margin", "operating_margin"),
                         ("fcf_margin", "fcf_margin")):
        xs = [p[own_key] for p in ps if p.get(own_key) is not None]
        if len(xs) >= load()["signals"]["industry_min_companies"]:
            out[key] = {"own": own.get(own_key), "median": statistics.median(xs), "n": len(xs)}
    return out


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------

_UNIVERSE_BY_CIK_CACHE: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
_MARKET_DATA_CACHE: Dict[Tuple[str, str], Dict[str, Any]] = {}


def _universe_for_cik(cutoff: str, cik: str) -> List[Dict[str, Any]]:
    by_cik = _UNIVERSE_BY_CIK_CACHE.get(cutoff)
    if by_cik is None:
        from src.fetch.sec_universe import load_universe

        by_cik = {}
        for u in load_universe(cutoff, allow_earlier=True):
            by_cik.setdefault(u["cik"], []).append(u)
        _UNIVERSE_BY_CIK_CACHE[cutoff] = by_cik
    return by_cik.get(cik, [])


def _market_for_ticker(ticker: str, cutoff: str) -> Dict[str, Any]:
    key = (cutoff, ticker.upper())
    if key not in _MARKET_DATA_CACHE:
        from src.screening.providers.yfinance_provider import YFinanceProvider

        # Load frozen snapshot once per cutoff into cache if available
        snap = settings.DATA_DIR / "market_data" / f"preliminary_market_data_snapshot_{cutoff}.parquet"
        if snap.is_file() and (cutoff, "__LOADED__") not in _MARKET_DATA_CACHE:
            all_tks = [u["symbol"] for entries in _UNIVERSE_BY_CIK_CACHE.get(cutoff, {}).values() for u in entries if u.get("symbol")]
            loaded = YFinanceProvider().get_market_data(all_tks or [ticker], data_cutoff=cutoff)
            for sym, rec in loaded.items():
                _MARKET_DATA_CACHE[(cutoff, sym.upper())] = rec
            _MARKET_DATA_CACHE[(cutoff, "__LOADED__")] = {"loaded": True}
        if key not in _MARKET_DATA_CACHE:
            from src.screening.offline import OfflineIsolationError

            try:
                rec = YFinanceProvider().get_market_data([ticker], data_cutoff=cutoff).get(ticker, {})
            except OfflineIsolationError:
                rec = {}  # no FAST market snapshot for this date (a review on today's date)
            if not rec or not rec.get("price"):
                # Fallback to fresh portfolio market cache (e.g. during blind «Revisar DEEP» on today's date)
                try:
                    from src.portfolio.market import fetch_market_batch, latest_close

                    df = fetch_market_batch([ticker], cutoff, online=False).get(ticker.upper())
                    px, _ = latest_close(df, cutoff=cutoff)
                    if px and px > 0:
                        rec = dict(rec or {}, price=px, current_price=px)
                except Exception:
                    pass
            _MARKET_DATA_CACHE[key] = rec
    return _MARKET_DATA_CACHE[key]


def _market(cik: str, ticker: str, cutoff: str, cf) -> Optional[Dict[str, float]]:
    """Price, shares and net debt from FAST's market data and catalog (cached per cutoff)."""
    from src.financials import store
    from src.financials.catalog import Company

    entries = _universe_for_cik(cutoff, cik)
    classes = store.targets(entries)[0]["classes_included"] if entries else [ticker]
    market = _market_for_ticker(ticker, cutoff)
    c = Company(cf, dict(market, classes_included=classes), ticker, cutoff)
    price, cap, nd = c.value("price"), c.value("market_cap"), c.value("net_debt")
    rev, fcf = c.value("revenue_ttm"), c.value("fcf_after_sbc_ttm")
    if fcf is None and rev and c.value("operating_cash_flow_ttm") is not None:
        # Issuers like HRMY only report capex annually in 10-K: check numbers._fcf_sbc fallback
        fcf_ttm = S.ttm(N._fcf_sbc(cf))
        if fcf_ttm is not None:
            fcf = fcf_ttm[1]
    if not (price and cap and rev and fcf is not None and nd is not None):
        return None
    leases = c.value("finance_lease_liability")
    return {"price": price, "shares": cap / price, "net_debt": nd, "finance_leases": leases}


def policy(profile_or_id: Union[Dict[str, Any], str]) -> V.Policy:
    prof = strategy_profile(profile_or_id) if isinstance(profile_or_id, str) else profile_or_id
    v = load()["valuation"]
    sc = prof["scenarios"]
    rate = float(sc["discount_rate"])
    # A profile may set its own terminal growth (Laboratory); the three built-in profiles use the global one.
    tg = float(sc["terminal_growth"]) if sc.get("terminal_growth") is not None else float(v["terminal_growth"])
    return V.Policy(rate, tg, v["explicit_years"], v["fade_years"])


def _signals(conn, cik: str, ticker: str, cf, doc_ids: List[str], industry_rows, market, business_model,
             cutoff: str, online: bool, profile: Dict[str, Any], discount_rate: float) -> List[S.Signal]:
    """Signals that need no reading. Optional collectors are driven by the signals declared in the profile."""
    wanted = profile_signals(profile)
    sigs = S.company_signals(cf, business_model)
    own = industry_rows.get(cik) or S.industry_row({}, cf)
    label, ps = peers(cik, industry_rows)
    sigs += S.industry_signals(own, ps, label, sample_as_of=cutoff)
    docs = [conn.execute("SELECT * FROM document WHERE id=?", (d,)).fetchone() for d in doc_ids]
    events = [{"items": d["items"].split(","), "filed_at": d["filed_at"], "text": text_of(conn, d["id"])}
              for d in docs if d["form"] in ("8-K", "8-K/A") and d["section"] == "BODY"]
    sigs.append(S.leadership_auditor(events))
    need_own = "insider_ownership_share" in wanted
    sh = market["shares"] if (market and need_own) else None
    pr = market["price"] if (market and need_own) else None
    sigs += insiders.signals(cik, cutoff, online, shares=sh, price=pr) + segments.signals(cik, cutoff, online)
    sigs += capital.signals(cik, cf, cutoff, online, market["price"] if market else None)
    if market and (wanted & _VALUE_SIGNALS):
        sigs += capital.value_signals(cf, market, ticker, cutoff, discount_rate)
    sigs += catalog_signals(cf, ticker, cutoff, profile)
    if "structural_slowdown" in wanted:
        slow = S.structural_slowdown(sigs)
        if slow is not None:
            sigs.append(slow)
    tp = load()["signals"]["text_percentile"]
    for d in docs:
        if d["form"] == "10-K" and d["section"] in load()["signals"]["text_sections"]:
            pct, n = percentile_of(conn, d["section"], d["changed_share"], cutoff, tp["days"]) if d["changed_share"] is not None else (None, 0)
            if d["section"] == "1A":
                sigs += S.text_change(d["changed_share"], "risk_factors_changed_share", d["filed_at"],
                                      pct if n >= tp["min_filings"] else None, n)
            else:
                sigs += S.text_change(d["changed_share"], "mdna_changed_share", d["filed_at"])
    return sigs


def catalog_signals(cf, ticker: str, cutoff: str, profile: Dict[str, Any]) -> List[S.Signal]:
    """The catalog metrics the profile lists in `catalog_signals` (src/financials: the same definitions as FAST);
    an annual series gives its latest value."""
    from src.financials.catalog import Company, catalog

    names = profile.get("catalog_signals") or []
    if not names:
        return []
    c = Company(cf, {}, ticker, cutoff)
    out = []
    for n in names:
        v = c.get(n)
        if not v.ok:
            continue
        val, as_of = (v.value[0][2], v.value[0][1]) if isinstance(v.value, list) else (v.value, v.as_of)
        if val is not None:
            out.append(S.Signal(n, float(val), as_of, catalog()[n].definition))
    return out


def _store_signals(conn, aid: int, sigs: List[S.Signal], profile: Dict[str, Any]) -> None:
    S.checklist(sigs, profile)
    conn.execute("DELETE FROM signal WHERE analysis_id=?", (aid,))
    for s in sigs:
        conn.execute("INSERT OR REPLACE INTO signal VALUES (?,?,?,?,?,?)", (aid, s.name, s.value, s.as_of, s.detail, s.color))
    conn.commit()


def _result(conn, aid: int, name: str, content: Any) -> None:
    upsert(conn, "result", {"analysis_id": aid, "name": name, "content": json.dumps(content, ensure_ascii=False, default=str)},
           ["analysis_id", "name"])


def _base_text(b: V.Base, pol: V.Policy, reported_margin: float, ngv_ps: Optional[float] = None,
               half_life_mode: bool = True) -> str:
    adj = f" ({reported_margin:.1%} sin quitar los extraordinarios citados)" if abs(b.margin - reported_margin) > 1e-9 else ""
    gap = f"; margen neto menos margen de caja (media/mediana de 3 años) {b.net_margin_gap:+.1%}" if b.net_margin_gap is not None else ""
    ngv = f"; valor sin crecimiento {ngv_ps:.2f} $/acción ({ngv_ps / b.price:.2f}× el precio)" if ngv_ps is not None else ""
    mode_note = " (con vida media de frenada)" if half_life_mode else " (crecimiento constante)"
    return (f"Ingresos 12 meses (a {b.as_of}) {b.revenue / 1e6:,.0f} M$; margen de partida (FCF − remuneración en acciones) "
            f"{b.margin:.1%}{adj}{gap}; acciones {b.shares / 1e6:,.1f} M, ritmo anual usado {b.share_change:+.1%}; precio {b.price:.2f} $; "
            f"capitalización {b.market_cap / 1e6:,.0f} M$; deuda neta {b.net_debt / 1e6:,.0f} M${ngv}. "
            f"Política de valoración: tasa de descuento {pol.discount_rate:.0%}, crecimiento terminal {pol.terminal_growth:.1%}, "
            f"{pol.explicit_years} años explícitos{mode_note} y {pol.fade_years} de convergencia.")


def _reverse_text(b: V.Base, pol: V.Policy, run_rate_growth: Optional[float] = None,
                  maint_margin: Optional[float] = None, rev_maint_g: Optional[float] = None,
                  implied_margin_note: str = "") -> str:
    v = load()["valuation"]
    maint_note = (
        f" (Nota de inversión en expansión: usando el margen de caja de mantenimiento del {maint_margin:.1%}, "
        f"el precio descuenta un crecimiento de {rev_maint_g:.1%} anual, S:reverse_dcf_maintenance_growth.)"
        if (maint_margin is not None and rev_maint_g is not None) else ""
    )
    extra = maint_note + (f" ({implied_margin_note})" if implied_margin_note else "")
    if run_rate_growth is not None:
        by = V.reverse_dcf_half_life_by_rate(
            b, pol, v["range_discount_rate_step"], run_rate_growth,
            tuple(v["half_life_bounds"]), tuple(v["reverse_dcf_growth_bounds"]), v["default_half_life"],
        )
        cur = by.get(pol.discount_rate) or {}
        if cur.get("mode") == "unsolvable" or cur.get("cagr_5y") is None:
            if extra:
                reason = "deprimido por inversión en expansión" if maint_note else "margen FCF−SBC actual ≤ 0"
                return f"no calculable con el margen FCF−SBC actual ({reason}){extra}"
            return "no calculable"
        if cur["mode"] == "half_life":
            lead = (f"partiendo del ritmo actual ({run_rate_growth:.1%} en el año 1, margen {b.margin:.1%}), el precio descuenta "
                    f"una vida media de frenada de {cur['half_life_years']:.1f} años (S:reverse_dcf_half_life), equivalente a un "
                    f"CAGR de 5 años del {cur['cagr_5y']:.1%} (S:reverse_dcf_growth)")
        elif cur["mode"] == "constant_below":
            phrase = "una caída sostenida" if cur["cagr_5y"] < 0 else "un crecimiento sostenido"
            lead = (f"el precio queda por debajo incluso de frenar inmediatamente desde el ritmo actual ({run_rate_growth:.1%}): "
                    f"descuenta {phrase} de los ingresos del {cur['cagr_5y']:.1%} anual en los años 1-5 "
                    f"con el margen de partida del {b.margin:.1%} (S:reverse_dcf_growth)")
        else:
            lead = (f"el precio exige más que sostener el ritmo actual ({run_rate_growth:.1%}): con vida media de "
                    f"{cur['half_life_years']:.1f} años descuenta un año 1 de {cur['year1_growth']:.1%} "
                    f"(CAGR 5 años {cur['cagr_5y']:.1%}, S:reverse_dcf_growth)")
        others = ", ".join(f"CAGR {info['cagr_5y']:.1%} con tasa {r:.0%}" for r, info in by.items()
                           if r != pol.discount_rate and info.get("cagr_5y") is not None)
        return f"{lead}; {others}. Es el escenario «lo que descuenta el precio»: vale exactamente el precio{extra}"
    by_c = V.reverse_dcf_by_rate(b, pol, v["range_discount_rate_step"], *v["reverse_dcf_growth_bounds"])
    if by_c.get(pol.discount_rate) is None:
        return ("no calculable con el margen FCF−SBC actual" + extra) if extra else "no calculable"
    others = ", ".join(f"{g:.1%} con una tasa del {r:.0%}" for r, g in by_c.items() if r != pol.discount_rate and g is not None)
    return (f"el precio descuenta un crecimiento anual de los ingresos del {by_c[pol.discount_rate]:.1%} en los años 1-5 con el margen de "
            f"partida del {b.margin:.1%} (S:reverse_dcf_growth); {others}. Es el escenario «lo que descuenta el precio»: vale exactamente el precio{extra}")


def _base_rates_text(lim: Dict[str, Any], react: Optional[Dict[str, Any]], growth_now, margin_now) -> str:
    out = []
    g, m = lim.get("growth"), lim.get("margin")
    if g:
        note = f" [{g['note']}]" if g.get("note") else ""
        out.append(f"- Crecimiento (años 2–5, comprobación sin rechazo automático en p97): tramo {g['bucket']} (ella: {growth_now:.1%}) → "
                   f"p25 {g['p25']:.1%}, p50 {g['p50']:.1%}, p75 {g['p75']:.1%}, p90 {g['p90']:.1%}, p97 {g['p97']:.1%} "
                   f"({g['n']} casos; el {g['stopped']:.0%} dejó de presentar informes antes y no tiene resultado).{note}")
    if m:
        out.append(f"- Margen: con un margen de partida en el tramo {m['bucket']} (ella: {margin_now:.1%}), el cambio del margen en 5 años "
                   f"fue: p25 {m['p25']:+.1%}, p50 {m['p50']:+.1%}, p75 {m['p75']:+.1%}, p90 {m['p90']:+.1%}, p97 {m['p97']:+.1%} ({m['n']} casos).")
    if react and react.get("share_above_10pct") is not None:
        out.append(f"- De las empresas que pasaron de crecer en el tramo {react['bucket']}, el {react['share_above_10pct']:.0%} creció "
                   f"más del 10 % anual en los 3 años siguientes ({react['n']} casos).")
    return "\n".join(out) or "(sin tasas base para esta fecha de corte: `honey_money deep base-rates`)"


_LLM_NON_INVALIDATING_CFG_SECTIONS = frozenset({"llm", "tracking", "milestones", "writing", "description", "version"})
_MECH_CFG_SECTIONS = ("valuation", "base_rates", "signals", "capital", "cash_quality")
_MECH_PROFILE_SECTIONS = ("strategy_id", "version", "scenarios", "checklist", "strengths")


def _facts_as_of(conn, cf, doc_ids: List[str], cutoff: str) -> str:
    """Latest financial reporting period end used by this analysis (XBRL revenue or 10-K/10-Q period_end)."""
    cands: List[str] = []
    if cf is not None:
        rev_q = S.quarters(cf, "revenue")
        cands.extend(str(end)[:10] for end, _ in rev_q if end and str(end)[:10] <= cutoff)
    if doc_ids:
        marks = ",".join("?" for _ in doc_ids)
        row = conn.execute(
            f"SELECT MAX(period_end) AS pe FROM document WHERE id IN ({marks}) "
            "AND form IN ('10-K', '10-Q') AND period_end != '' AND period_end<=? AND filed_at<=?",
            (*doc_ids, cutoff, cutoff),
        ).fetchone()
        if row and row["pe"]:
            cands.append(str(row["pe"])[:10])
    return max(cands) if cands else str(cutoff)[:10]


def _inputs_key(conn, run_id: int, cutoff: str, doc_ids: List[str], profile: Dict[str, Any],
                no_llm: bool = False, facts_as_of: Optional[str] = None) -> str:
    """Fingerprint of inputs that economically affect an analysis of this mode.

    Changes to non-economic sections (llm backend, tracking, milestones, writing rules, review/reconcile
    prompts, or in mechanical mode any prompt file / filing prose) never invalidate or duplicate an analysis.
    """
    from src.paths import config_dir

    h = hashlib.sha256()
    cfg = load()
    ff48 = (config_dir() / "industries_ff48.json").read_bytes()
    if no_llm:
        h.update(b"mechanical|")
        econ_cfg = {k: cfg.get(k) for k in _MECH_CFG_SECTIONS}
        econ_prof = {k: profile.get(k) for k in _MECH_PROFILE_SECTIONS}
        h.update(json.dumps(econ_cfg, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        h.update(ff48)
        h.update(json.dumps(econ_prof, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        h.update(f"{profile.get('strategy_id', '')}|{cutoff}|{facts_as_of or ''}".encode("utf-8"))
        return h.hexdigest()[:16]

    h.update(b"llm|")
    llm_cfg = {k: v for k, v in cfg.items() if k not in _LLM_NON_INVALIDATING_CFG_SECTIONS}
    h.update(json.dumps(llm_cfg, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    h.update(ff48)
    h.update(json.dumps(profile, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    from src import i18n
    h.update(i18n.active_lang().encode())
    for f in sorted(PROMPTS_DIR.glob("*.md")):
        if f.name.startswith(("review", "reconcile")):
            continue
        h.update(f.name.encode() + i18n.render_prompt(PROMPTS_DIR, f.name).encode())
    h.update(f"{run_id}|{cutoff}".encode("utf-8"))
    for d in sorted(doc_ids):
        row = conn.execute("SELECT text_sha256 FROM document WHERE id=?", (d,)).fetchone()
        if row:
            h.update(f"{d}:{row[0]}".encode("utf-8"))
    return h.hexdigest()[:16]


def _peak_margin_lines(cf, start_margin: Optional[float]) -> List[str]:
    """Historical prior-years median/min for operating and FCF-SBC margins, plus an explicit
    peak-margin warning when current TTM margins stand sharply above history (symmetric to heavy_capex)."""
    import statistics

    pm_cfg = (load().get("coherence") or {}).get("peak_margin") or {}
    years = int(pm_cfg["history_years"])
    min_ratio = float(pm_cfg["min_ratio"])
    min_excess = float(pm_cfg["min_excess_pts"])
    min_prior_median = float(pm_cfg["min_prior_median"])
    rev_q = S.quarters(cf, "revenue")
    oi_q = S.quarters(cf, "operating_income")
    fcf_q = N._fcf_sbc(cf)
    rt0, oi0 = S.ttm(rev_q, 0), S.ttm(oi_q, 0)
    op_now = (oi0[1] / rt0[1]) if (rt0 and rt0[1] > 0 and oi0) else None
    hist_op, hist_fcf = [], []
    for k in range(4, 4 * years + 1, 4):
        rk = S.ttm(rev_q, k)
        if not rk or rk[1] <= 0:
            continue
        ok = S.ttm(oi_q, k)
        if ok:
            hist_op.append(ok[1] / rk[1])
        fk = S.ttm(fcf_q, k)
        if fk:
            hist_fcf.append(fk[1] / rk[1])
    lines: List[str] = []
    peaks: List[str] = []
    transitions: List[str] = []
    if len(hist_op) >= 2:
        med_op, min_op = statistics.median(hist_op), min(hist_op)
        cur_txt = f"actual TTM {F.pct(op_now)} vs " if op_now is not None else ""
        lines.append(
            f"- Historial de margen operativo ({len(hist_op)} años previos): {cur_txt}"
            f"mediana {F.pct(med_op)}, mínimo {F.pct(min_op)}"
        )
        if op_now is not None and op_now > 0:
            if med_op > min_prior_median and ((op_now >= med_op * min_ratio) or (op_now - med_op >= min_excess)):
                peaks.append(f"margen operativo TTM {F.pct(op_now)} frente a mediana previa {F.pct(med_op)} (mínimo {F.pct(min_op)})")
            elif med_op <= min_prior_median:
                transitions.append(f"margen operativo TTM {F.pct(op_now)} desde mediana previa {F.pct(med_op)}")
    if len(hist_fcf) >= 2:
        med_f, min_f = statistics.median(hist_fcf), min(hist_fcf)
        cur_txt = f"actual {F.pct(start_margin)} vs " if start_margin is not None else ""
        lines.append(
            f"- Historial de margen FCF − SBC ({len(hist_fcf)} años previos): {cur_txt}"
            f"mediana {F.pct(med_f)}, mínimo {F.pct(min_f)}"
        )
        if start_margin is not None and start_margin > 0:
            if med_f > min_prior_median and ((start_margin >= med_f * min_ratio) or (start_margin - med_f >= min_excess)):
                peaks.append(f"margen FCF − SBC {F.pct(start_margin)} frente a mediana previa {F.pct(med_f)} (mínimo {F.pct(min_f)})")
            elif med_f <= min_prior_median:
                transitions.append(f"margen FCF − SBC {F.pct(start_margin)} desde mediana previa {F.pct(med_f)}")
    if peaks:
        lines.append(
            "- AVISO DE MARGEN EN PICO: " + "; ".join(peaks) + ". "
            "No ancles automáticamente los escenarios normal ni bajista en un margen en máximos sin evidencia de cambio estructural; "
            "valora la reversión hacia la mediana histórica (normal) y hacia el mínimo de 5 años (bajista)."
        )
    elif transitions:
        lines.append(
            "- Nota de historial de márgenes: " + "; ".join(transitions) + " "
            "(transición reciente desde pérdidas; sin referencia de pico cíclico)."
        )
    return lines


def _rules(conn, aid: int, cik: str, the, anti, cf, cutoff: str, auto_ms: Optional[List[Dict[str, Any]]] = None) -> None:
    from src.deep.validate import check_rules

    ser = S.series(cf)
    available = {k: len(v) for k, v in ser.items()}
    rules = [("invalidation", "thesis", r) for r in list(the.get("invalidation") or [])]
    rules += [("invalidation", "antithesis", r) for r in list((anti or {}).get("extra_invalidation") or [])]
    rules += [(k, "thesis", r) for k in ("bear", "base", "bull") for r in ((the.get("signposts") or {}).get(k) or [])]
    conn.execute("DELETE FROM rule WHERE analysis_id=?", (aid,))
    for kind, src, r in rules:
        if check_rules([r], available, "rule"):
            continue
        # Who proposed it (thesis or antithesis pass), the signal, the horizon in periods and the reason.
        cur = conn.execute(
            "INSERT INTO rule (analysis_id, cik, kind, metric, operator, threshold, periods, description, created_at, source, "
            "rationale, evidence) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (aid, cik, kind, r["metric"], r["operator"], float(r["threshold"]), int(r["periods"]), r.get("description", ""), cutoff, src,
             r.get("why") or r.get("rationale") or r.get("description", ""), json.dumps(r.get("evidence") or [], ensure_ascii=False)),
        )
        status, last = evaluate(r, ser[r["metric"]])
        record(conn, cur.lastrowid, cutoff, status, last)
    for m in list(auto_ms or []) + [dict(x, source="thesis", rationale=x.get("connection", "")) for x in (the.get("milestones") or [])]:
        cur = conn.execute(
            "INSERT INTO rule (analysis_id, cik, kind, metric, operator, threshold, periods, description, created_at, deadline, source, rationale, evidence) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (aid, cik, "confirm", m["metric"], m["operator"], float(m["threshold"]), int(m.get("periods", 1)),
             m.get("description", ""), cutoff, m.get("deadline"), m.get("source", "thesis"),
             m.get("rationale", ""), json.dumps(m.get("evidence") or [], ensure_ascii=False)),
        )
        status, last = tracking.evaluate_milestone(
            {"metric": m["metric"], "operator": m["operator"], "threshold": float(m["threshold"]),
             "periods": int(m.get("periods", 1)), "deadline": m.get("deadline"), "source": m.get("source", "thesis")},
            ser, cutoff, cutoff,
        )
        record(conn, cur.lastrowid, cutoff, status, last)
    conn.commit()


def analyse(
    conn,
    fast: FastRun,
    run_id: int,
    comp: FastCompanyResult,
    online: bool,
    industry_rows,
    cutoff_override: Optional[str] = None,
    force_new: bool = False,
    reread: bool = False,
) -> str:
    """Runs (or continues) one analysis. A calculation error is logged with its traceback and recorded as
    the analysis failure, so the next companies still run and the app stops showing it as in progress."""
    active = {}
    token = llm.analysis_scope.set("")
    try:
        return _analyse(conn, fast, run_id, comp, online, industry_rows, cutoff_override, force_new, active=active,
                        reread=reread)
    except llm.Unavailable:
        raise
    except Exception as exc:
        logger.exception(f"  {comp.ticker}: error de cálculo en DEEP; el análisis se para aquí")
        conn.rollback()
        row = conn.execute(
            "SELECT id, stage FROM analysis a WHERE id=? AND stage != 'done' "
            "AND NOT EXISTS (SELECT 1 FROM result s WHERE s.analysis_id=a.id AND s.name='superseded')",
            (active.get("id"),),
        ).fetchone()
        if row:
            record_failure(conn, int(row["id"]), row["stage"], "error de cálculo en Python", [f"{type(exc).__name__}: {exc}"])
        return "error"
    finally:
        llm.analysis_scope.reset(token)


def _analyse(
    conn,
    fast: FastRun,
    run_id: int,
    comp: FastCompanyResult,
    online: bool,
    industry_rows,
    cutoff_override: Optional[str] = None,
    force_new: bool = False,
    *, active: dict,
    reread: bool = False,
) -> str:
    from src.financials import store

    cutoff = cutoff_override or fast.data_cutoff
    profile = strategy_profile(fast.strategy_id)
    sc_cfg = profile.get("scenarios") or {}
    wanted = profile_signals(profile)
    use_hl = sc_cfg.get("mode", "half_life") == "half_life"
    exec_mode = llm.mode(conn)
    no_llm = exec_mode == "mechanical"
    cf = store.load(comp.cik, cutoff)
    missing = []
    doc_ids = collect(conn, comp.cik, cutoff, online, missing=missing)
    facts_dt = _facts_as_of(conn, cf, doc_ids, cutoff)
    key = _inputs_key(conn, run_id, cutoff, doc_ids, profile, no_llm, facts_as_of=facts_dt)
    # A forced revision can pause at any assistant stage. Resume that same row on subsequent passes.
    row = conn.execute(
        "SELECT id, stage, mode, inputs_key FROM analysis WHERE cik=? AND fast_run_id=? "
        "AND (inputs_key=? OR inputs_key GLOB ?) ORDER BY id DESC LIMIT 1",
        (comp.cik, run_id, key, key + ":rev*"),
    ).fetchone()
    if row and row["stage"] == "done" and not force_new:
        if row["mode"] == "llm":
            report.write(conn, row["id"], fast)
            conn.commit()
        return "done"
    if row and row["stage"] == "done" and force_new:
        # Never overwrite a finished analysis; append a deterministic revision suffix for same-day forced re-runs
        key = f"{key}:rev{row['id']}"
        row = None
    elif row:
        key = row["inputs_key"]
    prof_ver = str(profile.get("version") or "")
    if not row:
        from src import state as _st
        _st.ensure_company(conn, comp.cik, comp.ticker, comp.name, str(comp.record.get("sic") or ""),
                           str(comp.classification.get("industry") or ""))
        conn.execute(
            "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, "
            "deep_config_version, deep_profile_version, inputs_key, code_commit, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (comp.cik, run_id, fast.strategy_id, cutoff, facts_dt, "collect", exec_mode,
             load()["version"], prof_ver, key, _commit(), _now(), _now()),
        )
        conn.commit()
    aid = conn.execute("SELECT id FROM analysis WHERE cik=? AND fast_run_id=? AND inputs_key=?", (comp.cik, run_id, key)).fetchone()["id"]
    if not row:
        # Identity changed (profile, version, language or inputs) while an earlier attempt of the same
        # (cik, strategy, mode) was still unfinished: mark only that affected attempt as superseded in
        # `result(name='superseded')` and link it to its successor, preserving schema 24, read facts,
        # other strategies and any finished sheet.
        prior_unfinished = conn.execute(
            "SELECT a.id, a.stage, a.inputs_key, COALESCE(NULLIF(a.facts_as_of, ''), a.cutoff) AS eff_facts "
            "FROM analysis a WHERE a.cik=? AND UPPER(a.strategy_id)=UPPER(?) AND a.mode=? AND a.id<? "
            "AND a.stage != 'done' AND a.inputs_key!=? "
            "AND NOT EXISTS (SELECT 1 FROM result s WHERE s.analysis_id=a.id AND s.name='superseded')",
            (comp.cik, fast.strategy_id, exec_mode, aid, key),
        ).fetchall()
        marked = False
        for old in prior_unfinished:
            if (old["eff_facts"] or "") > (facts_dt or cutoff):
                continue
            _result(conn, int(old["id"]), "superseded", {
                "superseded_by": int(aid),
                "old_inputs_key": old["inputs_key"],
                "new_inputs_key": key,
                "previous_stage": old["stage"],
                "at": _now(),
            })
            marked = True
        if marked:
            conn.commit()
    active["id"] = aid
    llm.analysis_scope.set(f"{comp.cik}:{fast.strategy_id}:{key}")
    conn.execute("UPDATE analysis SET strategy_id=?, facts_as_of=?, mode=?, deep_profile_version=? WHERE id=?",
                 (fast.strategy_id, facts_dt, exec_mode, prof_ver, aid))
    # Relaunching an analysis retries it: a previous failure is forgotten (it is recorded again if it repeats)
    conn.execute("DELETE FROM result WHERE analysis_id=? AND name='failure'", (aid,))

    def stage(name: str, *, commit: bool = True) -> str:
        from src import state as _st
        conn.execute("UPDATE analysis SET stage=?, updated_at=? WHERE id=?", (name, _now(), aid))
        _st.sync_pair_state(conn, comp.cik, fast.strategy_id, as_of=cutoff, commit=False)
        if commit:
            conn.commit()
        return name

    pol = policy(profile)
    market = _market(comp.cik, comp.ticker, cutoff, cf)
    sigs = _signals(conn, comp.cik, comp.ticker, cf, doc_ids, industry_rows, market,
                    comp.classification.get("business_model"), cutoff, online, profile, pol.discount_rate)
    _store_signals(conn, aid, sigs, profile)
    reading_state = None
    if not no_llm:
        stage("reading")
        waiting = sum(read.read_document(conn, d, comp.name, profile=profile)[1] for d in doc_ids)
        if waiting:
            logger.info(f"  {comp.ticker}: {waiting} fragmentos esperan al LLM")
            return "reading"
        # Control before the thesis: a set without support, or a material section without anything verified,
        # gets a targeted re-read of its empty chunks (within the configured retries) before going on.
        # `reread` (asked explicitly) grants the sections whose retries were spent one more attempt, once.
        # The grant is decided once per process, so the rounds of the assistant loop collect it without granting more.
        extra = 0
        if reread:
            if (comp.cik, fast.strategy_id) not in _REREAD_GRANTS:
                spent = conn.execute("SELECT MAX(attempt) FROM reading WHERE document_id IN (SELECT value FROM json_each(?)) "
                                     "AND questionnaire_version=?", (json.dumps(doc_ids), read.reading_version(profile))).fetchone()[0]
                _REREAD_GRANTS[(comp.cik, fast.strategy_id)] = max(0, int(spent or 0) + 1 - int(load()["llm"]["max_validation_retries"]))
            extra = _REREAD_GRANTS[(comp.cik, fast.strategy_id)]
        reading_state = read.status(conn, doc_ids, profile, extra_attempts=extra)
        if reading_state["unsupported"]:
            why = ("ningún fragmento del conjunto tiene hechos verificados" if not reading_state["confirmed"]
                   else "apartado material sin hechos verificados")
            waiting = sum(read.reread(conn, d, comp.name, profile=profile, why=why, extra_attempts=extra)[1]
                          for d in reading_state["unsupported"])
            if waiting:
                logger.info(f"  {comp.ticker}: {waiting} relecturas dirigidas esperan al LLM")
                return "reading"
            reading_state = read.status(conn, doc_ids, profile, extra_attempts=extra)

    # What the company says, checked against the numbers (only in LLM mode; mechanical mode never reads LLM datum/fact)
    if no_llm:
        checks = []
    else:
        checks = stated.guidance_check(conn, doc_ids, cf, comp.cik, cutoff, profile=profile)
        sigs += (
            stated.guidance_signals(checks, cutoff)
            + stated.adjusted_signal(conn, doc_ids, profile=profile)
            + stated.organic(conn, doc_ids, cf, profile=profile)
        )
    by_pre = {s.name: s.value for s in sigs}
    run_rate_rev = by_pre.get("revenue_run_rate")
    run_rate_growth = by_pre.get("revenue_run_rate_growth")
    eff_rr_growth = run_rate_growth if use_hl else None
    ngv_ps = by_pre.get("no_growth_value_per_share")
    has_ngv = "no_growth_value_per_share" in wanted
    b = reported = None
    not_valuable = False
    if market and not N.has_starting_point(cf):
        logger.warning(f"  {comp.ticker}: sin 12 meses completos de ingresos y de flujo de caja (FCF - SBC); "
                       "se sigue sin valoración (escenarios ni DCF inverso)")
        market = None
    if market:
        rev_end = S.quarters(cf, "revenue")[0][0]
        if no_llm:
            offs = {"items": [], "after_tax": 0.0, "tax_rate": stated.tax_rate(cf)}
        else:
            offs = stated.one_offs(conn, doc_ids, cf, rev_end, profile=profile)
        share = next((s.value for s in sigs if s.name == "share_count_change"), None)
        b, extra = N.base(cf, market["price"], market["shares"], market["net_debt"], offs, share, stated.tax_rate(cf))
        reported = b.margin - (offs["after_tax"] / b.revenue if offs["items"] else 0.0)
        sigs += extra
        # Whether the starting cash flow belongs to the operating business (financial activity documented by
        # line items). When it cannot be isolated, the scenarios are diagnostic only: no ceiling, no
        # no-growth price, no permission.
        ocf_t, cap_t = S.ttm(S.quarters(cf, "operating_cash_flow")), S.ttm(S.quarters(cf, "capex"))
        ann_rev = {k: float(f.val) for k, f in (cf.annual.get("revenue") or {}).items() if f is not None and f.val}
        cap_tags = (
            {f.tag for f in (cf.quarters.get("capex") or []) if getattr(f, "tag", None)}
            | {f.tag for f in (cf.annual.get("capex") or {}).values() if getattr(f, "tag", None)}
        )
        cash_q = CQ.assess(
            conn, comp.cik, cutoff, doc_ids,
            revenue_ttm=b.revenue,
            ocf_ttm=ocf_t[1] if ocf_t else None,
            capex_ttm=cap_t[1] if cap_t else None,
            revenue_end=b.as_of,
            annual_revenues=ann_rev,
            capex_tags_used=cap_tags,
        )
        _result(conn, aid, "cash_quality", cash_q)
        if not cash_q["valuable"]:
            # Nothing derived from the no-growth value or from a ceiling may reach the thesis, the text or a screen.
            not_valuable = True
            sigs = [x for x in sigs if x.name not in _NO_GROWTH_SIGNALS]
            ngv_ps = None
        nd_as_of = next(
            (pts[0][0] for concept in ("cash_and_equivalents", "long_term_debt_noncurrent", "debt_current")
             for pts in [S.instants(cf, concept)] if pts),
            None,
        )
        sigs += [S.Signal("price", b.price, cutoff, "precio en la fecha de corte (instantánea de mercado de FAST)"),
                 S.Signal("market_cap", b.market_cap, cutoff, "capitalización"),
                 S.Signal("net_debt", b.net_debt, nd_as_of,
                          "deuda neta del DCF: deuda financiera con arrendamientos financieros − caja − inversiones a corto plazo"
                          + (f" (sin arrendamientos financieros: {(b.net_debt - market['finance_leases']) / 1e6:,.0f} M$)"
                             if market.get("finance_leases") else "")),
                 S.Signal("enterprise_value", b.enterprise_value, cutoff, "capitalización + deuda neta"),
                 S.Signal("revenue_ttm", b.revenue, b.as_of, "ingresos de 12 meses")]
        vcfg = load()["valuation"]
        if eff_rr_growth is not None:
            rev_info = V.reverse_dcf_half_life(
                b, pol, eff_rr_growth,
                tuple(vcfg["half_life_bounds"]), tuple(vcfg["reverse_dcf_growth_bounds"]), vcfg["default_half_life"],
            )
            if rev_info["mode"] == "unsolvable":
                rev_detail = (f"no calculable: con el margen FCF−SBC de partida ({b.margin:.1%}) ningún crecimiento "
                              f"justifica el precio; tasa {pol.discount_rate:.0%}")
            elif rev_info["half_life_years"] is not None:
                rev_detail = (f"crecimiento anual compuesto de 5 años que descuenta el precio (año 1 {F.pct(rev_info['year1_growth'])}, "
                              f"vida media {F.num(rev_info['half_life_years'], 1)} años, margen {b.margin:.1%}; tasa {pol.discount_rate:.0%})")
            else:
                rev_detail = (f"crecimiento anual sostenido de 5 años que descuenta el precio ({F.pct(rev_info['cagr_5y'])} anual en los años 1-5, "
                              f"margen {b.margin:.1%}; tasa {pol.discount_rate:.0%})")
            sigs.append(S.Signal("reverse_dcf_growth", rev_info["cagr_5y"], cutoff, rev_detail))
            if rev_info["mode"] == "half_life" and rev_info["half_life_years"] is not None:
                sigs.append(S.Signal("reverse_dcf_half_life", rev_info["half_life_years"], cutoff,
                                     f"años para que el exceso de crecimiento desde el ritmo actual ({eff_rr_growth:.1%}) "
                                     f"se reduzca a la mitad según el precio actual"))
        else:
            g = V.reverse_dcf(b, pol, *vcfg["reverse_dcf_growth_bounds"])
            sigs.append(S.Signal("reverse_dcf_growth", g, cutoff, f"crecimiento anual de los ingresos (años 1-5, margen de partida "
                                 f"{b.margin:.1%}) que descuenta el precio; tasa {pol.discount_rate:.0%}, terminal {pol.terminal_growth:.1%}"))
        # Double reverse DCF when heavy expansion capex depresses reported FCF margin below maintenance FCF margin
        maint_m_sig = by_pre.get("maintenance_fcf_margin_ttm")
        cap_da_sig = by_pre.get("capex_to_da")
        ecp = vcfg.get("expansion_capex_peak") or {}
        min_cap_da = float(ecp["min_capex_to_da"])
        min_m_gap = float(ecp["min_margin_gap_pts"])
        rev_maint_g = None
        if cap_da_sig is not None and cap_da_sig > min_cap_da and maint_m_sig is not None and maint_m_sig > b.margin + min_m_gap:
            b_maint = replace(b, margin=maint_m_sig)
            rev_maint_g = V.reverse_dcf(b_maint, pol, *vcfg["reverse_dcf_growth_bounds"])
            if rev_maint_g is not None:
                sigs.append(S.Signal(
                    "reverse_dcf_maintenance_growth", rev_maint_g, cutoff,
                    f"crecimiento anual de 5 años que descuenta el precio si el capex se normaliza a mantenimiento "
                    f"(margen {maint_m_sig:.1%} frente a {b.margin:.1%} actual con capex {cap_da_sig:.2f}× amortización; tasa {pol.discount_rate:.0%})",
                ))
        # Pre-profitable / near-breakeven reverse DCF: solve for implied year-5 margin at reference growth
        implied_max_m = float(sc_cfg.get("implied_margin_max_start_margin", 0.0))
        if b.margin <= implied_max_m:
            raw_g = eff_rr_growth if eff_rr_growth is not None else by_pre.get("revenue_ttm_yoy")
            g_ref = max(-0.20, min(0.60, raw_g if raw_g is not None else pol.terminal_growth))
            hl_ref = vcfg["default_half_life"] if eff_rr_growth is not None else None
            m_imp = V.reverse_dcf_implied_margin(b, pol, g_ref, half_life=hl_ref)
            if m_imp is not None:
                pre_rnd = by_pre.get("pre_rnd_operating_margin_ttm")
                pre_note = f"; margen operativo antes de I+D actual {pre_rnd:.1%}" if pre_rnd is not None else ""
                hl_note = f", vida media {hl_ref:.1f} años" if hl_ref is not None else " constante 5 años"
                sigs.append(S.Signal(
                    "reverse_dcf_implied_margin", m_imp, cutoff,
                    f"margen FCF−SBC en el año 5 que descuenta el precio partiendo de {b.margin:.1%} actual "
                    f"con crecimiento año 1 {g_ref:.1%}{hl_note} (tasa {pol.discount_rate:.0%}{pre_note})",
                ))
        conn.execute("UPDATE analysis SET price=? WHERE id=?", (b.price, aid))
        _result(conn, aid, "one_offs", offs)
    _store_signals(conn, aid, sigs, profile)
    _result(conn, aid, "guidance", checks)
    _result(conn, aid, "dates", [] if no_llm else stated.future_dates(conn, doc_ids, cutoff, profile=profile))
    if no_llm:
        from src.deep.current import latest_for_mode, previous_analysis_id

        by_m = {s.name: s.value for s in sigs}
        growth_now_m = by_m.get("revenue_ttm_yoy")
        margin_now_m = b.margin if b else None
        lim_m = base_rates.limits(conn, cutoff, growth_now_m, margin_now_m, revenue_now=b.revenue if b else None)
        _result(conn, aid, "base_rates", {"limits": lim_m, "reacceleration": None,
                                          "growth_now": growth_now_m, "margin_now": margin_now_m})
        cal_m: Optional[Dict[str, Any]] = None
        if b is not None:
            try:
                sic4_m = str(comp.record.get("sic") or "")
                cal_m = GM.evaluate_live_company(comp.cik, sic4_m, cf, cutoff, sigs=sigs, online=online)
                if cal_m is not None:
                    bu_py_m = G.bottom_up_summary(cf, sigs, {}, b.revenue)
                    syms_m = G.regime_break_symptoms(cf, sigs)
                    tri_m = G.assemble(bu_py_m, None, cal_m, None, syms_m, b.revenue)
                    _result(conn, aid, "growth_triangulation", tri_m)
            except Exception as exc:
                logger.warning("  %s: fallo en modelo de crecimiento calibrado (se usa base_rates): %s", comp.ticker, exc)
                cal_m = None
        mech_res: Optional[Dict[str, Any]] = None
        tri_anchors = None
        if cal_m is not None:
            row_tri = conn.execute("SELECT content FROM result WHERE analysis_id=? AND name='growth_triangulation'", (aid,)).fetchone()
            tri_anchors = (json.loads(row_tri["content"]) if row_tri else {}).get("terminal_anchors")
        mech_sc = N.mechanical_scenarios(lim_m, b, pol, run_rate_growth=eff_rr_growth, calibrated=cal_m,
                                         anchors=tri_anchors, profile_terminal=sc_cfg.get("terminal_growth"),
                                         terminal_bounds=sc_cfg.get("terminal_growth_bounds"))
        if b is not None and mech_sc is not None:
            probs_m, prob_basis_m = N.scenario_probabilities(sigs, profile)
            mech_res = N.compute(
                mech_sc, b, pol, ngv_per_share=ngv_ps, run_rate_growth=eff_rr_growth,
                probabilities=probs_m, probability_basis=prob_basis_m,
            )
            mech_res["source"] = mech_sc["base"]["evidence"][0].split(":")[0]
            mech_res["reliability"] = "low"
            mech_res["base_rate_bucket"] = (
                f"{cal_m.get('archetype')} / {cal_m.get('size_bucket')}"
                if mech_res["source"] == "growth_model"
                else (lim_m.get("growth") or {}).get("bucket")
            )
            mech_res["base_rate_n"] = (lim_m.get("growth") or {}).get("n") if mech_res["source"] == "base_rates" else None
            mech_res["base"] = {
                "revenue": b.revenue, "margin": b.margin, "reported_margin": reported, "as_of": b.as_of,
                "net_margin_gap": b.net_margin_gap, "share_change": b.share_change, "shares": b.shares,
                "price": b.price, "no_growth_value": ngv_ps, "run_rate_revenue": run_rate_rev,
            }
            N.store(conn, aid, mech_sc, mech_res, pol, diagnostic=not_valuable)
            if not_valuable:
                N.as_diagnostic(mech_res, cash_q)
            for k in ("bear", "base", "bull", "price"):
                if k in mech_res["scenarios"]:
                    mech_res["scenarios"][k].pop("rows", None)
            _result(conn, aid, "numbers", mech_res)

        sheet = basic_sheet(sigs, profile, b, mech_res=mech_res)
        prev_mech_id = previous_analysis_id(conn, comp.cik, fast.strategy_id, aid, mode="mechanical")
        if prev_mech_id:
            prev_row = conn.execute(
                "SELECT a.cutoff, r.content FROM analysis a JOIN result r ON r.analysis_id=a.id AND r.name='basic' WHERE a.id=?",
                (prev_mech_id,),
            ).fetchone()
            if prev_row:
                sheet["changes"] = basic_changes(json.loads(prev_row["content"]), sheet, prev_row["cutoff"])
        prev_llm = latest_for_mode(conn, comp.cik, fast.strategy_id, "llm", cutoff=cutoff)
        if prev_llm and facts_dt > (prev_llm["facts_as_of"] or prev_llm["cutoff"] or ""):
            sheet["superseded_llm"] = {
                "analysis_id": int(prev_llm["id"]),
                "cutoff": prev_llm["cutoff"],
                "facts_as_of": prev_llm["facts_as_of"],
            }
        _result(conn, aid, "basic", sheet)
        _result(conn, aid, "industry", industry_reference(comp.cik, industry_rows))
        source = mech_res["source"] if mech_res else "sin valoración"
        logger.info("  %s: análisis mecánico (%s, fiabilidad baja, datos al %s)", comp.ticker, source, facts_dt)
        return stage("done")

    try:
        heads = news.headlines(comp.ticker, cutoff, online) or []
    except (OSError, ValueError) as exc:
        logger.warning("  %s: Finnhub no disponible (%s)", comp.ticker, type(exc).__name__)
        heads = []
    if news.tone(conn, aid, comp.name, comp.ticker, cutoff, online, rows=heads) == "waiting":
        return stage("news")

    by = {s.name: s.value for s in sigs}
    growth_now = by.get("revenue_ttm_yoy")
    # Anchor base-rate margin bucket & change check to maintenance margin when heavy expansion capex depresses FCF margin
    maint_m = by.get("maintenance_fcf_margin_ttm")
    cap_da = by.get("capex_to_da")
    heavy_min = float(load()["valuation"]["heavy_capex_warning"]["min_capex_to_da"])
    heavy_capex = bool(b is not None and cap_da is not None and cap_da > heavy_min and maint_m is not None and maint_m > b.margin)
    margin_ref = max(b.margin, maint_m) if heavy_capex else (b.margin if b else None)
    margin_now = margin_ref
    lim = base_rates.limits(conn, cutoff, growth_now, margin_now, revenue_now=b.revenue if b else None)
    if "expectations_percentile" in wanted:
        exp = S.expectations_percentile(sigs, lim.get("growth"))
        if exp is not None:
            sigs.append(exp)
            _store_signals(conn, aid, sigs, profile)
            by[exp.name] = exp.value
    prev = next((v for e, v in S.yoy(S.ttm_series(S.quarters(cf, "revenue"))) if (S._d(b.as_of) - S._d(e)).days >= 350), None) if b else None
    cfgb = load()["base_rates"]
    react = (base_rates.lookup(conn, cutoff, "reacceleration", f"{base_rates.bucket(prev, cfgb['growth_buckets'])} → "
                               f"{base_rates.bucket(growth_now, cfgb['growth_buckets'])}") if prev is not None and growth_now is not None else None)
    _result(conn, aid, "base_rates", {"limits": lim, "reacceleration": react, "growth_now": growth_now, "margin_now": margin_now})
    ev = argue.evidence(conn, aid, comp.cik, cutoff, doc_ids, heads, profile=profile)
    coverage = ev["coverage"]
    covered = set(coverage["documents"])
    rs = reading_state or read.status(conn, doc_ids, profile)
    coverage["missing"] = sorted(set(missing + rs["unsupported"] + rs["exhausted"] + [
        d for d in doc_ids if d not in covered and read.material_section(d) and d not in rs["confirmed_empty"]
    ]))
    coverage["confirmed_empty"] = rs["confirmed_empty"]
    coverage["reading"] = {
        d: {"form": x["form"], "section": x["section"], "accession": x["accession"], "material": x["material"],
            "chunks": len(x["chunks"]), "received": x["received"], "confirmed": x["confirmed"],
            "attempts": max((int(c["attempt"] or 0) for c in x["chunks"]), default=0),
            "outcomes": [c["outcome"] for c in x["chunks"]],
            "empty_reasons": [c["empty_reason"] for c in x["chunks"] if c["empty_reason"]]}
        for d, x in rs["documents"].items()}
    _result(conn, aid, "evidence", coverage)
    if not covered or coverage["missing"]:
        ev["facts"] += "\nLectura incompleta. Declara las lagunas y no deduzcas que no hay riesgos. " + ", ".join(coverage["missing"])
    slow_test = (profile.get("framing") or {}).get("slowdown_test")
    slow_sig = (((profile.get("checklist") or {}).get("tests") or {}).get(slow_test) or {}).get("signal") if slow_test else None
    slow_color = next((s.color for s in sigs if s.name == slow_sig), None) if slow_sig else None
    ser_now = S.series(cf)
    available = {k: len(v) for k, v in ser_now.items()}
    margins_now = {k: ser_now[k][0][1] for k in ("gross_margin", "operating_margin") if ser_now.get(k)}
    hist_cagr = tracking.history_cagr(cf)
    ag = tracking.active_guidance(checks, b.as_of if b else cutoff)
    coh_lines = []
    if run_rate_rev is not None and run_rate_growth is not None:
        coh_lines.append(f"- Ritmo anualizado actual de ingresos (S:revenue_run_rate): {F.usd(run_rate_rev)} ({F.pct(run_rate_growth, 1, True)} frente a los últimos 12 meses)")
    if hist_cagr is not None:
        coh_lines.append(f"- Crecimiento anual compuesto histórico (3 años): {F.pct(hist_cagr)}")
    if "revenue" in ag:
        g_r = ag["revenue"]
        coh_lines.append(f"- Guía vigente de ingresos FY{g_r['fiscal_year']} (cierra {g_r['end']}): {F.usd(g_r['low'])}–{F.usd(g_r['high'])} (centro {F.usd((g_r['low'] + g_r['high']) / 2)})")
    if "eps_gaap" in ag:
        g_e = ag["eps_gaap"]
        coh_lines.append(f"- Guía vigente de BPA GAAP FY{g_e['fiscal_year']} (cierra {g_e['end']}): {F.price(g_e['low'])}–{F.price(g_e['high'])} (centro {F.price((g_e['low'] + g_e['high']) / 2)})")
    if margins_now:
        coh_lines.append("- Márgenes actuales del último trimestre: " + ", ".join(f"{k} {F.pct(v)}" for k, v in margins_now.items()))
    if by.get("maintenance_fcf_margin_ttm") is not None:
        coh_lines.append(f"- Margen de caja de mantenimiento (informativo, capex ≤ amortización): {F.pct(by['maintenance_fcf_margin_ttm'])}")
    coh_lines.extend(_peak_margin_lines(cf, b.margin if b else None))
    if has_ngv and ngv_ps is not None:
        coh_lines.append(f"- Valor sin crecimiento (S:no_growth_value_per_share): {F.price(ngv_ps)} frente al precio de {F.price(b.price) if b else '?'}")

    tri_text = None
    if sc_cfg.get("growth_triangulation") and b is not None:
        panel = G.load_sec_panel(cutoff)
        sic4 = str(comp.record.get("sic") or "")
        ff48 = ff48_of(sic4)
        bu_py = G.bottom_up_summary(cf, sigs, ag, b.revenue)
        cal_py = GM.evaluate_live_company(comp.cik, sic4, cf, cutoff, sigs=sigs, online=online)
        hist = G.historical_analogs(comp.cik, b.revenue, growth_now, by.get("revenue_cagr_3y"),
                                    margins_now.get("operating_margin"), ff48, panel, cutoff)
        syms = G.regime_break_symptoms(cf, sigs)
        bu_llm, bu_errs = G.ask_bottom_up(conn, comp.cik, comp.name, comp.ticker, cutoff, doc_ids, sigs, bu_py, profile)
        if bu_llm is None:
            return stage("growth_bottom_up")
        if bu_errs:
            return _stop(conn, aid, stage("growth_bottom_up"), comp.ticker, "la estimación abajo arriba", bu_errs)
        tri = G.assemble(bu_py, bu_llm, cal_py, hist, syms, b.revenue)
        _result(conn, aid, "growth_triangulation", tri)
        tri_text = G.prompt_text(tri)

    def _coherence_checks(base_g: float, base_m: float, base_hl: Optional[float] = None, base_tg: Optional[float] = None,
                          rec: Optional[float] = None):
        issues = []
        cc = load()["coherence"]
        p_b = replace(pol, terminal_growth=base_tg) if base_tg is not None else pol
        if b is not None:
            rows = V.project(b, base_g, base_m, p_b, half_life=base_hl, recovery=rec)
            r1 = rows[0]
            if run_rate_rev is not None and r1["revenue"] < run_rate_rev * (1 - cc["run_rate_max_below"]) - 1e-6:
                issues.append(("run_rate", f"los ingresos del año 1 normal ({F.usd(r1['revenue'])}) quedan por debajo del ritmo actual ({F.usd(run_rate_rev)})"))
            if ag:
                for mk, rk in (("revenue", "revenue"), ("eps_gaap", "eps")):
                    if mk in ag and r1.get(rk) is not None:
                        mid = (ag[mk]["low"] + ag[mk]["high"]) / 2
                        if mid and abs(r1[rk] / mid - 1) > cc["guidance_max_deviation"]:
                            issues.append(("guidance", f"el año 1 normal ({mk}) se aparta más de un {F.pct(cc['guidance_max_deviation'], 0)} del centro de la guía FY{ag[mk]['fiscal_year']}"))
                            break
            c5 = V.cagr_5y(rows, b.revenue, p_b.explicit_years) if base_hl is not None else base_g
        else:
            c5 = base_g
        if hist_cagr is not None and c5 is not None:
            if (hist_cagr > 0 and c5 > hist_cagr * cc["history_max_growth_ratio"]) or (hist_cagr > 0 and c5 < 0):
                issues.append(("history", f"el crecimiento normal ({F.pct(c5)}) supera el doble del histórico de 3 años ({F.pct(hist_cagr)}) o cambia de signo"))
        return issues

    def _above_price(g: float, m: float, hl: Optional[float] = None, tg: Optional[float] = None,
                     rec: Optional[float] = None) -> bool:
        p_s = replace(pol, terminal_growth=tg) if tg is not None else pol
        return V.value_per_share(b, g, m, p_s, half_life=hl, recovery=rec) > b.price

    def _margin_delta_for_base_rates(target_margin: float) -> float:
        # Moving from a capex-depressed FCF margin back toward already-proven maintenance FCF margin is normalization, not miraculous expansion.
        if heavy_capex and maint_m is not None:
            if target_margin <= maint_m:
                return 0.0 if target_margin >= b.margin else (target_margin - b.margin)
            return target_margin - maint_m
        return target_margin - b.margin

    if heavy_capex and maint_m is not None:
        coh_lines.append(
            f"- Pico de inversión en expansión (capex {cap_da:.2f}× amortización): el tope de tasas base de margen se mide desde la caja de mantenimiento ({F.pct(maint_m)}), "
            f"no desde el margen FCF−SBC actual ({F.pct(b.margin)}), para permitir normalizar el capex sin castigo artificial."
        )
    if by.get("roiic_3y") is not None:
        coh_lines.append(f"- Retorno sobre capital nuevo a 3 años (S:roiic_3y): {F.pct(by['roiic_3y'])}")

    seg_metrics = [s.name for s in sigs if s.name.startswith("segment:")]
    rev_maint_val = by.get("reverse_dcf_maintenance_growth")
    rev_imp_sig = next((s for s in sigs if s.name == "reverse_dcf_implied_margin" and s.value is not None), None)
    imp_margin_note = (
        f"DCF inverso prerentable: {rev_imp_sig.detail} → {rev_imp_sig.value:.1%}, S:reverse_dcf_implied_margin"
        if rev_imp_sig is not None else ""
    )
    ctx = {"analysis_id": aid, "name": comp.name, "ticker": comp.ticker, "cutoff": cutoff, "evidence": ev,
           "profile": profile, "signal_values": by,
           "has_slowdown": slow_color in ("red", "amber"), "slowdown_color": slow_color,
           "coherence_context": "\n".join(coh_lines) or "(sin guía vigente ni historial de 3 años)",
           "growth_triangulation_text": tri_text,
           "segment_metrics": seg_metrics, "start_margin": b.margin if b else None, "margins_now": margins_now,
           "coherence_checks": _coherence_checks, "policy": pol,
           "base_text": _base_text(b, pol, reported, ngv_ps if has_ngv else None, half_life_mode=use_hl) if b else "Sin datos de mercado o de flujo de caja suficientes.",
           "reverse_text": _reverse_text(b, pol, eff_rr_growth, maint_m if rev_maint_val is not None else None, rev_maint_val, implied_margin_note=imp_margin_note) if b else "no calculable",
           "base_rates_text": _base_rates_text(lim, react, growth_now or 0.0, margin_now or 0.0),
           "above_price": _above_price if b else None,
           "base_rate_check": (lambda k, g, m: base_rates.check_scenario(lim, g, _margin_delta_for_base_rates(m))) if b else None}
    flagged = [s.name for s in sigs if s.color in ("red", "amber")]
    the, errors = argue.thesis(conn, ctx, flagged, available)
    if the is None:
        return stage("thesis")
    if errors:
        return _stop(conn, aid, stage("thesis"), comp.ticker, "la tesis", errors)
    anti, errors = argue.antithesis(conn, ctx, the, available)
    if anti is None:
        return stage("antithesis")
    if errors:
        return _stop(conn, aid, stage("antithesis"), comp.ticker, "la antítesis", errors)

    auto_ms: List[Dict[str, Any]] = []
    if b and the.get("scenarios"):
        probs, prob_basis = N.scenario_probabilities(sigs, profile)
        sc = N.scenarios(the, anti, b, pol, run_rate_growth=eff_rr_growth)
        res = N.compute(sc, b, pol, ngv_per_share=ngv_ps, run_rate_growth=eff_rr_growth,
                        probabilities=probs, probability_basis=prob_basis)
        if sc_cfg.get("smell_test"):
            smell, errors = argue.smell_test(conn, ctx, sc, res)
            if smell is None:
                return stage("smell_test")
            if errors:
                return _stop(conn, aid, stage("smell_test"), comp.ticker, "la prueba de olfato", errors)
            before_summary = {
                k: {"year1_growth": res["scenarios"][k]["year1_growth"],
                    "recovery_growth": res["scenarios"][k].get("recovery_growth"),
                    "half_life_years": res["scenarios"][k]["half_life_years"],
                    "revenue_growth": res["scenarios"][k]["revenue_growth"],
                    "terminal_growth": res["scenarios"][k].get("terminal_growth"),
                    "fcf_margin": res["scenarios"][k]["fcf_margin"],
                    "value_mid": res["scenarios"][k]["range"]["mid"]}
                for k in ("bear", "base", "bull")
            }
            if not smell.get("keep", True):
                sc = N.apply_smell_test(sc, smell)
                res = N.compute(sc, b, pol, ngv_per_share=ngv_ps, run_rate_growth=eff_rr_growth,
                                probabilities=probs, probability_basis=prob_basis)
            res["smell_test"] = {
                "keep": bool(smell.get("keep", True)),
                "assessment": smell.get("assessment", ""),
                "adjustments": smell.get("adjustments") or {},
                "evidence": smell.get("evidence") or [],
                "before": before_summary,
            }
        N.store(conn, aid, sc, res, pol, diagnostic=not_valuable)
        discarded_ms: List[str] = []
        auto_ms = [] if not_valuable else tracking.auto_milestones(b, res, checks, run_rate_rev=run_rate_rev,
                                                                   discarded_out=discarded_ms)
        if discarded_ms:
            res["discarded_milestones"] = discarded_ms
        coh_tbl = tracking.coherence_table(sc, b, res, lim, hist_cagr, checks, the, tracking_ok=True, run_rate_rev=run_rate_rev)
        _result(conn, aid, "coherence_table", coh_tbl)
        res["bear_balance"] = N.bear_balance(comp.cik, cf, cutoff, res, pol.explicit_years, online=online)
        res["guidance_contrast"] = N.guidance_contrast(res, checks, b, None)
        res["base_rate_percentiles"] = {
            k: base_rates.check_scenario(
                lim,
                res["scenarios"][k]["year2_5_cagr"] if res["scenarios"][k].get("half_life_years") is not None else res["scenarios"][k]["revenue_growth"],
                _margin_delta_for_base_rates(res["scenarios"][k]["fcf_margin"]),
            )
            for k in ("bear", "base", "bull")
        }
        res["base"] = {"revenue": b.revenue, "margin": b.margin, "reported_margin": reported, "as_of": b.as_of,
                       "net_margin_gap": b.net_margin_gap, "share_change": b.share_change, "shares": b.shares, "price": b.price,
                       "no_growth_value": ngv_ps, "run_rate_revenue": run_rate_rev}
        bear_mid = res["scenarios"]["bear"]["range"]["mid"]
        base_mid = res["scenarios"]["base"]["range"]["mid"]
        if sc_cfg.get("buyback_benchmark") == "prudent":
            if ngv_ps is not None and ngv_ps > 0:
                extra_lbl = f"valor sin crecimiento (bajista: {bear_mid:.2f} $)"
                capital.buyback_against_value(sigs, b.price, ngv_ps, extra_lbl)
            else:
                capital.buyback_against_value(sigs, b.price, bear_mid, "valor del escenario bajista")
        else:
            capital.buyback_against_value(sigs, b.price, base_mid, "valor del escenario normal")
        _store_signals(conn, aid, sigs, profile)
        for k in ("bear", "base", "bull", "price"):
            if k in res["scenarios"]:
                res["scenarios"][k].pop("rows", None)
        if not_valuable:
            N.as_diagnostic(res, cash_q)
        _result(conn, aid, "numbers", res)
    _result(conn, aid, "industry", industry_reference(comp.cik, industry_rows))
    _rules(conn, aid, comp.cik, the, anti, cf, cutoff, auto_ms=auto_ms)
    conn.commit()

    d = report._load(conn, aid, profile=profile)
    vals = write.values(conn, d, report.fast_record(d, fast), profile=profile)
    facts_txt = ev["facts"]
    if not_valuable:
        facts_txt += ("\nFICHA NO VALORABLE POR ESTE MÉTODO: " + (cash_q.get("reason_es") or "") +
                      ". Los escenarios son solo rangos diagnósticos. No presentes techo, precio sin crecimiento, margen de "
                      "seguridad ni rentabilidad implícita como conclusión; explica por qué no se puede aislar la caja.")
    text, errors = write.write(conn, aid, d, vals, report.answers(d, fast, profile=profile), the, anti, facts_txt,
                               set(ev["pack"].facts), profile=profile)
    if text is None:
        return stage("write")
    if errors:
        return _stop(conn, aid, stage("write"), comp.ticker, "el texto de la ficha", errors)
    has_base_sc = bool(conn.execute(
        "SELECT 1 FROM scenario WHERE analysis_id=? AND name='base' LIMIT 1", (aid,)
    ).fetchone())
    if b is None or not (has_base_sc or not_valuable):
        return _stop(
            conn, aid, "numbers",
            comp.ticker,
            "la valoración",
            ["Faltan datos de mercado o flujo de caja para calcular escenarios y proyecciones; no se marca como completado."],
        )
    from src.deep import trace as T

    _result(conn, aid, "trace", T.trace(conn, aid))
    stage("done", commit=False)
    report.write(conn, aid, fast)
    conn.commit()
    return "done"


def basic_sheet(
    sigs: List[S.Signal],
    profile: Dict[str, Any],
    b: Optional[V.Base],
    mech_res: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """What DEEP produces in mechanical mode (without LLM), computed 100% in Python: danger checklist,
    strengths, value without growth, reverse DCF, and mechanical base-rate scenarios (P25/P50/P75 +
    Option A probabilities) marked low reliability."""
    rows, reds = S.checklist(sigs, profile)
    tests = (profile.get("checklist") or {}).get("tests") or {}
    by = {s.name: s for s in sigs}
    dangers = [
        {"test": t, "label": tests[t].get("label", t), "color": s.color,
         "severity": tests[t].get("severity", "critical"), "detail": s.detail}
        for t, s in rows if s is not None and s.color in ("red", "amber")
    ]
    dangers.sort(key=lambda d: (d["color"] != "red", d["severity"] != "critical"))
    strengths = S.evaluate_strengths(by, profile)
    price = b.price if b else None
    ngv = by["no_growth_value_per_share"].value if "no_growth_value_per_share" in by else None
    rdcf = by.get("reverse_dcf_growth")
    level = S.risk_level(reds, profile, rows)
    labels = [lv["label"] for lv in (profile.get("checklist") or {}).get("risk_levels") or [{"label": level}]]
    pos = labels.index(level) if level in labels else 0
    veto_hits = S.entry_veto_hits(rows, profile)
    crit_reds_n = sum(
        1 for t, s in rows
        if s is not None and s.color == "red" and tests.get(t, {}).get("severity", "critical") != "warning"
    )
    mech_block: Optional[Dict[str, Any]] = None
    if mech_res and (mech_res.get("scenarios") or {}).get("base"):
        sc_map = mech_res["scenarios"]
        comp_m = mech_res.get("comparison") or {}
        w_val = comp_m.get("weighted_value")
        max_p = V.maximum_acceptable_price((sc_map["base"].get("range") or {}).get("low"), w_val)
        mech_block = {
            "reliability": "low",
            "source": mech_res.get("source") or "base_rates",
            "base_rate_bucket": mech_res.get("base_rate_bucket"),
            "base_rate_n": mech_res.get("base_rate_n"),
            "weighted_value": round(w_val, 2) if w_val is not None else None,
            "weighted_return": mech_res.get("weighted_return"),
            "max_acceptable_price": max_p,
            "probabilities": mech_res.get("probabilities"),
            "probability_basis": mech_res.get("probability_basis"),
            "scenarios": {
                k: {
                    "revenue_growth": sc_map[k].get("revenue_growth"),
                    "fcf_margin": sc_map[k].get("fcf_margin"),
                    "value_low": (sc_map[k].get("range") or {}).get("low"),
                    "value_mid": (sc_map[k].get("range") or {}).get("mid"),
                    "value_high": (sc_map[k].get("range") or {}).get("high"),
                    "implied_return": sc_map[k].get("implied_return"),
                    "probability": sc_map[k].get("probability"),
                }
                for k in ("bear", "base", "bull") if k in sc_map
            },
        }
    return {
        "mode": "mechanical",
        "reliability": "low",
        "risk_level": level,
        # the profile's levels go from lowest to highest risk: first green, last red, the rest amber
        "risk_color": "red" if veto_hits else ("green" if pos == 0 else "red" if pos == len(labels) - 1 else "amber"),
        "reds": reds,
        "critical_reds": crit_reds_n,
        "entry_veto_hits": veto_hits,
        "entry_blocked": bool(veto_hits or crit_reds_n >= 2),
        "tests_total": len(rows),
        "tests_missing": sum(1 for _, s in rows if s is None or s.color is None),
        "dangers": dangers,
        "strengths": strengths,
        "strengths_met": sum(1 for x in strengths if x["met"]),
        "price": price,
        "no_growth_value_per_share": ngv,
        "no_growth_margin_of_safety": (ngv / price - 1.0) if (ngv is not None and price) else None,
        "reverse_dcf_growth": rdcf.value if rdcf else None,
        "reverse_dcf_detail": rdcf.detail if rdcf else "",
        "revenue_growth_ttm": by["revenue_ttm_yoy"].value if "revenue_ttm_yoy" in by else None,
        "mechanical_valuation": mech_block,
    }


def basic_changes(prev: Dict[str, Any], new: Dict[str, Any], prev_cutoff: str) -> Dict[str, Any]:
    """Mechanical differences between two basic sheets of the same company and strategy."""
    lines: List[str] = []
    if prev.get("risk_level") != new.get("risk_level"):
        lines.append(f"Riesgo de trampa: {prev.get('risk_level')} → {new.get('risk_level')}.")
    p_d = {d["test"]: d for d in prev.get("dangers") or []}
    n_d = {d["test"]: d for d in new.get("dangers") or []}
    for t, d in n_d.items():
        if t not in p_d:
            lines.append(f"Nuevo peligro ({'rojo' if d['color'] == 'red' else 'ámbar'}): {d['label']}.")
        elif p_d[t]["color"] != d["color"]:
            lines.append(f"{d['label']}: pasa de {'rojo' if p_d[t]['color'] == 'red' else 'ámbar'} a {'rojo' if d['color'] == 'red' else 'ámbar'}.")
    lines += [f"Desaparece el peligro: {d['label']}." for t, d in p_d.items() if t not in n_d]
    p_s = {s["id"]: s["met"] for s in prev.get("strengths") or []}
    for s in new.get("strengths") or []:
        if s["id"] in p_s and p_s[s["id"]] != s["met"]:
            lines.append(f"{'Gana' if s['met'] else 'Pierde'} la fortaleza: {s['label']}.")
    for key, label, fmt in (("no_growth_value_per_share", "Valor sin crecimiento", F.price),
                            ("reverse_dcf_growth", "Crecimiento que descuenta el precio", F.pct)):
        a, b = prev.get(key), new.get(key)
        if a is not None and b is not None and fmt(a) != fmt(b):
            lines.append(f"{label}: {fmt(a)} → {fmt(b)}.")
    return {"since": prev_cutoff, "lines": lines}


def _stop(conn, aid: int, stage_name: str, ticker: str, what: str, errors: List[str]) -> str:
    logger.warning(f"  {ticker}: {what} no pasa el validador tras los reintentos; el análisis se para aquí:\n    - "
                   + "\n    - ".join(errors))
    record_failure(conn, aid, stage_name, f"{what} no pasa el validador tras los reintentos", errors)
    return f"{stage_name}-invalid"


def record_failure(conn, aid: int, stage_name: str, reason: str, errors: Optional[List[str]] = None) -> None:
    """Marks an unfinished analysis as failed (result `failure`): it stops showing as in progress and
    `deep resume` skips it until the user relaunches it (same analysis) or cancels it (from scratch)."""
    _result(conn, aid, "failure", {"stage": stage_name, "reason": reason, "errors": list(errors or []), "at": _now()})
    conn.commit()


# LLM stages that belong to one analysis (`<stage>:<ticker>`); readings and news depend only on the filings.
_ANALYSIS_LLM_STAGES = ("growth_bu", "growth_td", "thesis", "antithesis", "smell_test", "write")


def discard_unfinished(conn, cik: str, strategy_id: str) -> List[int]:
    """Cancels the unfinished DEEP analyses of `(cik, strategy_id)`: deletes them from the database, their
    pending queue requests and the cached LLM answers of their own stages, so relaunching starts from
    scratch. Document readings and news tone are kept: they depend only on the filings."""
    from src import state as _st

    rows = conn.execute(
        "SELECT a.id, a.created_at, a.inputs_key, c.ticker FROM analysis a LEFT JOIN company c ON c.cik = a.cik "
        "WHERE a.cik = ? AND UPPER(a.strategy_id) = UPPER(?) AND a.stage != 'done' "
        "AND NOT EXISTS (SELECT 1 FROM result s WHERE s.analysis_id = a.id AND s.name = 'superseded')",
        (cik, strategy_id),
    ).fetchall()
    if not rows:
        return []
    ticker = rows[0]["ticker"] or cik
    since = min(str(r["created_at"] or "") for r in rows)
    stages = [f"{p}:{ticker}" for p in _ANALYSIS_LLM_STAGES]
    scopes = tuple(f":{cik}:{strategy_id.upper()}:{r['inputs_key']}" for r in rows)
    ambiguous = conn.execute(
        "SELECT 1 FROM analysis a JOIN company c ON c.cik=a.cik WHERE c.ticker=? "
        "AND (a.cik<>? OR UPPER(a.strategy_id)<>UPPER(?)) LIMIT 1", (ticker, cik, strategy_id)
    ).fetchone()

    def belongs(stage: str) -> bool:
        if stage.endswith(scopes):
            return True
        # Older unscoped entries cannot be attributed when the ticker has several strategies.
        return not ambiguous and stage.split(":retry")[0] in stages and stage.count(":") <= 2

    calls = conn.execute("SELECT key, stage FROM llm_call WHERE created_at >= ?", (since,)).fetchall()
    conn.executemany("DELETE FROM llm_call WHERE key=?", [(r["key"],) for r in calls if belongs(r["stage"] or "")])
    for r in rows:
        _st.delete_analysis(conn, int(r["id"]))
    _st.sync_pair_state(conn, cik, strategy_id, commit=False)
    conn.commit()
    qd = llm.queue_dir()
    if qd.is_dir():
        for req in qd.glob("*.request.json"):
            try:
                stage_name = str(json.loads(req.read_text(encoding="utf-8")).get("stage") or "")
            except (OSError, ValueError, AttributeError):
                continue
            if belongs(stage_name):
                req.unlink(missing_ok=True)
                req.with_name(req.name.replace(".request.json", ".response.json")).unlink(missing_ok=True)
    return [int(r["id"]) for r in rows]


def _commit() -> Optional[str]:
    import subprocess
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=ROOT).stdout.strip() or None
    except OSError:
        return None


def _is_tracked(conn: sqlite3.Connection, cik: str, strategy_id: str) -> bool:
    """True if the company is currently open in Portfolio or active in Watchlist (never blocked for DEEP review)."""
    p = conn.execute(
        "SELECT 1 FROM portfolio_position WHERE cik=? AND status='open' LIMIT 1",
        (cik,),
    ).fetchone()
    if p is not None:
        return True
    w = conn.execute(
        "SELECT 1 FROM watchlist_item WHERE cik=? AND strategy_id=? AND status='active' LIMIT 1",
        (cik, strategy_id),
    ).fetchone()
    return w is not None


def _resolve_company_for_deep(
    conn: sqlite3.Connection,
    fast: FastRun,
    comp: FastCompanyResult,
    online: bool,
) -> Tuple[bool, str, Optional[str]]:
    """Checks FAST -> DEEP gate for a company. Returns (allowed, source, block_reason).
    source is 'auto' | 'manual' | 'review'. For 'manual' (80-90), runs on-the-fly 10-K contrast."""
    from src.state import fast_entry_veto

    veto = fast_entry_veto(conn, comp.cik, fast.strategy_id, date.today().isoformat())
    if veto:
        return False, "blocked", f"{comp.ticker}: veto de entrada FAST ({veto})"

    if comp.gate == "auto":
        return True, "auto", None

    if _is_tracked(conn, comp.cik, fast.strategy_id):
        return True, "review", None

    if comp.gate == "manual":
        ck = dict(comp.record.get("ten_k_check") or {})
        if ck.get("status") not in ("MATCH", "MISMATCH", "BLOCKED"):
            from src.pipeline import contrast_company

            ck = contrast_company(comp.cik, comp.ticker, fast.data_cutoff, fetch=online)
        status = ck.get("status", "NOT_CHECKED")
        if status == "BLOCKED":
            bad = ", ".join(ck.get("blocking") or ck.get("mismatches") or ["cifras clave"])
            return False, "manual", f"{comp.ticker}: retenida por contraste 10-K ({bad})"
        upsert(
            conn,
            "deep_manual_request",
            {
                "run_dir": stored_path(fast.run_dir),
                "strategy_id": fast.strategy_id,
                "cik": comp.cik,
                "ticker": comp.ticker,
                "combined": comp.combined,
                "ten_k_status": status,
                "source": "manual",
                "requested_at": _now(),
            },
            ["run_dir", "cik"],
        )
        conn.commit()
        return True, "manual", None

    return False, "blocked", f"{comp.ticker}: bloqueada para DEEP nuevo ({comp.selection_reason})"


def run(run_dir: str, only: Optional[List[str]] = None, online: bool = True) -> Dict[str, str]:
    fast = read_fast_run(run_dir)
    with closing(connect()) as conn:
        return _run(conn, fast, only, online)


def _run(conn: sqlite3.Connection, fast: FastRun, only: Optional[List[str]], online: bool) -> Dict[str, str]:
    companies: List[FastCompanyResult] = []
    if only:
        wanted = [o.strip() for o in only if o.strip()]
        blocked_msgs: List[str] = []
        for token in wanted:
            try:
                comp = fast.get(token)
            except KeyError:
                raise SystemExit(f"{token} no figura entre las supervivientes del corte FAST {fast.run_dir.name}")
            ok, src, reason = _resolve_company_for_deep(conn, fast, comp, online=online)
            if not ok:
                blocked_msgs.append(reason or f"{comp.ticker}: bloqueada")
                continue
            if src == "review":
                upsert(
                    conn,
                    "deep_manual_request",
                    {
                        "run_dir": stored_path(fast.run_dir),
                        "strategy_id": fast.strategy_id,
                        "cik": comp.cik,
                        "ticker": comp.ticker,
                        "combined": comp.combined,
                        "ten_k_status": (comp.record.get("ten_k_check") or {}).get("status", ""),
                        "source": "review",
                        "requested_at": _now(),
                    },
                    ["run_dir", "cik"],
                )
                conn.commit()
            companies.append(comp)
        if blocked_msgs and not companies:
            raise SystemExit("; ".join(blocked_msgs))
        for msg in blocked_msgs:
            logger.warning(msg)
    else:
        companies = list(fast.deep_selected())
        manual_rows = conn.execute(
            "SELECT cik FROM deep_manual_request WHERE run_dir=?",
            (stored_path(fast.run_dir),),
        ).fetchall()
        seen = {c.cik for c in companies}
        for mr in manual_rows:
            if mr["cik"] not in seen and mr["cik"] in fast.companies:
                companies.append(fast.companies[mr["cik"]])
                seen.add(mr["cik"])
        from src.state import fast_entry_veto

        today = date.today().isoformat()
        companies = [company for company in companies if not fast_entry_veto(conn, company.cik, fast.strategy_id, today)]
        if not companies:
            return {}

    run_id = _register(conn, fast, companies)
    exec_mode = llm.mode(conn)
    logger.info(f"DEEP: {len(companies)} empresas de {fast.run_dir.name} (corte {fast.data_cutoff}, modo: {exec_mode})")
    industry_rows = _industry_rows(fast.run_dir, fast.data_cutoff)
    out = {}
    from src.deep.current import latest_for_mode
    from src.financials import store as fin_store

    for comp in companies:
        logger.info(f"{comp.ticker} ({comp.name})")
        if exec_mode == "mechanical":
            prev_llm = latest_for_mode(conn, comp.cik, fast.strategy_id, "llm", cutoff=fast.data_cutoff)
            if prev_llm:
                cf_chk = fin_store.load(comp.cik, fast.data_cutoff)
                cur_facts = _facts_as_of(conn, cf_chk, [], fast.data_cutoff)
                llm_facts = prev_llm["facts_as_of"] or prev_llm["cutoff"] or ""
                if cur_facts <= llm_facts:
                    logger.info(
                        f"  {comp.ticker}: ya tiene análisis con LLM (#{prev_llm['id']}, datos al {llm_facts}); "
                        "sin resultados nuevos no se sustituye por uno mecánico."
                    )
                    out[comp.ticker] = "kept-llm"
                    continue
        from src.deep.current import current_analysis

        before = current_analysis(conn, comp.cik, fast.strategy_id)
        try:
            out[comp.ticker] = analyse(conn, fast, run_id, comp, online, industry_rows)
            after = current_analysis(conn, comp.cik, fast.strategy_id) if out[comp.ticker] == "done" else None
            if after is not None and before is not None and int(after["id"]) != int(before["id"]):
                # A newer analysis of an already analysed pair (new FAST cut or a resumed review)
                _close_review(conn, comp.cik, fast.strategy_id, int(after["id"]), str(after["cutoff"]), exec_mode)
        except llm.Unavailable as e:
            logger.warning(f"  {comp.ticker}: sin LLM ({str(e)[:200]}). Sigue con la siguiente.")
            out[comp.ticker] = "llm-unavailable"
    _finish_waiting_reconciliations(conn)
    n = llm.pending() if llm.is_llm_enabled(conn) else 0
    if n:
        logger.info(f"{n} peticiones esperan respuesta en {llm.queue_dir()} (skill deep-llm); después, vuelve a lanzar.")
    return out


def in_progress(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """Unfinished analyses per (CIK, strategy), delegated to the single current-analysis module."""
    from src.deep.current import in_progress_analyses
    return in_progress_analyses(conn)


def resume(online: bool = True) -> Dict[str, str]:
    """Continues every analysis in progress. Analyses started in LLM mode stay paused when the
    configuration is in mechanical mode (never downgraded to mechanical)."""
    conn = connect()
    try:
        todo = in_progress(conn)
    finally:
        conn.close()
    out: Dict[str, str] = {}
    by_run: Dict[str, List[str]] = {}
    for a in todo:
        tk = a["ticker"] or a["cik"]
        if a.get("paused_needs_llm"):
            logger.info(f"  {tk} ({a['strategy_id']}): análisis con LLM en pausa en etapa '{a['stage']}' (activa el modo LLM en Ajustes para continuar).")
            out[tk] = "paused-needs-llm"
            continue
        if a.get("failure"):
            logger.info(f"  {tk} ({a['strategy_id']}): análisis con error en '{a['failure'].get('stage')}' "
                        f"({a['failure'].get('reason')}); se salta. Relánzalo desde su ficha o cancélalo en DEEP.")
            out[tk] = "failed"
            continue
        if a["cutoff"] == a["data_cutoff"]:
            by_run.setdefault(a["run_dir"], []).append(a["cik"])
        else:
            res = review(only=[tk], strategy=a["strategy_id"], cutoff=a["cutoff"], online=online)
            out.update({k: info["stage"] for k, info in res.items()})
    for run_dir, ciks in by_run.items():
        rdir = resolve_path(run_dir)
        if rdir.is_dir():
            out.update(run(str(rdir), only=ciks, online=online))
            continue
        # The FAST cut folder was pruned from data/runs/: say so instead of skipping in silence.
        for a in todo:
            if a["run_dir"] == run_dir and a["cik"] in ciks:
                tk = a["ticker"] or a["cik"]
                logger.info(f"  {tk} ({a['strategy_id']}): su corte FAST ({Path(str(run_dir)).name}) ya no está en disco; "
                            "lanza DEEP desde el último corte FAST para analizarla de nuevo.")
                out[tk] = "fast-run-missing"
    conn = connect()
    try:
        _finish_waiting_reconciliations(conn)
    finally:
        conn.close()
    return out


def _latest_fast_for_strategy(conn: sqlite3.Connection, strategy_id: str, cutoff: str) -> Tuple[Optional[FastRun], Optional[int]]:
    """Finds the most recent FAST run on disk for `strategy_id`, plus its `fast_run.id` in SQLite."""
    from src.deep.config import default_profile
    from src.screening.config.settings import settings as _settings

    sid = (strategy_id or default_profile().get("strategy_id") or "").strip().upper().replace("-", "_")
    row = conn.execute(
        "SELECT id, run_dir FROM fast_run WHERE UPPER(strategy_id)=? AND data_cutoff<=? AND is_control=0 "
        "AND instr(lower(run_dir),'control_')=0 ORDER BY data_cutoff DESC, id DESC LIMIT 1",
        (sid, cutoff),
    ).fetchone()
    if row:
        rdir = resolve_path(row["run_dir"])
        if (rdir / "company_scores.json").is_file():
            fr = read_fast_run(str(rdir))
            if fr.data_cutoff <= cutoff and fr.strategy_id.upper() == sid:
                return fr, int(row["id"])

    # Fallback: scan data/runs for matching strategy
    rroot = _settings.DATA_DIR / "runs"
    if rroot.is_dir():
        cands = []
        for p in sorted(rroot.iterdir(), reverse=True):
            if (p / "company_scores.json").is_file() and "control_" not in p.name.lower():
                try:
                    fr = read_fast_run(str(p))
                    meta = json.loads((p / "run.json").read_text(encoding="utf-8"))
                    if fr.strategy_id.upper() == sid and fr.data_cutoff <= cutoff and not meta.get("universe_limit"):
                        cands.append(fr)
                except (OSError, ValueError, KeyError):
                    continue
        if cands:
            cands.sort(key=lambda x: x.data_cutoff, reverse=True)
            fr = cands[0]
            rid = _register(conn, fr, [])
            return fr, rid
    return None, None


def _synthetic_company_result(comp_meta: Dict[str, str], strategy_id: str) -> FastCompanyResult:
    from types import MappingProxyType

    return FastCompanyResult(
        cik=comp_meta["cik"],
        ticker=comp_meta["ticker"],
        name=comp_meta["name"],
        quality=None,
        quality_before_penalties=None,
        pillars=MappingProxyType({}),
        penalties=(),
        valuation=None,
        combined=None,
        rank=None,
        deep_selected=False,
        gate="manual",
        selection_reason=f"Revisión DEEP solicitada desde seguimiento ({strategy_id})",
        classification=MappingProxyType({"industry": comp_meta.get("industry_ff12") or ""}),
        record=MappingProxyType({"cik": comp_meta["cik"], "ticker": comp_meta["ticker"], "sic": comp_meta.get("sic", "")}),
    )


def _numeric_triggers() -> List[str]:
    from src.monitoring.config import load as monitoring_cfg
    return list(monitoring_cfg()["triggers"]["resolvable_without_llm"])


def _finish_waiting_reconciliations(conn: sqlite3.Connection) -> int:
    """A reconciliation left waiting for the assistant is asked again by the next pass of any DEEP step, so
    the answer is picked up even when the analysis finished in an earlier pass (resume, new FAST cut).
    Only for the current analysis of its pair; the stored answer is reused at no cost. Returns how many."""
    if not llm.is_llm_enabled(conn):
        return 0
    from src.deep import reconcile as REC
    from src.deep.current import current_analysis

    rows = conn.execute(
        "SELECT r.prev_analysis_id, r.new_analysis_id, a.cik, a.strategy_id FROM analysis_reconciliation r "
        "JOIN analysis a ON a.id = r.new_analysis_id WHERE r.status = 'waiting'"
    ).fetchall()
    n = 0
    for r in rows:
        cur = current_analysis(conn, r["cik"], r["strategy_id"])
        if cur is None or int(cur["id"]) != int(r["new_analysis_id"]):
            continue
        REC.reconcile(conn, int(r["new_analysis_id"]), prev_analysis_id=int(r["prev_analysis_id"]), run_llm=True)
        n += 1
    return n


def _close_review(conn: sqlite3.Connection, cik: str, sid: str, new_aid: int, cut: str, exec_mode: str,
                  run_reconcile_llm: bool = True) -> Tuple[Optional[Dict[str, Any]], int]:
    """A finished analysis that replaces an earlier one of its pair (blind review, new FAST cut or a
    resumed review): differential reconciliation with the previous LLM analysis and closing of the
    open triggers up to its cutoff. Without LLM, or with incomplete document evidence, only the
    numeric triggers close; the ones that need reading documents stay open."""
    from src.deep import reconcile as REC
    from src.monitoring.triggers import resolve_triggers_for_analysis, reviewed_bodies

    if exec_mode == "mechanical":
        return None, resolve_triggers_for_analysis(conn, cik, sid, new_aid, cut, _numeric_triggers())
    rec_info = REC.reconcile(conn, new_aid, run_llm=run_reconcile_llm)
    evidence = conn.execute("SELECT content FROM result WHERE analysis_id=? AND name='evidence'", (new_aid,)).fetchone()
    coverage = json.loads(evidence["content"]) if evidence else {}
    incomplete = not coverage.get("documents") or coverage.get("missing")
    resolved = resolve_triggers_for_analysis(conn, cik, sid, new_aid, cut, _numeric_triggers() if incomplete else None,
                                             reviewed_8k=reviewed_bodies(coverage))
    return rec_info, resolved


def _review_without_llm(conn: sqlite3.Connection, cik: str, ticker: str, sid: str, aid: int,
                        cut: str) -> Dict[str, Any]:
    """«Revisar DEEP» without LLM on a company with an LLM analysis: the deterministic follow-up
    (rules, milestones, path, price and alert level) keeps its thesis and scenarios; only the numeric
    alerts close, the ones that need reading documents (8-K, leadership, activists, insiders) stay."""
    logger.info("Revisar DEEP sin LLM: %s (%s) — seguimiento del análisis #%s", ticker, sid, aid)
    tracking.check(conn, cut, only=[ticker], strategy=sid)
    from src.monitoring.triggers import resolve_triggers_for_analysis
    n = resolve_triggers_for_analysis(conn, cik, sid, aid, cut, _numeric_triggers())
    return {"stage": "check", "strategy_id": sid, "cutoff": cut, "analysis_id": aid,
            "reconciliation_status": None, "prev_analysis_id": None, "triggers_resolved": n}


def review(
    only: List[str],
    strategy: Optional[str] = None,
    cutoff: Optional[str] = None,
    online: bool = True,
    force: bool = False,
    run_reconcile_llm: bool = True,
    reread: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """Blind «Revisar DEEP» + differential reconciliation for one or more companies.

    1. Refreshes per-company SEC companyfacts JSON & market price when `online=True`.
    2. Executes `analyse()` completely BLIND on `cutoff` (never passing the previous analysis).
    3. Once finished (`stage='done'`), runs `reconcile.reconcile()` against the prior finished
       analysis for `(cik, strategy_id)` and resolves open monitoring triggers up to `cutoff`.
    """
    from datetime import date as _date
    from src.financials import store as fin_store
    from src.portfolio.market import fetch_market_batch, resolve_us_company
    from src.portfolio.store import _default_strategy_for_cik, normalize_strategy_id

    cut = (cutoff or _date.today().isoformat())[:10]
    _date.fromisoformat(cut)
    conn = connect()
    out: Dict[str, Dict[str, Any]] = {}
    industry_cache: Dict[str, Dict[str, Any]] = {}

    try:
        for token in [o.strip() for o in only if o and o.strip()]:
            comp_meta = resolve_us_company(conn, token)
            cik = comp_meta["cik"]
            ticker = comp_meta["ticker"]
            sid = normalize_strategy_id(strategy) if strategy else _default_strategy_for_cik(conn, cik)
            if sid == "UNASSIGNED":
                from src.deep.config import default_profile

                sid = (default_profile().get("strategy_id") or "").strip().upper()

            fast, run_id = _latest_fast_for_strategy(conn, sid, cut)
            if fast is None or run_id is None:
                raise SystemExit(f"No existe ningún corte FAST disponible para la estrategia {sid}.")

            try:
                comp = fast.get(cik)
            except KeyError:
                comp = _synthetic_company_result(comp_meta, sid)

            if online:
                try:
                    fin_store.fetch_companyfacts_single(cik)
                except Exception as exc:
                    logger.warning("No se pudo actualizar companyfacts de %s (%s): %s", ticker, cik, exc)
                try:
                    fetch_market_batch([ticker], cut, online=True, force_refresh=False)
                except Exception as exc:
                    logger.warning("No se pudo actualizar precio reciente de %s: %s", ticker, exc)

            # Ensure company row is up to date
            upsert(
                conn,
                "company",
                {"cik": cik, "ticker": ticker, "name": comp.name, "sic": comp.record.get("sic") or comp_meta.get("sic"),
                 "industry": comp.classification.get("industry") or comp_meta.get("industry_ff12")},
                ["cik"],
            )
            conn.commit()

            rdir_key = str(fast.run_dir)
            if rdir_key not in industry_cache:
                industry_cache[rdir_key] = _industry_rows(fast.run_dir, fast.data_cutoff)

            from src.deep.current import current_analysis, latest_for_mode, pending_llm_triggers

            exec_mode = llm.mode(conn)
            if exec_mode == "mechanical":
                prev_llm = latest_for_mode(conn, cik, sid, "llm", cutoff=cut)
                if prev_llm:
                    cf_chk = fin_store.load(cik, cut)
                    cur_facts = _facts_as_of(conn, cf_chk, [], cut)
                    llm_facts = prev_llm["facts_as_of"] or prev_llm["cutoff"] or ""
                    if cur_facts <= llm_facts:
                        # Same financial results: LLM analysis stays current; run deterministic numeric follow-up.
                        out[ticker] = _review_without_llm(conn, cik, ticker, sid, int(prev_llm["id"]), cut)
                        out[ticker]["needs_llm_review"] = bool(pending_llm_triggers(conn, cik, sid))
                        continue
                    logger.info(
                        "Nuevos resultados (%s > %s) para %s (%s) en modo mecánico: "
                        "el nuevo análisis mecánico sustituirá al LLM #%s como vigente.",
                        cur_facts, llm_facts, ticker, sid, prev_llm["id"],
                    )

            logger.info("Revisar DEEP a ciegas (%s): %s (%s) a corte %s...", exec_mode, ticker, sid, cut)
            try:
                stage_res = analyse(
                    conn, fast, run_id, comp, online, industry_cache[rdir_key],
                    cutoff_override=cut, force_new=force, reread=reread,
                )
            except llm.Unavailable as e:
                logger.warning("  %s: sin LLM (%s).", ticker, str(e)[:200])
                out[ticker] = {"stage": "llm-unavailable", "strategy_id": sid, "cutoff": cut}
                continue

            rec_info = None
            new_aid = None
            resolved_cnt = 0
            if stage_res == "done":
                arow = current_analysis(conn, cik, sid, cutoff=cut, mode=exec_mode)
                if arow:
                    new_aid = int(arow["id"])
                    rec_info, resolved_cnt = _close_review(conn, cik, sid, new_aid, cut, exec_mode, run_reconcile_llm)

            out[ticker] = {
                "stage": stage_res,
                "mode": exec_mode,
                "strategy_id": sid,
                "cutoff": cut,
                "analysis_id": new_aid,
                "reconciliation_status": rec_info["status"] if rec_info else None,
                "prev_analysis_id": rec_info["prev_analysis_id"] if rec_info else None,
                "triggers_resolved": resolved_cnt,
                "needs_llm_review": bool(pending_llm_triggers(conn, cik, sid)),
            }

        n = llm.pending() if llm.is_llm_enabled(conn) else 0
        if n:
            logger.info(f"{n} peticiones esperan respuesta en {llm.queue_dir()} (skill deep-llm); después, vuelve a lanzar.")
        return out
    finally:
        conn.close()
