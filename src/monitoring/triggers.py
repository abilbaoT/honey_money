"""Deterministic monitoring trigger engine for active Portfolio and Watchlist companies (zero LLM).

Detects objective, verifiable material events from SEC EDGAR, Form 4 insiders, deterministic
`deep check` (Layer 1 + Layer 2), relative drawdown vs SPY and DEEP age, storing idempotent rows
in `monitoring_event` and recommending «Revisar DEEP» when any configured threshold is met.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import logging
import math
import re
import sqlite3
from typing import Any, Dict, List, Optional, Sequence, Tuple
import xml.etree.ElementTree as ET

import pandas as pd

from src.db import upsert
from src.deep import documents as D
from src.deep import fmt as F
from src.deep import insiders as INS
from src.deep import signals as S
from src.deep import tracking as TRK
from src.deep.collect import ARCHIVES, _get, cache_dir, filings as sec_filings
from src.financials import store as fin_store
from src.monitoring.config import load as load_cfg
from src.monitoring.holding import HoldingState, transition

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_items(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str):
        return [x.strip() for x in raw.split(",") if x.strip()]
    return []


def tracked_targets(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """Active Portfolio positions + active Watchlist items, deduplicated by (cik, strategy_id).

    If a `(cik, strategy_id)` is in both Portfolio and Watchlist, `in_portfolio=True` takes precedence
    for stricter freshness thresholds while preserving `in_watchlist=True`.
    """
    by_pair: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for row in conn.execute(
        "SELECT cik, ticker, name, strategy_id, opened_at FROM portfolio_position WHERE status='open'"
    ).fetchall():
        sid = row["strategy_id"] or ""
        key = (row["cik"], sid)
        by_pair[key] = {
            "cik": row["cik"],
            "ticker": str(row["ticker"]).upper(),
            "name": row["name"] or row["ticker"],
            "strategy_id": sid,
            "in_portfolio": True,
            "in_watchlist": False,
            "since": row["opened_at"],
        }
    for row in conn.execute(
        "SELECT cik, ticker, name, strategy_id, added_at FROM watchlist_item WHERE status='active'"
    ).fetchall():
        sid = row["strategy_id"] or ""
        key = (row["cik"], sid)
        if key in by_pair:
            by_pair[key]["in_watchlist"] = True
        else:
            by_pair[key] = {
                "cik": row["cik"],
                "ticker": str(row["ticker"]).upper(),
                "name": row["name"] or row["ticker"],
                "strategy_id": sid,
                "in_portfolio": False,
                "in_watchlist": True,
                "since": (row["added_at"] or "")[:10],
            }
    return sorted(by_pair.values(), key=lambda x: (not x["in_portfolio"], x["ticker"], x["strategy_id"]))


def latest_done_analysis(
    conn: sqlite3.Connection,
    cik: str,
    strategy_id: str,
    cutoff: Optional[str] = None,
) -> Optional[sqlite3.Row]:
    from src.deep.current import current_analysis

    if not strategy_id or strategy_id in ("UNASSIGNED", "EXTERNAL"):
        return None
    return current_analysis(conn, cik, strategy_id, cutoff=cutoff, exclude_controls=True)


def pair_event_sql(alias: str = "", include_resolved: bool = False) -> str:
    """SQL condition «this event applies to the strategy `?`» (bind the upper-case strategy id 3 times,
    or 2 with `include_resolved`). A company-level event (`strategy_id=''`) of a company analysed under
    several strategies lists in its payload the strategies whose DEEP predates it (`strategies`, all of
    them when absent) and those whose review already closed it (`resolved_strategies`)."""
    p = f"{alias}." if alias else ""
    cond = (
        f"(UPPER({p}strategy_id) = ? OR ({p}strategy_id = '' AND "
        f"(json_type({p}payload_json, '$.strategies') IS NULL OR EXISTS "
        f"(SELECT 1 FROM json_each({p}payload_json, '$.strategies') WHERE value = ?))"
    )
    if not include_resolved:
        cond += (
            f" AND NOT EXISTS (SELECT 1 FROM json_each({p}payload_json, '$.resolved_strategies') WHERE value = ?)"
        )
    return cond + "))"


def pair_event_params(strategy_id: Optional[str], include_resolved: bool = False) -> Tuple[str, ...]:
    sid = str(strategy_id or "").strip().upper()
    return (sid,) * (2 if include_resolved else 3)


def event_applies(ev: Dict[str, Any], strategy_id: Optional[str]) -> bool:
    """Python twin of `pair_event_sql` for rows already loaded with their `payload_json`."""
    sid = str(strategy_id or "").strip().upper()
    ev_sid = str(ev.get("strategy_id") or "").strip().upper()
    if ev_sid:
        return ev_sid == sid
    try:
        pl = json.loads(ev.get("payload_json") or "{}")
    except (TypeError, ValueError):
        pl = {}
    scope = pl.get("strategies")
    return (scope is None or sid in scope) and sid not in (pl.get("resolved_strategies") or [])


def pending_strategies(ev: Dict[str, Any]) -> List[str]:
    """Strategies still to review a shared company event (empty for a strategy event or an old row)."""
    if ev.get("strategy_id"):
        return [str(ev["strategy_id"]).upper()]
    try:
        pl = json.loads(ev.get("payload_json") or "{}")
    except (TypeError, ValueError):
        return []
    done = set(pl.get("resolved_strategies") or [])
    return [s for s in (pl.get("strategies") or []) if s not in done]


def _scope_company_event(ev: Dict[str, Any], deep_cutoffs: Dict[str, str], known_date: str) -> Dict[str, Any]:
    """Assigns a company-level event (8-K, 13D, Form 4) to the strategies whose DEEP was made before
    the filing: one strategy → its own event; several → one shared event that each strategy's review
    closes separately; none → context only (every analysis already read it)."""
    applicable = sorted(s for s, cut in deep_cutoffs.items() if cut and str(cut) < known_date)
    return _assign_scope(ev, applicable)


def _assign_scope(ev: Dict[str, Any], applicable: List[str]) -> Dict[str, Any]:
    if not ev.get("recommends_deep"):
        ev["strategy_id"] = ""
        return ev
    if not applicable:
        ev.update({"strategy_id": "", "recommends_deep": False, "severity": "context"})
    elif len(applicable) == 1:
        ev["strategy_id"] = applicable[0]
    else:
        ev["strategy_id"] = ""
        ev["payload"] = {**(ev.get("payload") or {}), "strategies": applicable}
    return ev


def reviewed_bodies(coverage: Dict[str, Any]) -> set[str]:
    """An earnings exhibit or outlook from the same filing cannot settle a body alert."""
    empty = set(coverage.get("confirmed_empty") or [])
    return {doc["accession"] for key, doc in (coverage.get("reading") or {}).items()
            if doc.get("section") == "BODY" and doc.get("accession")
            and (doc.get("confirmed") or key in empty) and key not in (coverage.get("missing") or [])}


def record_event(conn: sqlite3.Connection, ev: Dict[str, Any]) -> bool:
    """Idempotently inserts or refreshes a monitoring event without overwriting user decisions."""
    from src import state as _st

    _st.ensure_company(conn, ev["cik"], ev.get("ticker", ""))
    existing = conn.execute(
        "SELECT id, status, payload_json FROM monitoring_event WHERE dedup_key=?",
        (ev["dedup_key"],),
    ).fetchone()
    pl = dict(ev.get("payload") or {})
    if existing is not None:
        # A strategy whose review already closed a shared event keeps it closed when it is detected again
        done = (json.loads(existing["payload_json"] or "{}") or {}).get("resolved_strategies")
        if done:
            pl["resolved_strategies"] = done
    payload = json.dumps(pl, ensure_ascii=False, default=str)
    if existing is None:
        conn.execute(
            "INSERT INTO monitoring_event "
            "(cik, strategy_id, ticker, event_type, severity, source, event_date, detected_at, dedup_key, "
            " title, detail, payload_json, url, recommends_deep, status) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                ev["cik"], ev.get("strategy_id", ""), ev["ticker"], ev["event_type"],
                ev["severity"], ev["source"], ev["event_date"], _now(), ev["dedup_key"],
                ev["title"], ev.get("detail", ""), payload, ev.get("url", ""),
                1 if ev.get("recommends_deep") else 0, "unread",
            ),
        )
        return True
    recovered = (ev["event_type"] == "sec_8k_context" and not pl.get("unread_body")
                 and (json.loads(existing["payload_json"] or "{}") or {}).get("unread_body"))
    if existing["status"] == "unread" or recovered:
        conn.execute(
            "UPDATE monitoring_event SET event_type=?, severity=?, strategy_id=?, event_date=?, title=?, detail=?, "
            "payload_json=?, url=?, recommends_deep=? WHERE id=?",
            (
                ev["event_type"], ev["severity"], ev.get("strategy_id", ""), ev["event_date"], ev["title"],
                ev.get("detail", ""), payload, ev.get("url", ""), 1 if ev.get("recommends_deep") else 0,
                existing["id"],
            ),
        )
    return False


def localize_event(ev: Dict[str, Any]) -> Dict[str, Any]:
    """Title and detail of a stored event in the active language, rebuilt from its structured payload for the
    SEC filing types that carry one; free prose (older events, assistant text) is kept as written."""
    from src import i18n

    d = dict(ev)
    try:
        pl = json.loads(d.get("payload_json") or "{}") or {}
    except (TypeError, ValueError):
        return d
    form, tk, fdate, acc = pl.get("form"), d.get("ticker") or "", d.get("event_date") or "", pl.get("accession") or ""
    if not form:
        return d
    labels = i18n.pick_map(load_cfg()["triggers"]["sec_events"], "item_labels")
    c = i18n.choose
    kind = d.get("event_type")
    if kind == "sec_context_filing":
        d["title"] = c(f"{tk}: {form} presentado (contexto)", f"{tk}: {form} filed (context)")
        d["detail"] = c(f"Presentado el {fdate} ante la SEC ({acc}). Solo contexto: no dispara revisión.",
                        f"Filed with the SEC on {fdate} ({acc}). Context only: it does not trigger a review.")
    elif kind == "sec_13d":
        d["title"] = c(f"{tk}: presentación de {form} (inversor activista > 5 %)", f"{tk}: {form} filed (activist investor > 5%)")
        d["detail"] = c(f"Presentado el {fdate} ante la SEC ({acc}). Revisar gobierno y asignación de capital.",
                        f"Filed with the SEC on {fdate} ({acc}). Review governance and capital allocation.")
    elif kind == "sec_8k_critical" and pl.get("critical_items"):
        crit = pl["critical_items"]
        d["title"] = c(f"{tk}: {form} crítico — ítem {', '.join(crit)}", f"{tk}: critical {form} — item {', '.join(crit)}")
        d["detail"] = c("Presentado el ", "Filed on ") + f"{fdate}: " + ", ".join(f"{it} ({labels.get(it, it)})" for it in crit) + "."
    elif kind == "sec_8k_leadership" and "points" in pl:
        d["title"] = c(f"{tk}: relevo en alta dirección (CEO/CFO) en {form} 5.02",
                       f"{tk}: executive change (CEO/CFO) in {form} 5.02")
        d["detail"] = c(f"Presentado el {fdate}", f"Filed on {fdate}") + f" ({acc}). " + (pl.get("leadership_detail") or "")
    elif kind == "sec_8k_context" and pl.get("recovered"):
        d["title"] = c(f"{tk}: {form} 5.02 leído", f"{tk}: {form} 5.02 read")
    elif kind == "sec_8k_context" and pl.get("unread_body"):
        d["title"] = c(f"{tk}: {form} 5.02 pendiente de lectura (cambio en dirección o consejo)",
                       f"{tk}: {form} 5.02 awaiting reading (executive or board change)")
        d["detail"] = c(
            f"Presentado el {fdate} (ítems {', '.join(pl.get('items') or [])}). No se pudo leer el texto; se intentará "
            "de nuevo en la próxima actualización.",
            f"Filed on {fdate} (items {', '.join(pl.get('items') or [])}). The text could not be read; it will be read "
            "again on the next update.")
    elif kind == "sec_8k_context" and pl.get("items"):
        items = ", ".join(labels.get(it, it) for it in pl["items"])
        d["title"] = c(f"{tk}: {form} informativo ({items})", f"{tk}: {form} for information ({items})")
        d["detail"] = c(f"Presentado el {fdate}. Solo contexto.", f"Filed on {fdate}. Context only.")
        if pl.get("leadership_detail"):
            d["detail"] += " " + pl["leadership_detail"]
    return d


def _sec_filing_url(cik: str, accession: str, primary: str = "") -> str:
    acc_nodash = accession.replace("-", "")
    if primary:
        return f"{ARCHIVES}/{int(cik)}/{acc_nodash}/{primary.split('/')[-1]}"
    return f"{ARCHIVES}/{int(cik)}/{acc_nodash}/{accession}-index.html"


def _fetch_8k_body(cik: str, row: Dict[str, Any], online: bool) -> str:
    acc = row["accessionNumber"]
    primary = (row.get("primaryDocument") or "").split("/")[-1]
    if not primary:
        return ""
    folder = cache_dir() / "filings" / acc
    dest = folder / primary
    if not dest.is_file() and not online:
        return ""
    raw = _get(f"{ARCHIVES}/{int(cik)}/{acc.replace('-', '')}/{primary}", dest)
    if not raw:
        return ""
    return D.html_to_text(raw.decode("utf-8", errors="replace"))


def _classify_insider_role(tx: Dict[str, Any], ins_cfg: Dict[str, Any]) -> str:
    if tx.get("is_officer"):
        title = tx.get("title") or ""
        is_sub = bool(re.search(ins_cfg["subsidiary_exclude_pattern"], title, re.I))
        if not is_sub and (
            re.search(ins_cfg["ceo_pattern"], title, re.I)
            or re.search(ins_cfg["cfo_pattern"], title, re.I)
        ):
            return "ceo_cfo"
        return "officer"
    if tx.get("is_director"):
        return "director"
    return "other"


def _evaluate_insiders_for_cik(
    cik: str,
    ticker: str,
    rows: Sequence[Dict[str, Any]],
    cutoff: str,
    since_cutoff: str,
    online: bool,
    cfg: Dict[str, Any],
    form4_fetcher=None,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Evaluates Form 4 discretionary sales and open-market buys for one company."""
    ins_cfg = cfg["triggers"]["insiders"]
    win_days = int(ins_cfg["aggregation_window_days"])
    lookback_start = (date.fromisoformat(cutoff) - timedelta(days=int(ins_cfg["initial_lookback_days"]))).isoformat()
    effective_start = max(since_cutoff, lookback_start) if since_cutoff else lookback_start

    f4_rows = [
        r for r in rows
        if r.get("form") == "4" and effective_start <= r.get("filingDate", "") <= cutoff
    ]
    latest_f4_date = max((r["filingDate"] for r in f4_rows), default=None)

    txs: List[Dict[str, Any]] = []
    fetcher = form4_fetcher or INS._form4_raw
    for r in f4_rows:
        raw = fetcher(cik, r, online)
        if not raw:
            continue
        try:
            txs.extend(INS.parse_form4_detailed(raw, filing_date=r["filingDate"], accession=r["accessionNumber"]))
        except ET.ParseError:
            logger.warning("Form 4 %s unreadable for %s", r.get("accessionNumber"), ticker)

    if not txs:
        return [], latest_f4_date

    # Every alert covers one 30-day window. Windows end at each trade date, so a run after a gap still
    # sees each window, and sales more than 30 days apart never add up; the latest window wins a dedup key.
    def _tx_day(t: Dict[str, Any]) -> str:
        return t["date"] or t["filing_date"]

    by_key: Dict[str, Dict[str, Any]] = {}
    for anchor in sorted({_tx_day(t) for t in txs if t["code"] in ("S", "P")}):
        win_start = (date.fromisoformat(anchor[:10]) - timedelta(days=win_days)).isoformat()
        window = [t for t in txs if win_start <= _tx_day(t) <= anchor]
        for ev in _insider_window_events(cik, ticker, window, ins_cfg, win_days):
            by_key[ev["dedup_key"]] = ev
    return list(by_key.values()), latest_f4_date


def _insider_window_events(
    cik: str,
    ticker: str,
    recent_txs: Sequence[Dict[str, Any]],
    ins_cfg: Dict[str, Any],
    win_days: int,
) -> List[Dict[str, Any]]:
    """Discretionary sales (individual and cluster) and open-market buys of one 30-day window."""
    events: List[Dict[str, Any]] = []

    # 1. Discretionary open-market sales (`code == 'S'` and not 10b5-1) aggregated by owner in 30d window
    sales_by_owner: Dict[str, Dict[str, Any]] = {}
    for t in recent_txs:
        if t["code"] != "S" or t["planned"]:
            continue
        role = _classify_insider_role(t, ins_cfg)
        oid = t["owner_id"] or t["owner"]
        agg = sales_by_owner.setdefault(oid, {
            "owner": t["owner"],
            "title": t["title"],
            "role": role,
            "value": 0.0,
            "shares": 0.0,
            "latest_date": t["date"] or t["filing_date"],
            "latest_filing": t["filing_date"],
            "accessions": [],
            "buckets": {},
        })
        agg["value"] += t["value"]
        agg["shares"] += t["shares"]
        if (t["date"] or t["filing_date"]) > agg["latest_date"]:
            agg["latest_date"] = t["date"] or t["filing_date"]
        if t["filing_date"] > agg["latest_filing"]:
            agg["latest_filing"] = t["filing_date"]
        if t["accession"] and t["accession"] not in agg["accessions"]:
            agg["accessions"].append(t["accession"])
        # Track min post_shares per bucket (latest remaining stake) to compute cumulative % sold cleanly
        bkey = t["bucket"]
        bcur = agg["buckets"].get(bkey)
        if bcur is None:
            agg["buckets"][bkey] = {"sold": t["shares"], "post": t["post_shares"]}
        else:
            bcur["sold"] += t["shares"]
            if t["post_shares"] is not None:
                bcur["post"] = min(bcur["post"], t["post_shares"]) if bcur["post"] is not None else t["post_shares"]

    ceo_cfg = ins_cfg["ceo_cfo_sale"]
    off_cfg = ins_cfg["officer_sale"]
    clu_cfg = ins_cfg["cluster_officer_sale"]
    dir_min = float(ins_cfg["director_sale_context_min_usd"])

    officers_selling: List[Dict[str, Any]] = []
    for oid, agg in sales_by_owner.items():
        # Cumulative % sold across buckets with post_shares reported
        tot_sold_b = sum(b["sold"] for b in agg["buckets"].values() if b["post"] is not None)
        tot_post_b = sum(b["post"] for b in agg["buckets"].values() if b["post"] is not None)
        pct_sold = (tot_sold_b / (tot_sold_b + tot_post_b)) if (tot_sold_b + tot_post_b) > 0 else None
        agg["pct_sold"] = pct_sold
        val = agg["value"]
        role = agg["role"]
        pct_txt = f" ({pct_sold * 100:.1f} % de su paquete)" if pct_sold is not None else ""
        win_tag = agg["latest_filing"][:7]
        url = _sec_filing_url(cik, agg["accessions"][0]) if agg["accessions"] else ""

        if role in ("ceo_cfo", "officer") and val > 0:
            officers_selling.append(agg)

        if role == "ceo_cfo":
            hit_pct = pct_sold is not None and pct_sold >= float(ceo_cfg["min_pct_of_holdings"]) and val >= float(ceo_cfg["min_value_usd"])
            hit_abs = val >= float(ceo_cfg["absolute_value_usd"])
            if hit_pct or hit_abs:
                events.append({
                    "cik": cik, "ticker": ticker, "event_type": "insider_sale_ceo_cfo",
                    "severity": "trigger", "source": "insiders", "event_date": agg["latest_date"],
                    "dedup_key": f"ins_ceo_sale:{cik}:{oid}:{win_tag}",
                    "title": f"{ticker}: venta discrecional relevante de {agg['title']} ({F.usd(val)}{pct_txt})",
                    "detail": (
                        f"{agg['owner']} ({agg['title']}) vendió {F.usd(val)} fuera de plan 10b5-1 en {win_days} días "
                        f"hasta el {agg['latest_date']}{pct_txt}. Supera el umbral configurado para CEO/CFO."
                    ),
                    "payload": {"owner": agg["owner"], "title": agg["title"], "role": role,
                                "value_usd": round(val, 2), "pct_sold": round(pct_sold, 4) if pct_sold is not None else None,
                                "accessions": agg["accessions"]},
                    "url": url, "recommends_deep": True, "known_date": agg["latest_filing"],
                })
            elif val >= float(ceo_cfg["min_value_usd"]):
                events.append({
                    "cik": cik, "ticker": ticker, "event_type": "insider_sale_context",
                    "severity": "context", "source": "insiders", "event_date": agg["latest_date"],
                    "dedup_key": f"ins_ctx_sale:{cik}:{oid}:{win_tag}",
                    "title": f"{ticker}: venta discrecional menor de {agg['title']} ({F.usd(val)}{pct_txt})",
                    "detail": f"{agg['owner']} vendió {F.usd(val)} fuera de 10b5-1{pct_txt} (por debajo del umbral de revisión).",
                    "payload": {"owner": agg["owner"], "title": agg["title"], "role": role,
                                "value_usd": round(val, 2), "pct_sold": round(pct_sold, 4) if pct_sold is not None else None},
                    "url": url, "recommends_deep": False,
                })
        elif role == "officer":
            if pct_sold is not None and pct_sold >= float(off_cfg["min_pct_of_holdings"]) and val >= float(off_cfg["min_value_usd"]):
                events.append({
                    "cik": cik, "ticker": ticker, "event_type": "insider_sale_officer",
                    "severity": "trigger", "source": "insiders", "event_date": agg["latest_date"],
                    "dedup_key": f"ins_off_sale:{cik}:{oid}:{win_tag}",
                    "title": f"{ticker}: venta discrecional fuerte de directivo ({agg['title']}: {F.usd(val)}{pct_txt})",
                    "detail": (
                        f"{agg['owner']} ({agg['title']}) vendió {F.usd(val)} fuera de plan 10b5-1{pct_txt} "
                        f"en {win_days} días hasta el {agg['latest_date']}."
                    ),
                    "payload": {"owner": agg["owner"], "title": agg["title"], "role": role,
                                "value_usd": round(val, 2), "pct_sold": round(pct_sold, 4)},
                    "url": url, "recommends_deep": True, "known_date": agg["latest_filing"],
                })
        elif role == "director" and val >= dir_min:
            events.append({
                "cik": cik, "ticker": ticker, "event_type": "insider_sale_director",
                "severity": "context", "source": "insiders", "event_date": agg["latest_date"],
                "dedup_key": f"ins_dir_sale:{cik}:{oid}:{win_tag}",
                "title": f"{ticker}: venta discrecional de consejero no ejecutivo ({agg['owner']}: {F.usd(val)}{pct_txt})",
                "detail": (
                    f"Solo contexto (consejero no ejecutivo): {agg['owner']} vendió {F.usd(val)} fuera de plan 10b5-1{pct_txt}."
                ),
                "payload": {"owner": agg["owner"], "title": agg["title"], "role": role,
                            "value_usd": round(val, 2), "pct_sold": round(pct_sold, 4) if pct_sold is not None else None},
                "url": url, "recommends_deep": False,
            })

    # Cluster of >= 2 executive officers selling >= $1M in 30d. The same sales must not raise one alert
    # per person and another for the group: the individual alerts of its members fold into the cluster.
    if len(officers_selling) >= int(clu_cfg["min_officers"]):
        tot_cluster = sum(x["value"] for x in officers_selling)
        if tot_cluster >= float(clu_cfg["min_total_value_usd"]):
            names = ", ".join(f"{x['owner']} ({F.usd(x['value'])})" for x in sorted(officers_selling, key=lambda z: -z["value"])[:4])
            latest_dt = max(x["latest_date"] for x in officers_selling)
            members = {x["owner"] for x in officers_selling}
            folded = [e for e in events if e["event_type"] in _INDIVIDUAL_SALES and e["payload"]["owner"] in members]
            events[:] = [e for e in events if e not in folded]
            above = [f"{e['payload']['owner']} ({e['payload']['title']})" for e in folded if e["severity"] == "trigger"]
            above_txt = f" Supera por sí sola el umbral individual la venta de {', '.join(above)}." if above else ""
            events.append({
                "cik": cik, "ticker": ticker, "event_type": "insider_sale_cluster",
                "severity": "trigger", "source": "insiders", "event_date": latest_dt,
                "dedup_key": f"ins_cluster:{cik}:{latest_dt[:7]}",
                "title": f"{ticker}: {len(officers_selling)} directivos venden discrecionalmente ({F.usd(tot_cluster)})",
                "detail": f"Ventas fuera de 10b5-1 en {win_days} días hasta el {latest_dt}: {names}.{above_txt}",
                "payload": {"count": len(officers_selling), "total_value_usd": round(tot_cluster, 2),
                            "owners": [x["owner"] for x in officers_selling]},
                "url": _sec_filing_url(cik, officers_selling[0]["accessions"][0]) if officers_selling[0]["accessions"] else "",
                "recommends_deep": True,
                "known_date": max(x["latest_filing"] for x in officers_selling),
            })

    # 2. Open-market purchases (`code == 'P'`) -> positive context signal (especially useful for Watchlist)
    buy_min = float(ins_cfg["open_market_buy_min_usd"])
    buys_by_owner: Dict[str, Dict[str, Any]] = {}
    for t in recent_txs:
        if t["code"] != "P" or t["value"] <= 0:
            continue
        oid = t["owner_id"] or t["owner"]
        agg = buys_by_owner.setdefault(oid, {
            "owner": t["owner"], "title": t["title"], "value": 0.0, "shares": 0.0,
            "latest_date": t["date"] or t["filing_date"], "latest_filing": t["filing_date"],
            "accession": t["accession"],
        })
        agg["value"] += t["value"]
        agg["shares"] += t["shares"]
        if (t["date"] or t["filing_date"]) > agg["latest_date"]:
            agg["latest_date"] = t["date"] or t["filing_date"]
        if t["filing_date"] > agg["latest_filing"]:
            agg["latest_filing"] = t["filing_date"]
    for oid, agg in buys_by_owner.items():
        if agg["value"] >= buy_min:
            events.append({
                "cik": cik, "ticker": ticker, "event_type": "insider_buy",
                "severity": "positive", "source": "insiders", "event_date": agg["latest_date"],
                "dedup_key": f"ins_buy:{cik}:{oid}:{agg['latest_filing'][:7]}",
                "title": f"{ticker}: compra en mercado abierto de {agg['title'] or 'insider'} ({F.usd(agg['value'])})",
                "detail": f"Señal positiva de contexto: {agg['owner']} ({agg['title']}) compró {agg['shares']:,.0f} acciones ({F.usd(agg['value'])}) en mercado abierto.",
                "payload": {"owner": agg["owner"], "title": agg["title"], "value_usd": round(agg["value"], 2), "shares": agg["shares"]},
                "url": _sec_filing_url(cik, agg["accession"]) if agg["accession"] else "",
                "recommends_deep": False,
            })

    return events


_INDIVIDUAL_SALES = ("insider_sale_ceo_cfo", "insider_sale_officer", "insider_sale_context")


def _drop_folded_sales(conn: sqlite3.Connection, cluster: Dict[str, Any], window_days: int) -> int:
    """Deletes the unread individual alerts of the cluster's members in its window (recorded before the
    cluster existed, or by an older version): the same sales must count once."""
    start = (date.fromisoformat(cluster["event_date"][:10]) - timedelta(days=window_days)).isoformat()
    owners = set(cluster["payload"]["owners"])
    rows = conn.execute(
        f"SELECT id, payload_json FROM monitoring_event WHERE cik=? AND status='unread' AND event_date BETWEEN ? AND ? "
        f"AND event_type IN ({','.join('?' * len(_INDIVIDUAL_SALES))})",
        (cluster["cik"], start, cluster["event_date"], *_INDIVIDUAL_SALES),
    ).fetchall()
    ids = [r["id"] for r in rows if json.loads(r["payload_json"] or "{}").get("owner") in owners]
    conn.executemany("DELETE FROM monitoring_event WHERE id=?", [(i,) for i in ids])
    return len(ids)


def _price_on_or_before(
    df: Optional[pd.DataFrame], target_date: str, total_return: bool = True,
) -> Tuple[Optional[float], Optional[str]]:
    """Last close <= `target_date`: dividend-adjusted for relative returns, the traded close (on the
    current share basis) for prices compared with DEEP ceilings and entry zones."""
    if df is None or df.empty:
        return None, None
    sub = df[df["date"] <= target_date]
    if sub.empty:
        return None, None
    col = "adj_close" if total_return and "adj_close" in sub.columns else "close"
    return float(sub[col].iloc[-1]), str(sub["date"].iloc[-1])


def _relative_return(
    stock_df: Optional[pd.DataFrame],
    spy_df: Optional[pd.DataFrame],
    start_date: str,
    end_date: str,
) -> Optional[Dict[str, float]]:
    p0, d0 = _price_on_or_before(stock_df, start_date)
    p1, d1 = _price_on_or_before(stock_df, end_date)
    s0, _ = _price_on_or_before(spy_df, start_date)
    s1, _ = _price_on_or_before(spy_df, end_date)
    if not (p0 and p1 and s0 and s1 and p0 > 0 and s0 > 0 and d0 and d1 and d1 > d0):
        return None
    stock_ret = p1 / p0 - 1.0
    spy_ret = s1 / s0 - 1.0
    rel = (1.0 + stock_ret) / (1.0 + spy_ret) - 1.0
    return {
        "stock_ret": stock_ret,
        "spy_ret": spy_ret,
        "relative_ret": rel,
        "start_date": d0,
        "end_date": d1,
    }


def _strategy_config_map() -> Dict[str, Dict[str, Any]]:
    """Load strategy JSON configs via `strategy_registry` keyed by uppercase strategy_id."""
    from src.strategy_registry import all_strategies

    out: Dict[str, Dict[str, Any]] = {}
    for s in all_strategies(include_inactive=True):
        try:
            raw = json.loads(s.config_path.read_text(encoding="utf-8"))
            if s.strategy_id:
                out[s.strategy_id] = raw
        except Exception:
            continue
    return out


def _latest_fast_status_by_strategy(conn: sqlite3.Connection, cutoff: str) -> Dict[str, Dict[str, Any]]:
    """For each strategy_id, load latest FAST run's scored companies + filter decisions from SQLite."""
    try:
        runs = conn.execute(
            "SELECT id, run_name, strategy_id, data_cutoff, summary_json FROM fast_run "
            "WHERE is_control = 0 AND data_cutoff<=? ORDER BY data_cutoff DESC, id DESC", (cutoff,),
        ).fetchall()
        out: Dict[str, Dict[str, Any]] = {}
        for r in runs:
            verified_vprof = bool(json.loads(r["summary_json"] or "{}").get("vprof_verified"))
            sid = str(r["strategy_id"] or "").upper()
            if not sid or sid in out:
                continue
            rows = conn.execute(
                "SELECT * FROM fast_company_result WHERE fast_run_id = ?",
                (r["id"],),
            ).fetchall()
            scored_by_cik: Dict[str, Dict[str, Any]] = {}
            filter_by_cik: Dict[str, Dict[str, Any]] = {}
            for fr in rows:
                ck = str(fr["cik"]).zfill(10)
                if fr["passed_filter"]:
                    scored_by_cik[ck] = {
                        "cik": ck,
                        "ticker": fr["ticker"],
                        "quality": {"score": fr["quality"]},
                        "valuation": {"score": fr["valuation"], "profitable_score": (
                            fr["vprof"] if verified_vprof or fr["vprof"] != fr["valuation"] else None
                        )},
                        "selection": {"combined": fr["combined"], "gate": fr["gate"]},
                    }
                    filter_by_cik[ck] = {"cik": ck, "passed": True}
                else:
                    filter_by_cik[ck] = {
                        "cik": ck,
                        "passed": False,
                        "failure_type": fr["failure_type"],
                        "reasons": [x.strip() for x in (fr["failure_reasons"] or "").split(";") if x.strip()],
                    }
            out[sid] = {
                "cutoff": str(r["data_cutoff"] or ""),
                "run_name": str(r["run_name"] or ""),
                "scored": scored_by_cik,
                "filter": filter_by_cik,
            }
        return out
    except sqlite3.OperationalError:
        return {}


def _gate_text(plan: Dict[str, Any]) -> str:
    """The plan's deciding condition, pause and next unlock, appended to a technical alert."""
    g = plan.get("gate") or {}
    if not g.get("dominant"):
        return ""
    bits = [f"Decide hoy: {g['dominant']}" + (f" ({g['date']})" if g.get("date") else "")]
    if g.get("pause_cause"):
        bits.append(f"pausa: {g['pause_cause']}")
    if g.get("next_unlock"):
        bits.append(f"siguiente desbloqueo: {g['next_unlock']}")
    return " " + "; ".join(bits) + "."


def _check_technical_entry_levels(
    conn: sqlite3.Connection,
    cik: str,
    ticker: str,
    strategy_id: str,
    analysis_id: int,
    cur_price: Optional[float],
    cutoff: str,
    position_pct: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Checks automatically whether `cur_price` reached any proposed entry level/attractive range
    OR whether a pending entry tranche reached its expiry date while thesis and DEEP ceiling hold."""
    if cur_price is None or cur_price <= 0:
        return []
    from src.state import fast_entry_veto, freshness_config
    from src.technical.config import load as load_technical_config
    from src.technical.planner import evaluate_thesis_entry_gate

    if fast_entry_veto(conn, cik, strategy_id, cutoff):
        return []
    tcfg = load_technical_config()
    rev = conn.execute(
        "SELECT thesis_state, alert_level, alert_cause FROM review WHERE analysis_id=? AND cutoff<=? "
        "ORDER BY cutoff DESC, id DESC LIMIT 1", (analysis_id, cutoff),
    ).fetchone()
    if rev:
        gate = evaluate_thesis_entry_gate(
            rev["thesis_state"], rev["alert_level"], rev["alert_cause"], pending_review=False, cfg=tcfg
        )
        if gate["fundamental_blocked"]:
            return []
    tp = conn.execute(
        "SELECT id, cutoff, max_acceptable_price, plan_status, plan_json, profile_json FROM technical_plan "
        "WHERE cik = ? AND strategy_id = ? AND analysis_id = ? AND cutoff <= ? ORDER BY cutoff DESC, id DESC LIMIT 1",
        (cik, strategy_id, analysis_id, cutoff),
    ).fetchone()
    if tp is None or not tp["plan_json"]:
        return []
    if tp["max_acceptable_price"] is None:
        return []
    max_p = float(tp["max_acceptable_price"])
    if tp["profile_json"] and tp["profile_json"] != "{}":
        from src.portfolio.allocator import recompute_live_technical_plan

        live = recompute_live_technical_plan(
            conn, cik, strategy_id, cutoff, cur_price,
            portfolio_weight=position_pct, target_position_weight=1.0, price_date=cutoff,
        )
        plan = live["plan"]
        if not plan or live["analysis_id"] != analysis_id:
            return []
        max_p = plan["price_valuation_alignment"]["maximum_acceptable_price"]
    else:
        from src.technical.bridge import load_events
        from src.technical.planner import imminent_events

        if imminent_events(load_events(conn, cik, cutoff, tcfg), tcfg["planning"]["event_pause_sessions"]):
            return []
        try:
            plan = json.loads(tp["plan_json"])
        except (ValueError, TypeError):
            return []
    if plan.get("preferred_strategy") == "PULLBACK_ACCUMULATION":
        return []
    if cur_price > max_p or plan.get("plan_status", tp["plan_status"]) in (
        "REQUIRE_FUNDAMENTAL_REVIEW", "NO_VALID_ENTRY", "MONITOR_ONLY", "PAUSE_FOR_EVENT"
    ):
        return []

    # Check if the user ALREADY holds an open position for this CIK so we don't keep alerting on Tramo 1 / initial range
    open_pos = conn.execute(
        "SELECT id, strategy_id FROM portfolio_position WHERE cik=? AND status='open' LIMIT 1",
        (cik,),
    ).fetchone()
    has_open_position = open_pos is not None
    # Avoid firing duplicate initial-entry alert for a Watchlist copy of a CIK already held under another strategy
    if open_pos is not None and open_pos["strategy_id"] and open_pos["strategy_id"] != strategy_id:
        return []

    cutoff_d = date.fromisoformat(cutoff)
    plan_age = (cutoff_d - date.fromisoformat(tp["cutoff"])).days
    max_tech_days = int(freshness_config()["technical_max_days"])
    grace_days = int(tcfg["planning"].get("tranche_expiry_grace_days", 14))

    tranches = list(plan.get("tranches") or [])

    def _parse_iso(raw: Any) -> Optional[date]:
        if not raw:
            return None
        try:
            return date.fromisoformat(str(raw)[:10])
        except ValueError:
            return None

    has_active_expiry = False
    for tr in tranches:
        if tr.get("status") not in ("AVAILABLE", "PENDING"):
            continue
        if has_open_position and tr.get("type") == "INITIAL":
            continue
        exp_d = _parse_iso(tr.get("expiry_date"))
        if exp_d is not None and cutoff_d <= exp_d + timedelta(days=grace_days):
            has_active_expiry = True
            break

    if plan_age > max_tech_days and not has_active_expiry:
        return []

    _TRANCHE_LABELS = {
        "TRAMO_1_INICIAL": "Zona inicial",
        "TRAMO_1_POST_EVENTO": "Zona tras evento",
        "TRAMO_2_SOPORTE": "Soporte 1",
        "TRAMO_3_SOPORTE": "Soporte 2",
        "TRAMO_RESERVA": "Zona reserva",
    }
    tol = float(tcfg["planning"]["zone_hit_tolerance_pct"])
    hits: List[str] = []
    expired_tranches: List[Tuple[str, str, Dict[str, Any], date]] = []

    for tr in tranches:
        if tr.get("status") not in ("AVAILABLE", "PENDING"):
            continue
        if has_open_position and tr.get("type") == "INITIAL":
            continue
        if tr.get("type") == "PYRAMID" or tr.get("allocation_pct_of_target") == 0:
            continue
        tid = str(tr.get("id") or "zona")
        tlbl = _TRANCHE_LABELS.get(tid, tid.replace("TRAMO_SOPORTE_", "Soporte "))
        exp_d = _parse_iso(tr.get("expiry_date"))
        is_expired = exp_d is not None and exp_d <= cutoff_d <= exp_d + timedelta(days=grace_days)
        zone_eligible = (plan_age <= max_tech_days) or (exp_d is not None and cutoff_d <= exp_d + timedelta(days=grace_days))

        z = tr.get("zone")
        in_zone = False
        if zone_eligible and z and z.get("lower_bound") is not None and z.get("upper_bound") is not None:
            lo, hi = float(z["lower_bound"]), float(z["upper_bound"])
            if lo * (1.0 - tol) <= cur_price <= hi * (1.0 + tol):
                in_zone = True
                exp_note = f", plazo {exp_d.isoformat()}" if exp_d is not None else ""
                hits.append(f"{tlbl} ({F.price(lo)}–{F.price(hi)}{exp_note})")
        if is_expired and not in_zone:
            expired_tranches.append((tid, tlbl, tr, exp_d))

    align = plan.get("price_valuation_alignment") or {}
    att = align.get("attractive_range") or {}
    if not hits and plan_age <= max_tech_days and not has_open_position and att.get("low") is not None and att.get("high") is not None:
        if float(att["low"]) <= cur_price <= float(att["high"]):
            hits.append(f"rango atractivo ({F.price(att['low'])}–{F.price(att['high'])})")

    events: List[Dict[str, Any]] = []
    if hits:
        events.append({
            "cik": cik,
            "strategy_id": strategy_id,
            "ticker": ticker,
            "event_type": "technical_entry_level_hit",
            "severity": "positive",
            "source": "market",
            "event_date": cutoff,
            "dedup_key": f"tech_lvl:{cik}:{strategy_id}:{tp['id']}:{cutoff[:7]}",
            "title": f"{ticker}: precio ({F.price(cur_price)}) en zona de interés del plan técnico",
            "detail": (
                f"Ajuste automático de precio sin cambios fundamentales: ha alcanzado {', '.join(hits[:2])} "
                f"(bajo el techo DEEP de {F.price(max_p)}). Referencia del plan inicial del {tp['cutoff']}."
                + _gate_text(plan)
            ),
            "payload": {
                "price_usd": round(cur_price, 2),
                "max_acceptable_price": max_p,
                "technical_plan_id": int(tp["id"]),
                "hits": hits,
                "gate": plan.get("gate"),
            },
            "url": f"/company/{ticker}?strategy={strategy_id}&tab=tecnico",
            "recommends_deep": False,
        })

    for tid, tlbl, tr, exp_d in expired_tranches:
        tr_pct_val = tr.get("allocation_pct_of_target")
        tr_pct_txt = f"{float(tr_pct_val) * 100:.0f} %" if tr_pct_val is not None else "tramo pendiente"
        ceil_txt = f" ({F.price(max_p)})" if max_p is not None else ""
        events.append({
            "cik": cik,
            "strategy_id": strategy_id,
            "ticker": ticker,
            "event_type": "technical_tranche_expired",
            "severity": "positive",
            "source": "market",
            "event_date": cutoff,
            "dedup_key": f"tech_exp:{cik}:{strategy_id}:{tp['id']}:{tid}",
            "title": f"{ticker}: venció el plazo de {tlbl} ({exp_d.isoformat()}) — precio {F.price(cur_price)}",
            "detail": (
                f"El tramo pendiente «{tlbl}» ({tr_pct_txt} del objetivo) del plan del {tp['cutoff']} "
                f"alcanzó su fecha de caducidad ({exp_d.isoformat()}). "
                f"La tesis sigue vigente y el precio actual ({F.price(cur_price)}) permanece por debajo del máximo "
                f"aceptable DEEP{ceil_txt}. Comprueba en Técnico el peso disponible antes de ampliar."
                + _gate_text(plan)
            ),
            "payload": {
                "price_usd": round(cur_price, 2),
                "max_acceptable_price": max_p,
                "technical_plan_id": int(tp["id"]),
                "tranche_id": tid,
                "tranche_label": tlbl,
                "expiry_date": exp_d.isoformat(),
                "expiry_weeks": tr.get("expiry_weeks"),
                "allocation_pct_of_target": tr_pct_val,
                "gate": plan.get("gate"),
            },
            "url": f"/company/{ticker}?strategy={strategy_id}&tab=tecnico",
            "recommends_deep": False,
        })

    return events


def _weekly_sma_check(
    stock_df: Optional[pd.DataFrame],
    cutoff: str,
    sma_weeks: int,
) -> Optional[Dict[str, Any]]:
    """Weekly (W-FRI) close vs simple moving average of `sma_weeks` weeks (using split-adjusted Close)."""
    if stock_df is None or stock_df.empty or sma_weeks <= 0 or not {"date", "close"} <= set(stock_df):
        return None
    from src.technical.fetch import _session_dates
    from src.technical.indicators import complete_week_rows, consecutive_weekly_closes

    ser = pd.Series(
        pd.to_numeric(stock_df["close"], errors="coerce").to_numpy(dtype="float64"),
        index=_session_dates(stock_df["date"]),
    )
    ser = ser[~ser.index.duplicated(keep="last")]
    actual = complete_week_rows(ser.index, cutoff)
    wk = consecutive_weekly_closes(pd.DataFrame({
        "datetime": actual.index, "close": ser.reindex(actual.to_numpy()).to_numpy(),
    }), cutoff)
    if len(wk) < sma_weeks:
        return None
    sma_val = float(wk.tail(sma_weeks).mean())
    last_close = float(wk.iloc[-1])
    last_dt = wk.index[-1].strftime("%Y-%m-%d")
    return {
        "date": last_dt,
        "price_date": actual.iloc[-1].date().isoformat(),
        "close": round(last_close, 4),
        "sma": round(sma_val, 4),
        "sma_weeks": int(sma_weeks),
        "below_sma": bool(last_close < sma_val),
    }


def _step1_execution(conn, cik, strategy_id, cutoff):
    """Replay only active trades of this position. An alert or an unrelated trim is not an execution."""
    from src.portfolio.store import split_factor_between, splits_for_cik

    result = {"position_id": None, "executed_fraction": 0.0, "execution_trade_ids": []}
    if conn is None or not cik:
        return result
    position = conn.execute(
        "SELECT id FROM portfolio_position WHERE cik=? AND strategy_id=? AND status='open' AND opened_at<=?",
        (cik, strategy_id, cutoff),
    ).fetchone()
    if not position:
        return result
    result["position_id"] = position["id"]
    trades = conn.execute(
        "SELECT id, trade_type, shares, trade_date, exit_reason FROM portfolio_trade "
        "WHERE position_id=? AND voided_at IS NULL AND trade_date<=? ORDER BY trade_date, id",
        (position["id"], cutoff),
    ).fetchall()
    if not any(t["exit_reason"] == "overextension_step1" for t in trades):
        return result
    splits = splits_for_cik(conn, cik)
    shares, remaining = 0.0, 1.0
    for trade in trades:
        qty = trade["shares"] * split_factor_between(splits, trade["trade_date"], cutoff)
        if trade["trade_type"] == "BUY":
            shares += qty
            continue
        if trade["exit_reason"] == "overextension_step1" and shares > 0:
            remaining *= max(0, 1 - qty / shares)
            result["execution_trade_ids"].append(trade["id"])
        shares -= qty
    result["executed_fraction"] = 1 - remaining
    return result


def evaluate_overextension_state(
    ticker: str,
    strategy_id: str,
    vprof: Optional[float],
    stock_df: Optional[pd.DataFrame],
    cutoff: str,
    strat_cfg: Optional[Dict[str, Any]],
    tech_cfg: Optional[Dict[str, Any]] = None,
    *,
    conn: Optional[sqlite3.Connection] = None,
    cik: Optional[str] = None,
) -> Dict[str, Any]:
    """Share the live reading, non-binding suggestion and actual reductions with the 360° view."""
    from math import isfinite
    from src.i18n import choose

    em = (strat_cfg or {}).get("exit_monitoring") or {}
    vprof_th = em.get("overextension_vprof_below")
    sma_w = em.get("overextension_sma_weeks")
    execution = _step1_execution(conn, cik, strategy_id, cutoff)
    common = {**execution, "cross_date": None, "suggested_fraction": None}
    if vprof_th is None:
        return {
            **common,
            "applicable": False,
            "status": "not_applicable",
            "color": "none",
            "label": choose("No aplica", "Not applicable"),
            "vprof": vprof,
            "vprof_threshold": None,
            "sma_weeks": None,
            "sma_info": None,
            "te_info": None,
            "exit_steps": [],
            "exit_split": None,
            "exit_split_reason": None,
            "recommends_technical": False,
        }

    vprof_th_f = float(vprof_th)
    sma_w_i = int(sma_w) if sma_w else None
    sma_info = _weekly_sma_check(stock_df, cutoff, sma_w_i) if sma_w_i else None
    if vprof is None or not isfinite(vprof):
        return {
            **common,
            "applicable": True,
            "status": "unavailable",
            "color": "none",
            "label": choose("Dato no disponible", "Data unavailable"),
            "reason": choose("El corte FAST no aporta una valoración comprobada entre empresas rentables.",
                             "This FAST run has no verified profitable-peer valuation."),
            "vprof": None,
            "vprof_threshold": vprof_th_f,
            "sma_weeks": sma_w_i,
            "sma_info": sma_info,
            "te_info": None,
            "exit_steps": [],
            "exit_split": None,
            "exit_split_reason": None,
            "recommends_technical": False,
        }

    vprof_f = float(vprof)
    if vprof_f >= vprof_th_f:
        return {
            **common,
            "applicable": True,
            "status": "ok",
            "color": "green",
            "label": choose("Sin sobreextensión", "No overextension"),
            "reason": f"vProf {F.num(vprof_f, 2)} ≥ {F.num(vprof_th_f, 2)}.",
            "vprof": vprof_f,
            "vprof_threshold": vprof_th_f,
            "sma_weeks": sma_w_i,
            "sma_info": sma_info,
            "te_info": None,
            "exit_steps": [],
            "exit_split": None,
            "exit_split_reason": None,
            "recommends_technical": False,
        }

    if not sma_w_i:
        return {
            **common,
            "suggested_fraction": 1.0,
            "applicable": True,
            "status": "exit",
            "color": "red",
            "label": choose("Valoración exigente (salida directa)", "Demanding valuation (direct exit)"),
            "reason": choose(
                f"Valoración entre rentables: vProf {F.num(vprof_f, 2)} < {F.num(vprof_th_f, 2)}.",
                f"Profitable-peer valuation: vProf {F.num(vprof_f, 2)} < {F.num(vprof_th_f, 2)}.",
            ),
            "vprof": vprof_f,
            "vprof_threshold": vprof_th_f,
            "sma_weeks": None,
            "sma_info": None,
            "te_info": None,
            "exit_steps": [],
            "exit_split": None,
            "exit_split_reason": None,
            "recommends_technical": False,
        }

    # Valuation is demanding (vProf < threshold): evaluate 2-step technical exit signal
    te_info = _technical_exit_snapshot(ticker, stock_df, cutoff, strategy_id, em, tech_cfg)
    atr_pct = float((te_info or {}).get("atr_pct") or 0.0)
    from src.technical.planner import compute_exit_steps

    te = te_info or {}
    exit_plan = compute_exit_steps(te, strategy_id, atr_pct=atr_pct, cfg=tech_cfg,
                                   base_split=em.get("overextension_exit_split"))
    step2_trig = bool(te.get("step2_triggered") or te.get("status") == "TREND_BROKEN")
    step1_trig = bool(te.get("step1_triggered"))
    missing = not te or te.get("status") == "INSUFFICIENT_DATA"
    unconfirmed = choose("Sin confirmación semanal", "No weekly confirmation")
    if step1_trig:
        common["cross_date"] = te.get("step1_cross_date")

    if step2_trig:
        status, color = "exit_step2", "red"
        label = choose("Salida definitiva (posición restante)", "Final exit (remaining position)")
        common.update(cross_date=te.get("step2_cross_date"), suggested_fraction=1.0)
    elif step1_trig and not execution["execution_trade_ids"]:
        status, color = "exit_step1", "amber"
        label = choose("Reducción parcial (escalón 1)", "Partial reduction (step 1)")
        common["suggested_fraction"] = exit_plan["split"][0]
    else:
        status, color = "watch", "amber"
        label = choose("Precio exigente · vigilar señal técnica", "Demanding valuation · watch technical signal")
        if execution["execution_trade_ids"]:
            label = choose("Reducción registrada", "Reduction recorded") + f" ({execution['executed_fraction']:.1%})"
    if missing:
        label = f"{label} · {unconfirmed} (SMA {sma_w_i})"
    if execution["execution_trade_ids"]:
        exit_plan["steps"][0].update(
            triggered=False,
            status=choose("Reducción registrada", "Reduction recorded") + f" ({execution['executed_fraction']:.1%})",
        )
    elif step2_trig:
        exit_plan["steps"][0].update(triggered=False, status=choose("Prevalece el segundo escalón", "Step 2 takes priority"))

    return {
        **common,
        "applicable": True,
        "status": status,
        "color": color,
        "label": label,
        "vprof": vprof_f,
        "vprof_threshold": vprof_th_f,
        "sma_weeks": sma_w_i,
        "sma_info": sma_info,
        "te_info": te_info,
        "atr_pct": atr_pct,
        "exit_steps": exit_plan["steps"],
        "exit_split": exit_plan["split"],
        "exit_split_reason": exit_plan["split_reason"],
        "recommends_technical": True,
    }


def load_fast_history_for_exit(
    conn: sqlite3.Connection,
    cik: str,
    strategy_id: str,
    cutoff: str,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Distinct-cutoff FAST history (newest first) for `(cik, strategy_id)` from SQLite."""
    rows = conn.execute(
        "SELECT fr.rank, fr.passed_filter, fr.failure_type, fr.failure_reasons, fr.gate, "
        "fr.quality, fr.valuation, CASE WHEN json_extract(f.summary_json, '$.vprof_verified') "
        "OR fr.vprof <> fr.valuation THEN fr.vprof END AS vprof, fr.combined, fr.ten_k_check, "
        "f.data_cutoff, f.strategy_version, f.run_name, fr.publication_json "
        "FROM fast_company_result fr JOIN fast_run f ON f.id = fr.fast_run_id "
        "WHERE fr.cik = ? AND f.strategy_id = ? AND f.is_control = 0 "
        "AND f.data_cutoff <= ? ORDER BY f.data_cutoff DESC, f.id DESC",
        (cik, strategy_id, cutoff),
    )
    out: List[Dict[str, Any]] = []
    seen_cut: set = set()
    for r in rows:
        dc = str(r["data_cutoff"] or "")
        if dc in seen_cut:
            continue
        seen_cut.add(dc)
        row = dict(r)
        report = json.loads(row.pop("publication_json") or "{}")
        row.update({k: report.get(k) for k in ("period_end", "form", "filed", "accn")})
        out.append(row)
        if limit is not None and len(out) >= limit:
            break
    return out


def entry_quality_for_target(
    conn: sqlite3.Connection,
    cik: str,
    strategy_id: str,
    opened_at: Optional[str] = None,
    cutoff: Optional[str] = None,
) -> Optional[float]:
    """The last available FAST at entry; a later run cannot supply an entry score."""
    ref = (opened_at or "")[:10]
    if ref:
        r = conn.execute(
            "SELECT fr.quality FROM fast_company_result fr JOIN fast_run f ON f.id = fr.fast_run_id "
            "WHERE fr.cik = ? AND f.strategy_id = ? AND f.is_control = 0 "
            "AND f.data_cutoff <= ? "
            "ORDER BY f.data_cutoff DESC, f.id DESC LIMIT 1",
            (cik, strategy_id, min(ref, cutoff or ref)),
        ).fetchone()
        if r and r["quality"] is not None:
            return float(r["quality"])
    return None


def compute_live_agile_metrics(
    cik: str,
    cutoff: str,
    entry_date: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Pure local SEC XBRL agile deterioration signals (zero network, fast cache read).

    Returns None gracefully if local companyfacts are unavailable (e.g. minimal unit-test DBs).
    """
    from src.deep import growth_model as GM
    from src.financials import facts as FX

    try:
        raw = fin_store.load_company_json(cik)
    except Exception:
        raw = None
    if not raw:
        return None
    try:
        cf = FX.extract(raw, cutoff, cik=cik)
    except Exception:
        return None

    def _ttm_val(cf_obj, concept: str, off: int = 0) -> Optional[float]:
        p = S.ttm(S.quarters(cf_obj, concept), off)
        return float(p[1]) if p else None

    def _inst_latest(cf_obj, concept: str) -> Optional[Tuple[str, float]]:
        pts = cf_obj.instants.get(concept) or {}
        if not pts:
            return None
        d = max(pts)
        return d, float(pts[d].val)

    def _inst_prev_y(cf_obj, concept: str, ref_end: str) -> Optional[float]:
        pts = cf_obj.instants.get(concept) or {}
        if not pts:
            return None
        d0 = date.fromisoformat(ref_end[:10])
        tgt = date(d0.year - 1, 2, 28) if (d0.month == 2 and d0.day == 29) else d0.replace(year=d0.year - 1)
        best_d, best_gap = None, 999
        for d in pts:
            gap = abs((date.fromisoformat(d[:10]) - tgt).days)
            if gap < best_gap and gap <= 55:
                best_gap, best_d = gap, d
        return float(pts[best_d].val) if best_d else None

    rev = _ttm_val(cf, "revenue", 0)
    if not rev or rev <= 0:
        return None
    rev_prev = _ttm_val(cf, "revenue", 4)
    rev_yoy = (rev / rev_prev - 1.0) if (rev_prev and rev_prev > 0) else None
    qmom = GM.extract_quarterly_momentum_from_facts(cf)
    pace_now = qmom.get("recent_2q_yoy") if qmom.get("recent_2q_yoy") is not None else rev_yoy

    hist = GM.extract_annual_history_from_facts(cf, cutoff)
    g3 = None
    econ_roic = None
    if hist:
        fy = max(hist)
        mom = GM.compute_momentum_features(hist, fy)
        rei = GM.compute_reinvestment_features(hist, fy)
        g3 = mom.get("g3")
        econ_roic = rei.get("econ_roic")

    gp = _ttm_val(cf, "gross_profit", 0)
    oi = _ttm_val(cf, "operating_income", 0)
    rnd = abs(_ttm_val(cf, "research_and_development", 0) or 0.0)
    ocf = _ttm_val(cf, "operating_cash_flow", 0)
    capex = abs(_ttm_val(cf, "capital_expenditures", 0) or 0.0)
    da = _ttm_val(cf, "depreciation_and_amortization", 0)
    sbc = abs(_ttm_val(cf, "stock_based_compensation", 0) or 0.0)

    gm_now = (gp / rev) if gp is not None else None
    pre_rnd_om = ((oi + rnd) / rev) if oi is not None else None
    maint_capex = min(capex, abs(da)) if da is not None else capex
    fcf_sbc = (ocf - capex - sbc) if ocf is not None else None
    maint_fcf_m = ((ocf - maint_capex - sbc) / rev) if ocf is not None else None

    gm_hist = []
    for off in (4, 8, 12):
        rp, gpp = _ttm_val(cf, "revenue", off), _ttm_val(cf, "gross_profit", off)
        if rp and rp > 0 and gpp is not None:
            gm_hist.append(gpp / rp)
    gm_vs_3y = (gm_now - sum(gm_hist) / len(gm_hist)) if (gm_now is not None and gm_hist) else None

    def _spread(concept: str) -> Optional[float]:
        cur = _inst_latest(cf, concept)
        if not cur or cur[1] <= 0 or rev_yoy is None:
            return None
        prev = _inst_prev_y(cf, concept, cur[0])
        if prev is None or prev <= 0:
            return None
        return (cur[1] / prev - 1.0) - rev_yoy

    ar_sp, inv_sp, def_sp = _spread("accounts_receivable"), _spread("inventory"), _spread("deferred_revenue")
    wc_vals = [x for x in (ar_sp, inv_sp) if x is not None]
    wc_bloat = max(wc_vals) if wc_vals else None

    # Solvency, dilution, cash runway
    sh_q = S.quarters(cf, "shares_diluted")
    dilution_yoy = (sh_q[0][1] / sh_q[4][1] - 1.0) if (len(sh_q) >= 5 and sh_q[0][1] > 0 and sh_q[4][1] > 0) else None
    cash_p = _inst_latest(cf, "cash_and_equivalents")
    sti_p = _inst_latest(cf, "short_term_investments")
    debt_p = _inst_latest(cf, "total_debt") or _inst_latest(cf, "long_term_debt")
    cash_tot = (cash_p[1] if cash_p else 0.0) + (sti_p[1] if sti_p else 0.0)
    nd = ((debt_p[1] if debt_p else 0.0) - cash_tot) if (debt_p is not None or cash_p is not None) else None
    nd_to_ebit = (
        (nd / oi) if (nd is not None and oi is not None and oi > 0)
        else (9.9 if (nd is not None and nd > 0 and oi is not None and oi <= 0) else None)
    )
    runway_m = (12.0 * cash_tot / abs(fcf_sbc)) if (fcf_sbc is not None and fcf_sbc < 0 and cash_tot > 0) else None

    # Entry-relative deltas (using SEC XBRL at entry_date when available)
    d_gm = d_pre_rnd = d_maint = d_roic = None
    if entry_date and entry_date[:10] < cutoff[:10]:
        try:
            cf0 = FX.extract(raw, entry_date[:10], cik=cik)
            r0 = _ttm_val(cf0, "revenue", 0)
            if r0 and r0 > 0:
                gp0 = _ttm_val(cf0, "gross_profit", 0)
                oi0 = _ttm_val(cf0, "operating_income", 0)
                rnd0 = abs(_ttm_val(cf0, "research_and_development", 0) or 0.0)
                ocf0 = _ttm_val(cf0, "operating_cash_flow", 0)
                cap0 = abs(_ttm_val(cf0, "capital_expenditures", 0) or 0.0)
                da0 = _ttm_val(cf0, "depreciation_and_amortization", 0)
                sbc0 = abs(_ttm_val(cf0, "stock_based_compensation", 0) or 0.0)
                if gm_now is not None and gp0 is not None:
                    d_gm = gm_now - (gp0 / r0)
                if pre_rnd_om is not None and oi0 is not None:
                    d_pre_rnd = pre_rnd_om - ((oi0 + rnd0) / r0)
                if maint_fcf_m is not None and ocf0 is not None:
                    mc0 = min(cap0, abs(da0)) if da0 is not None else cap0
                    d_maint = maint_fcf_m - ((ocf0 - mc0 - sbc0) / r0)
            h0 = GM.extract_annual_history_from_facts(cf0, entry_date[:10])
            if h0 and econ_roic is not None:
                r0_roic = GM.compute_reinvestment_features(h0, max(h0)).get("econ_roic")
                if r0_roic is not None:
                    d_roic = econ_roic - r0_roic
        except Exception:
            pass

    return {
        "pace_now": pace_now,
        "decel_2q_vs_g3": (pace_now - g3) if (pace_now is not None and g3 is not None) else None,
        "rev_vs_peer_g1": None,
        "def_rev_spread": def_sp,
        "delta_gm_entry": d_gm,
        "gm_vs_3y": gm_vs_3y,
        "delta_pre_rnd_om_entry": d_pre_rnd,
        "delta_maint_fcf_entry": d_maint,
        "delta_roic_entry": d_roic,
        "wc_bloat": wc_bloat,
        "cash_runway_m": runway_m,
        "dilution_yoy": dilution_yoy,
        "net_debt_to_ebit": nd_to_ebit,
    }


def evaluate_deterioration_state(
    strat_cfg: Optional[Dict[str, Any]],
    fast_history: Sequence[Dict[str, Any]],
    entry_quality: Optional[float] = None,
    agile_metrics: Optional[Dict[str, Any]] = None,
    watch_margins: Optional[Dict[str, Any]] = None,
    entry_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Single shared fundamental deterioration evaluator for triggers AND Vista 360° (`3. Seguimiento`).

    Strictly driven by `config/strategies/*.json -> exit_monitoring`:
      - `combined_below` (Value): `combined < threshold` or mandate failure.
      - `quality_or_mandate`:
          * `deterioration_persist_runs` (default 1; 2 for Compounders): consecutive financial periods.
          * `quality_drop_from_entry` (optional; 18 pts for Compounders): immediate exit on sharp quality drop.
          * `agile_deterioration` (optional; Small Caps): immediate survival guard OR 1-quarter cross-confirmation
            (`demand_break` AND `margin_cash_break`).
    """
    from src import i18n
    c = i18n.choose
    is_en = i18n.active_lang() == "en"

    em = (strat_cfg or {}).get("exit_monitoring") or {}
    sel = (strat_cfg or {}).get("selection") or {}
    mode = str(em.get("deterioration_mode") or "")
    wm = watch_margins or {}
    comb_margin = float(wm.get("combined_pts", 3.0))
    qual_margin = float(wm.get("quality_pts", 5.0))
    latest = fast_history[0] if fast_history else None
    fast_cut = str(latest.get("data_cutoff") or "") if latest else ""

    if mode == "combined_below":
        th = float(em.get("combined_below", 75.0))
        rule_label = c(f"Combinada < {th:.0f} o fallo de mandato", f"Combined < {th:.0f} or mandate failure")
        if latest is None:
            return {
                "applicable": True, "mode": mode, "status": "no_data", "color": "none",
                "label": c("Sin corte FAST", "No FAST run"), "rule_label": rule_label, "current_text": "—",
                "reason": None, "s2_streak": 0, "delta_quality": None, "fast_cutoff": "",
            }
        passed = bool(latest.get("passed_filter", True))
        ftype = str(latest.get("failure_type") or "")
        comb = latest.get("combined")
        if not passed and ftype == "DATA_QUALITY":
            return {
                "applicable": True, "mode": mode, "status": "unavailable", "color": "none",
                "label": c("Dato no disponible", "Data unavailable"), "rule_label": rule_label,
                "current_text": latest.get("failure_reasons") or c("Datos insuficientes en el corte FAST", "Insufficient data in FAST run"),
                "reason": latest.get("failure_reasons") or c("El corte no permite aplicar la regla de permanencia.", "This run does not allow evaluating the holding rule."),
                "s2_streak": 0, "delta_quality": None, "fast_cutoff": fast_cut,
            }
        if not passed:
            rs = latest.get("failure_reasons") or c("Fuera de filtro", "Failed filter")
            return {
                "applicable": True, "mode": mode, "status": "exit", "color": "red",
                "label": c("Mandato incumplido", "Mandate failed"), "rule_label": rule_label, "current_text": rs,
                "reason": c(
                    f"incumple mandato/filtro FAST ({ftype or 'mandato'}: {rs}, corte {fast_cut})",
                    f"failed FAST mandate/filter ({ftype or 'mandate'}: {rs}, cutoff {fast_cut})",
                ),
                "s2_streak": 1, "delta_quality": None, "fast_cutoff": fast_cut,
            }
        if comb is not None and float(comb) < th:
            return {
                "applicable": True, "mode": mode, "status": "exit", "color": "red",
                "label": c("Por debajo del umbral", "Below threshold"), "rule_label": rule_label,
                "current_text": f"{F.num(float(comb), 1)} / {th:.0f}",
                "reason": c(
                    f"puntuación combinada FAST {F.num(float(comb), 1)} < {th:.0f} (corte {fast_cut})",
                    f"FAST combined score {F.num(float(comb), 1)} < {th:.0f} (cutoff {fast_cut})",
                ),
                "s2_streak": 1, "delta_quality": None, "fast_cutoff": fast_cut,
            }
        if comb is not None and float(comb) < th + comb_margin:
            return {
                "applicable": True, "mode": mode, "status": "watch", "color": "amber",
                "label": c("Cerca del umbral", "Near threshold"), "rule_label": rule_label,
                "current_text": f"{F.num(float(comb), 1)} / {th:.0f}",
                "reason": None, "s2_streak": 0, "delta_quality": None, "fast_cutoff": fast_cut,
            }
        if comb is not None:
            return {
                "applicable": True, "mode": mode, "status": "ok", "color": "green",
                "label": c("En rango", "In range"), "rule_label": rule_label,
                "current_text": f"{F.num(float(comb), 1)} / {th:.0f}",
                "reason": None, "s2_streak": 0, "delta_quality": None, "fast_cutoff": fast_cut,
            }
        return {
            "applicable": True, "mode": mode, "status": "no_data", "color": "none",
            "label": c("Sin dato", "No data"), "rule_label": rule_label, "current_text": "—",
            "reason": None, "s2_streak": 0, "delta_quality": None, "fast_cutoff": fast_cut,
        }

    if mode not in ("quality_or_mandate", "quality_only", "mandate_only"):
        return {
            "applicable": False, "mode": mode, "status": "not_applicable", "color": "none",
            "label": c("No aplica", "Not applicable"), "rule_label": "", "current_text": "—",
            "reason": None, "s2_streak": 0, "delta_quality": None, "fast_cutoff": fast_cut,
        }

    check_quality = mode in ("quality_or_mandate", "quality_only")
    check_mandate = mode in ("quality_or_mandate", "mandate_only")
    qmin = float(sel.get("min_quality", 60.0))
    persist_req = max(1, int(em.get("deterioration_persist_runs", 1)))
    qdrop_th = float(em["quality_drop_from_entry"]) if (check_quality and em.get("quality_drop_from_entry") is not None) else None
    agile_cfg = em.get("agile_deterioration") or {}
    agile_on = bool(agile_cfg.get("enabled"))

    # Build human-readable rule label strictly from config
    if mode == "quality_only":
        base_lbl = c(
            f"Calidad < {qmin:g}", f"Quality < {qmin:g}",
        )
    elif mode == "mandate_only":
        base_lbl = c(
            "Pérdida de mandato", "Mandate loss",
        )
    else:
        base_lbl = c(
            f"Calidad < {qmin:g} o pérdida de mandato", f"Quality < {qmin:g} or mandate loss",
        )
    if persist_req > 1:
        base_lbl += c(f" ({persist_req} periodos)", f" ({persist_req} periods)")
    rule_parts = [base_lbl]
    if qdrop_th is not None:
        rule_parts.append(c(f"caída calidad ≥ {qdrop_th:.0f} pts", f"quality drop ≥ {qdrop_th:.0f} pts"))
    if agile_on:
        rule_parts.append(c("doble conf. ágil (1T) o solvencia", "agile 1Q cross-check or solvency"))
    rule_label = c(" · o ", " · or ").join(rule_parts)

    if latest is None:
        return {
            "applicable": True, "mode": mode, "status": "no_data", "color": "none",
            "label": c("Sin corte FAST", "No FAST run"), "rule_label": rule_label, "current_text": "—",
            "reason": None, "s2_streak": 0, "delta_quality": None, "fast_cutoff": "",
        }

    passed = bool(latest.get("passed_filter", True))
    ftype = str(latest.get("failure_type") or "")
    qual = float(latest["quality"]) if latest.get("quality") is not None else None
    if qual is not None and not math.isfinite(qual):
        qual = None
    state = HoldingState()
    for row in reversed(fast_history):
        if row.get("cik") != latest.get("cik"):
            continue
        if row.get("strategy_version") != latest.get("strategy_version"):
            state = HoldingState()
            continue
        state = transition(state, row, mode=mode, minimum=qmin, required=persist_req,
                           entry_date=(entry_date or "")[:10], entry_quality=entry_quality, drop=qdrop_th)
    s2_streak = state.streak
    if ftype == "DATA_QUALITY" or (qual is None and check_quality and (passed or not check_mandate)):
        return {
            "applicable": True, "mode": mode, "status": "unavailable", "color": "none",
            "label": c("Dato no disponible", "Data unavailable"), "rule_label": rule_label,
            "current_text": latest.get("failure_reasons") or c("Datos insuficientes en el corte FAST", "Insufficient data in FAST run"),
            "reason": latest.get("failure_reasons") or c("El corte no permite aplicar la regla de permanencia.", "This run does not allow evaluating the holding rule."),
            "s2_streak": s2_streak, "delta_quality": None, "fast_cutoff": fast_cut,
        }

    delta_q = (qual - float(entry_quality)) if (qual is not None and entry_quality is not None) else None
    cur_bits = []
    if not passed and check_mandate:
        cur_bits.append(latest.get("failure_reasons") or c("Mandato incumplido", "Mandate failed"))
    elif check_quality and qual is not None:
        cur_bits.append(f"{F.num(qual, 1)} / {qmin:.0f}")
    if delta_q is not None and qdrop_th is not None:
        dq_s = f"{delta_q:+.1f}" if is_en else f"{delta_q:+.1f}".replace(".", ",")
        cur_bits.append(c(f"Δ entrada {dq_s} pts", f"Δ entry {dq_s} pts"))
    if persist_req > 1 and s2_streak > 0:
        cur_bits.append(c(f"racha S2 {s2_streak}/{persist_req}", f"S2 streak {s2_streak}/{persist_req}"))
    current_text = " · ".join(cur_bits) or "—"

    # 1. Sharp FAST quality drop from entry (e.g. Compounders ΔQ <= -18 pts)
    if state.sharp_drop:
        dq_s = f"{delta_q:+.1f}" if is_en else f"{delta_q:+.1f}".replace(".", ",")
        return {
            "applicable": True, "mode": mode, "status": "exit", "color": "red",
            "label": c(f"Caída brusca de calidad ({dq_s} pts)", f"Sharp quality drop ({dq_s} pts)"),
            "rule_label": rule_label, "current_text": current_text,
            "reason": c(
                f"calidad FAST cae {abs(delta_q):.1f} pts desde entrada "
                f"({F.num(float(entry_quality), 1)} → {F.num(qual, 1)}, umbral ≥ {qdrop_th:.0f} pts; corte {fast_cut})",
                f"FAST quality fell {abs(delta_q):.1f} pts from entry "
                f"({F.num(float(entry_quality), 1)} → {F.num(qual, 1)}, threshold ≥ {qdrop_th:.0f} pts; cutoff {fast_cut})",
            ),
            "s2_streak": s2_streak, "delta_quality": round(delta_q, 2), "fast_cutoff": fast_cut,
        }

    if persist_req > 1 and not state.observations:
        return {
            "applicable": True, "mode": mode, "status": "unavailable", "color": "none",
            "label": c("Sin periodo confirmado", "No confirmed period"),
            "rule_label": rule_label, "current_text": current_text,
            "reason": c("No hay un 10-Q o 10-K documentado tras la entrada para contar periodos.",
                        "No documented 10-Q or 10-K after entry is available to count periods."),
            "s2_streak": 0, "delta_quality": delta_q, "fast_cutoff": fast_cut,
        }

    # 2. FAST S2 confirmed across financial periods
    if s2_streak >= persist_req:
        if not passed and check_mandate:
            rs = latest.get("failure_reasons") or ""
            base_r = c(
                f"incumple mandato/filtro FAST ({ftype or 'mandato'}" + (f": {rs}" if rs else "") + f", corte {fast_cut})",
                f"failed FAST mandate/filter ({ftype or 'mandate'}" + (f": {rs}" if rs else "") + f", cutoff {fast_cut})",
            )
            lbl = c(
                "Mandato incumplido", "Mandate failed",
            )
        else:
            base_r = c(
                f"calidad FAST {F.num(qual, 1)} por debajo del mínimo {qmin:.0f} (corte {fast_cut})",
                f"FAST quality {F.num(qual, 1)} below minimum {qmin:.0f} (cutoff {fast_cut})",
            )
            lbl = c(
                "Calidad bajo mínimo", "Quality below minimum",
            )
        if persist_req > 1:
            base_r = c(
                f"{base_r} durante {s2_streak} periodos consecutivos",
                f"{base_r} across {s2_streak} consecutive periods",
            )
        return {
            "applicable": True, "mode": mode, "status": "exit", "color": "red",
            "label": lbl, "rule_label": rule_label, "current_text": current_text,
            "reason": base_r, "s2_streak": s2_streak,
            "delta_quality": round(delta_q, 2) if delta_q is not None else None,
            "fast_cutoff": fast_cut,
        }

    # 3. Agile 1-quarter deterioration (Small Caps: survival guard OR demand + margin/cash cross-confirmation)
    agile_detail: Optional[Dict[str, Any]] = None
    if agile_on and agile_metrics:
        sg = agile_cfg.get("survival_guard") or {}
        db = agile_cfg.get("demand_break") or {}
        mb = agile_cfg.get("margin_cash_break") or {}
        surv_hits: List[str] = []
        dem_hits: List[str] = []
        mar_hits: List[str] = []

        rw = agile_metrics.get("cash_runway_m")
        if rw is not None and sg.get("cash_runway_months_below") is not None and float(rw) < float(sg["cash_runway_months_below"]):
            surv_hits.append(c(f"pista de caja {rw:.0f} m (< {float(sg['cash_runway_months_below']):.0f} m)", f"cash runway {rw:.0f}m (< {float(sg['cash_runway_months_below']):.0f}m)"))
        dil = agile_metrics.get("dilution_yoy")
        if dil is not None and sg.get("dilution_yoy_above") is not None and float(dil) > float(sg["dilution_yoy_above"]):
            surv_hits.append(c(f"dilución anual {F.pct(float(dil))} (> {F.pct(float(sg['dilution_yoy_above']), 0)})", f"annual dilution {F.pct(float(dil))} (> {F.pct(float(sg['dilution_yoy_above']), 0)})"))
        nde = agile_metrics.get("net_debt_to_ebit")
        if nde is not None and sg.get("net_debt_to_ebit_above") is not None and float(nde) > float(sg["net_debt_to_ebit_above"]):
            surv_hits.append(c(f"deuda neta/EBIT {nde:.1f}× (> {float(sg['net_debt_to_ebit_above']):.0f}×)", f"net debt/EBIT {nde:.1f}× (> {float(sg['net_debt_to_ebit_above']):.0f}×)"))

        pace = agile_metrics.get("pace_now")
        if pace is not None and db.get("pace_2q_yoy_below") is not None and float(pace) < float(db["pace_2q_yoy_below"]):
            dem_hits.append(c(f"ritmo 2T YoY {F.pct(float(pace))} (< {F.pct(float(db['pace_2q_yoy_below']), 0)})", f"2Q YoY pace {F.pct(float(pace))} (< {F.pct(float(db['pace_2q_yoy_below']), 0)})"))
        pv = agile_metrics.get("rev_vs_peer_g1")
        if pv is not None and db.get("vs_peer_g1_below") is not None and float(pv) <= float(db["vs_peer_g1_below"]):
            dem_hits.append(c(f"frente a pares {F.pts(float(pv), 1, True)}", f"vs peers {F.pts(float(pv), 1, True)}"))
        dc = agile_metrics.get("decel_2q_vs_g3")
        if dc is not None and db.get("decel_vs_g3_below") is not None and float(dc) <= float(db["decel_vs_g3_below"]):
            dem_hits.append(c(f"frenazo vs 3a {F.pts(float(dc), 1, True)}", f"decel vs 3y {F.pts(float(dc), 1, True)}"))
        ds = agile_metrics.get("def_rev_spread")
        if ds is not None and db.get("deferred_rev_spread_below") is not None and float(ds) <= float(db["deferred_rev_spread_below"]):
            dem_hits.append(c(f"diferidos vs ventas {F.pts(float(ds), 1, True)}", f"deferred rev spread {F.pts(float(ds), 1, True)}"))

        dgm = agile_metrics.get("delta_gm_entry")
        if dgm is not None and mb.get("gross_margin_drop_from_entry") is not None and float(dgm) <= float(mb["gross_margin_drop_from_entry"]):
            mar_hits.append(c(f"margen bruto {F.pts(float(dgm), 1, True)} vs entrada", f"gross margin {F.pts(float(dgm), 1, True)} vs entry"))
        gm3 = agile_metrics.get("gm_vs_3y")
        if gm3 is not None and mb.get("gross_margin_vs_3y_below") is not None and float(gm3) <= float(mb["gross_margin_vs_3y_below"]):
            mar_hits.append(c(f"margen bruto {F.pts(float(gm3), 1, True)} vs 3a", f"gross margin {F.pts(float(gm3), 1, True)} vs 3y"))
        dpr = agile_metrics.get("delta_pre_rnd_om_entry")
        if dpr is not None and mb.get("pre_rnd_om_drop_from_entry") is not None and float(dpr) <= float(mb["pre_rnd_om_drop_from_entry"]):
            mar_hits.append(c(f"margen pre-I+D {F.pts(float(dpr), 1, True)} vs entrada", f"pre-R&D margin {F.pts(float(dpr), 1, True)} vs entry"))
        dmf = agile_metrics.get("delta_maint_fcf_entry")
        if dmf is not None and mb.get("maint_fcf_drop_from_entry") is not None and float(dmf) <= float(mb["maint_fcf_drop_from_entry"]):
            mar_hits.append(c(f"caja mantenimiento {F.pts(float(dmf), 1, True)} vs entrada", f"maint. FCF {F.pts(float(dmf), 1, True)} vs entry"))
        dro = agile_metrics.get("delta_roic_entry")
        if dro is not None and mb.get("roic_drop_from_entry") is not None and float(dro) <= float(mb["roic_drop_from_entry"]):
            mar_hits.append(c(f"ROIC {F.pts(float(dro), 1, True)} vs entrada", f"ROIC {F.pts(float(dro), 1, True)} vs entry"))
        wc = agile_metrics.get("wc_bloat")
        if wc is not None and mb.get("wc_bloat_above") is not None and float(wc) >= float(mb["wc_bloat_above"]):
            mar_hits.append(c(f"circulante {F.pts(float(wc), 1, True)} sobre ventas", f"working capital {F.pts(float(wc), 1, True)} of sales"))

        agile_detail = {"survival_hits": surv_hits, "demand_hits": dem_hits, "margin_hits": mar_hits}
        if surv_hits:
            return {
                "applicable": True, "mode": mode, "status": "exit", "color": "red",
                "label": c("Alerta de solvencia / dilución", "Solvency / dilution alert"),
                "rule_label": rule_label, "current_text": f"{current_text} · {', '.join(surv_hits[:2])}",
                "reason": c(
                    f"guarda de solvencia/dilución ágil: {', '.join(surv_hits)} (corte {fast_cut})",
                    f"agile solvency/dilution guard: {', '.join(surv_hits)} (cutoff {fast_cut})",
                ),
                "s2_streak": s2_streak, "delta_quality": round(delta_q, 2) if delta_q is not None else None,
                "agile_detail": agile_detail, "fast_cutoff": fast_cut,
            }
        if dem_hits and mar_hits:
            return {
                "applicable": True, "mode": mode, "status": "exit", "color": "red",
                "label": c("Deterioro ágil (demanda + margen)", "Agile deterioration (demand + margin)"),
                "rule_label": rule_label,
                "current_text": f"{current_text} · {dem_hits[0]} + {mar_hits[0]}",
                "reason": c(
                    f"doble confirmación ágil 1T — demanda ({', '.join(dem_hits[:2])}) y margen/caja ({', '.join(mar_hits[:2])})",
                    f"agile 1Q cross-confirmation — demand ({', '.join(dem_hits[:2])}) and margin/cash ({', '.join(mar_hits[:2])})",
                ),
                "s2_streak": s2_streak, "delta_quality": round(delta_q, 2) if delta_q is not None else None,
                "agile_detail": agile_detail, "fast_cutoff": fast_cut,
            }
        if dem_hits or mar_hits:
            one_lbl = c(f"demanda ({dem_hits[0]})", f"demand ({dem_hits[0]})") if dem_hits else c(f"margen/caja ({mar_hits[0]})", f"margin/cash ({mar_hits[0]})")
            return {
                "applicable": True, "mode": mode, "status": "watch", "color": "amber",
                "label": c("Vigilancia ágil (1 grupo)", "Agile watch (1 group)"),
                "rule_label": rule_label, "current_text": f"{current_text} · {one_lbl}",
                "reason": c(
                    f"1 solo grupo debilitado ({one_lbl}); sin doble confirmación todavía.",
                    f"Only 1 group weakened ({one_lbl}); no cross-confirmation yet.",
                ),
                "s2_streak": s2_streak, "delta_quality": round(delta_q, 2) if delta_q is not None else None,
                "agile_detail": agile_detail, "fast_cutoff": fast_cut,
            }

    # 4. First S2 cut when persist_req > 1 -> amber watch (avoiding 1-quarter whipsaw!)
    if s2_streak > 0:
        return {
            "applicable": True, "mode": mode, "status": "watch", "color": "amber",
            "label": c(f"Vigilancia ({s2_streak}/{persist_req} periodos)", f"Watch ({s2_streak}/{persist_req} periods)"),
            "rule_label": rule_label, "current_text": current_text,
            "reason": c(
                f"{current_text}; se necesitan {persist_req} periodos financieros consecutivos.",
                f"{current_text}; {persist_req} consecutive financial periods required.",
            ),
            "s2_streak": s2_streak, "delta_quality": round(delta_q, 2) if delta_q is not None else None,
            "agile_detail": agile_detail, "fast_cutoff": fast_cut,
        }

    # 5. Narrow margin or healthy quality
    if not check_quality and passed:
        return {
            "applicable": True, "mode": mode, "status": "ok", "color": "green",
            "label": c("Cumple el mandato", "Mandate met"), "rule_label": rule_label, "current_text": current_text,
            "reason": None, "s2_streak": 0, "delta_quality": None, "fast_cutoff": fast_cut,
        }
    if qual is not None and qual < qmin + qual_margin:
        return {
            "applicable": True, "mode": mode, "status": "watch", "color": "amber",
            "label": c("Margen estrecho", "Narrow buffer"), "rule_label": rule_label, "current_text": current_text,
            "reason": None, "s2_streak": 0,
            "delta_quality": round(delta_q, 2) if delta_q is not None else None,
            "agile_detail": agile_detail, "fast_cutoff": fast_cut,
        }
    if qual is not None:
        return {
            "applicable": True, "mode": mode, "status": "ok", "color": "green",
            "label": c("Calidad sólida", "Solid quality"), "rule_label": rule_label, "current_text": current_text,
            "reason": None, "s2_streak": 0,
            "delta_quality": round(delta_q, 2) if delta_q is not None else None,
            "agile_detail": agile_detail, "fast_cutoff": fast_cut,
        }
    return {
        "applicable": True, "mode": mode, "status": "no_data", "color": "none",
        "label": c("Sin dato", "No data"), "rule_label": rule_label, "current_text": "—",
        "reason": None, "s2_streak": 0, "delta_quality": None, "fast_cutoff": fast_cut,
    }


def _evaluate_fast_and_overextension_exit(
    target: Dict[str, Any],
    cutoff: str,
    stock_df: Optional[pd.DataFrame],
    strat_cfg: Optional[Dict[str, Any]],
    fast_snap: Optional[Dict[str, Any]],
    conn: Optional[sqlite3.Connection] = None,
) -> List[Dict[str, Any]]:
    """Non-mechanical exit recommendations validated in the 2012-2026 historical study for open Portfolio positions:
      1. Fundamental deterioration via shared `evaluate_deterioration_state` (config-driven per strategy).
      2. Overextension (`vProf < threshold` -> Technical 2-step exit plan: Step 1 earlier signal, Step 2 definitive trend break).
    """
    if not target.get("in_portfolio") or not strat_cfg or not fast_snap:
        return []
    em = strat_cfg.get("exit_monitoring") or {}
    if not em:
        return []

    cik = target["cik"]
    ticker = target["ticker"]
    sid = target["strategy_id"]
    fast_cut = fast_snap["cutoff"]
    scored = fast_snap["scored"].get(cik)
    filt = fast_snap["filter"].get(cik)
    if scored is None and filt is None:
        return []

    events: List[Dict[str, Any]] = []
    # Build newest-first FAST history from SQLite (or synthesize current snapshot if conn is None)
    fast_hist = load_fast_history_for_exit(conn, cik, sid, cutoff) if conn is not None else []
    if not fast_hist or str(fast_hist[0].get("data_cutoff") or "") < fast_cut:
        cur_row = {
            **((filt or {}).get("publication") or {}),
            "data_cutoff": fast_cut,
            "passed_filter": 0 if (filt is not None and filt.get("failure_type")) else 1,
            "failure_type": (filt or {}).get("failure_type"),
            "failure_reasons": "; ".join(((filt or {}).get("reasons") or [])[:2]),
            "quality": ((scored or {}).get("quality") or {}).get("score"),
            "combined": ((scored or {}).get("selection") or {}).get("combined"),
        }
        fast_hist = [cur_row] + [r for r in fast_hist if str(r.get("data_cutoff") or "") != fast_cut]

    entry_q = entry_quality_for_target(conn, cik, sid, target.get("since"), cutoff) if conn is not None else None
    agile_m = None
    if (em.get("agile_deterioration") or {}).get("enabled"):
        agile_m = compute_live_agile_metrics(cik, cutoff, target.get("since"))

    det = evaluate_deterioration_state(strat_cfg, fast_hist, entry_quality=entry_q, agile_metrics=agile_m,
                                       entry_date=target.get("since"))
    if det["status"] == "unavailable":
        events.append({
            "cik": cik, "strategy_id": sid, "ticker": ticker, "event_type": "fast_data_unavailable",
            "severity": "context", "source": "fast", "event_date": fast_cut,
            "dedup_key": f"fast_data:{cik}:{sid}:{fast_cut}",
            "title": f"{ticker}: datos insuficientes para evaluar permanencia en FAST",
            "detail": det["reason"] or "El corte no permite aplicar la regla de permanencia.",
            "payload": {"fast_cutoff": fast_cut},
            "url": f"/company/{ticker}?strategy={sid}&tab=seguimiento",
            "recommends_deep": False,
        })
    if det["status"] == "exit" and det["reason"]:
        events.append({
            "cik": cik, "strategy_id": sid, "ticker": ticker, "event_type": "fast_deterioration",
            "severity": "trigger", "source": "fast", "event_date": fast_cut,
            "dedup_key": f"fast_det:{cik}:{sid}:{fast_cut}",
            "title": f"{ticker}: deterioro fundamental — ya no cumple los criterios de permanencia",
            "detail": (
                f"Referencia principal de salida de la estrategia ({det['reason']}). "
                "Aviso no mecánico: conviene revisar la posición y comprobar si la tesis sigue intacta."
            ),
            "payload": {
                "fast_cutoff": fast_cut, "run_name": fast_snap["run_name"],
                "mode": det["mode"], "reason": det["reason"],
                "s2_streak": det["s2_streak"], "delta_quality": det["delta_quality"],
            },
            "url": f"/company/{ticker}?strategy={sid}&tab=seguimiento",
            "recommends_deep": True,
        })
    elif det["status"] == "watch" and det["reason"]:
        events.append({
            "cik": cik, "strategy_id": sid, "ticker": ticker, "event_type": "fast_deterioration_watch",
            "severity": "context", "source": "fast", "event_date": fast_cut,
            "dedup_key": f"fast_det_watch:{cik}:{sid}:{fast_cut}",
            "title": f"{ticker}: vigilancia de deterioro ({det['label']})",
            "detail": det["reason"],
            "payload": {
                "fast_cutoff": fast_cut, "run_name": fast_snap["run_name"],
                "mode": det["mode"], "reason": det["reason"],
                "s2_streak": det["s2_streak"], "delta_quality": det["delta_quality"],
            },
            "url": f"/company/{ticker}?strategy={sid}&tab=seguimiento",
            "recommends_deep": False,
        })

    # 2. Overextension recommendation — unified 2-step evaluator (vProf -> Technical exit steps)
    if scored is not None:
        from src.i18n import choose

        val_d = scored.get("valuation") or {}
        vprof = val_d.get("profitable_score")
        ov = evaluate_overextension_state(ticker, sid, vprof, stock_df, cutoff, strat_cfg, conn=conn, cik=cik)
        if ov["applicable"]:
            sma_info = ov["sma_info"]
            te_info = ov["te_info"]
            te_status = (te_info or {}).get("status")
            steps = ov["exit_steps"]
            s1 = steps[0] if len(steps) >= 1 else {}
            s2 = steps[1] if len(steps) >= 2 else {}
            ev_dt = (te_info or {}).get("week_ending") or (sma_info or {}).get("date") or cutoff
            position = ov["position_id"] or target.get("since") or ""
            identity = f"{cik}:{sid}:{position}"
            cross = ov["cross_date"] or "already_below"
            base_payload = {
                **(sma_info or {}),
                "price_date": (te_info or {}).get("price_date") or (sma_info or {}).get("price_date"),
                "position_id": ov["position_id"],
                "cross_date": ov["cross_date"],
                "step1_below": (te_info or {}).get("below_step1_sma"),
                "step2_below": (te_info or {}).get("below_strategy_sma"),
                "suggested_fraction": ov["suggested_fraction"],
                "executed_fraction": ov["executed_fraction"],
                "execution_trade_ids": ov["execution_trade_ids"],
                "atr_pct": ov.get("atr_pct"),
                "vprof": ov["vprof"],
                "vprof_threshold": ov["vprof_threshold"],
                "fast_cutoff": fast_cut,
                "trend_exit_status": te_status,
                "structural_support_level": (te_info or {}).get("structural_support_level"),
                "trend_exit_signals": list((te_info or {}).get("signals") or []),
                "exit_split": ov["exit_split"],
                "exit_split_reason": ov["exit_split_reason"],
                "exit_steps": steps,
                "recommends_technical": ov["recommends_technical"],
            }
            if ov["status"] == "unavailable":
                events.append({
                    "cik": cik, "strategy_id": sid, "ticker": ticker, "event_type": "overextension_unavailable",
                    "severity": "context", "source": "fast", "event_date": fast_cut,
                    "dedup_key": f"overext_data:{cik}:{sid}:{fast_cut}",
                    "title": f"{ticker}: " + choose("sobreextensión no evaluable sin vProf", "overextension unavailable without vProf"),
                    "detail": ov["reason"],
                    "payload": {"fast_cutoff": fast_cut}, "url": f"/company/{ticker}?strategy={sid}&tab=seguimiento",
                    "recommends_deep": False,
                })
            elif ov["status"] == "exit":
                events.append({
                    "cik": cik, "strategy_id": sid, "ticker": ticker, "event_type": "overextension_exit",
                    "severity": "trigger", "source": "fast", "event_date": fast_cut,
                    "dedup_key": f"overext_direct:{identity}:{fast_cut}",
                    "title": f"{ticker}: {ov['label']}",
                    "detail": f"{ov['reason']} FAST: {fast_cut}.",
                    "payload": base_payload,
                    "url": f"/company/{ticker}?strategy={sid}&tab=seguimiento",
                    "recommends_deep": False,
                })
            elif ov["status"] == "exit_step2":
                s2_lvl = f" ({F.price(s2['trigger_level'])})" if s2.get("trigger_level") is not None else ""
                s2_ref = s2.get("reference") or f"SMA {ov['sma_weeks']} semanas"
                events.append({
                    "cik": cik, "strategy_id": sid, "ticker": ticker, "event_type": "overextension_exit",
                    "severity": "trigger", "source": "market", "event_date": ev_dt,
                    "dedup_key": f"overext_exit:{identity}:{cross}",
                    "title": f"{ticker}: {ov['label']}",
                    "detail": (
                        f"vProf {F.num(ov['vprof'], 2)} < {F.num(ov['vprof_threshold'], 2)} (FAST {fast_cut}) · {s2_ref}{s2_lvl}. "
                        + choose("Segundo escalón: revisar toda la posición restante. Reducción previa registrada: ",
                                 "Step 2: review the entire remaining position. Recorded prior reduction: ")
                        + f"{ov['executed_fraction']:.1%}."
                    ),
                    "payload": base_payload,
                    "url": f"/company/{ticker}?tab=tecnico&strategy={sid}",
                    "recommends_deep": False,
                })
            elif ov["status"] == "exit_step1":
                key = f"overext_step1:{identity}:{cross}"
                if conn is not None and conn.execute("SELECT 1 FROM monitoring_event WHERE dedup_key=?", (key,)).fetchone():
                    return events
                s1_lvl = f" ({F.price(s1['trigger_level'])})" if s1.get("trigger_level") is not None else ""
                s1_ref = s1["reference"]
                s1_pct = f"{ov['suggested_fraction']:.0%}"
                s2_lvl = f" ({F.price(s2['trigger_level'])})" if s2.get("trigger_level") is not None else ""
                s2_ref = s2.get("reference") or f"SMA {ov['sma_weeks']} semanas"
                events.append({
                    "cik": cik, "strategy_id": sid, "ticker": ticker, "event_type": "overextension_step1",
                    "severity": "trigger", "source": "market", "event_date": ev_dt,
                    "dedup_key": key,
                    "title": f"{ticker}: {ov['label']} ({s1_pct})",
                    "detail": (
                        f"vProf {F.num(ov['vprof'], 2)} < {F.num(ov['vprof_threshold'], 2)} (FAST {fast_cut}) · {s1_ref}{s1_lvl}. "
                        + choose(f"Reducción sugerida (no ejecutada): {s1_pct}. Vigilar ",
                                 f"Suggested reduction (not executed): {s1_pct}. Monitor ")
                        + f"{s2_ref}{s2_lvl}. {ov['exit_split_reason']}."
                    ),
                    "payload": base_payload,
                    "url": f"/company/{ticker}?tab=tecnico&strategy={sid}",
                    "recommends_deep": False,
                })
            elif ov["status"] == "watch":
                context = " · ".join(f"{s['reference']} {F.price(s['trigger_level'])}" for s in steps
                                     if s.get("trigger_level") is not None)
                support = base_payload["structural_support_level"]
                if support is not None:
                    context += choose(" · soporte (contexto) ", " · support (context) ") + F.price(support)
                events.append({
                    "cik": cik, "strategy_id": sid, "ticker": ticker, "event_type": "overextension_watch",
                    "severity": "context", "source": "market", "event_date": ev_dt,
                    "dedup_key": f"overext_watch:{identity}:{fast_cut}",
                    "title": f"{ticker}: {ov['label']}",
                    "detail": f"vProf {F.num(ov['vprof'], 2)} < {F.num(ov['vprof_threshold'], 2)} (FAST {fast_cut}). {context}",
                    "payload": base_payload,
                    "url": f"/company/{ticker}?tab=tecnico&strategy={sid}",
                    "recommends_deep": False,
                })
    return events


def _technical_exit_snapshot(
    ticker: str,
    stock_df: Optional[pd.DataFrame],
    cutoff: str,
    strategy_id: str,
    exit_rules: Optional[Dict[str, Any]] = None,
    tech_cfg: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Compute structural support and deterministic end-of-trend state when OHLCV columns are present."""
    if stock_df is None or stock_df.empty:
        return None
    req = {"date", "open", "high", "low", "close", "volume"}
    if not req.issubset(set(stock_df.columns)):
        return None
    from src.technical.fetch import _session_dates, validate_ohlcv
    sub = stock_df.loc[_session_dates(stock_df["date"]) <= pd.Timestamp(cutoff), sorted(req)]
    if sub.empty:
        return None
    try:
        from src.technical.profile import build_technical_profile

        status, _, df_d = validate_ohlcv(sub.rename(columns={"date": "datetime"}))
        if status == "INVALID":
            return None
        prof = build_technical_profile(ticker, df_d, pd.DataFrame(), cutoff, strategy_id=strategy_id,
                                       exit_rules=exit_rules, cfg=tech_cfg)
        return dict(prof["trend_exit"])
    except (ValueError, KeyError) as exc:
        logger.warning("Cannot evaluate technical exit for %s: %s", ticker, exc)
        return None


def evaluate_triggers(
    conn: sqlite3.Connection,
    cutoff: str,
    market_data: Dict[str, pd.DataFrame],
    online: bool = True,
    cfg: Optional[Dict[str, Any]] = None,
    filings_fetcher=None,
    body_fetcher=None,
    form4_fetcher=None,
    companyfacts_fetcher=None,
    review_kind: str = "update",
    position_fills: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Runs all objective triggers + context signals across active Portfolio & Watchlist.

    Network calls are deduplicated per CIK and strictly incremental via `company_sync_state`.
    Zero LLM calls. Records exact scope in `review_run` + `review_run_item`.
    """
    from src import state as _st

    c = cfg or load_cfg()
    tcfg = c["triggers"]
    sec_cfg = tcfg["sec_events"]
    res_cfg = tcfg["results"]
    dc_cfg = tcfg["deep_check"]
    mkt_cfg = tcfg["market_relative"]
    fresh_cfg = tcfg["freshness"]

    targets = tracked_targets(conn)
    if not targets:
        return {
            "targets": 0, "ciks_checked": 0, "new_events": 0, "triggers_active": 0,
            "review_run_id": None, "price_only": [], "entry_level_hit": [], "deep_required": [],
        }

    rr_cur = conn.execute(
        "INSERT INTO review_run (kind, cutoff, started_at, total_targets) VALUES (?, ?, ?, ?)",
        (review_kind if review_kind in ("macro_general", "deep_check", "update") else "update", cutoff, _now(), len(targets)),
    )
    review_run_id = int(rr_cur.lastrowid)

    bench = mkt_cfg["benchmark_symbol"]
    spy_df = market_data.get(bench)
    strat_cfgs = _strategy_config_map()
    fast_snaps = _latest_fast_status_by_strategy(conn, cutoff)

    # Group targets by CIK so SEC EDGAR is fetched ONCE per company
    by_cik: Dict[str, List[Dict[str, Any]]] = {}
    for t in targets:
        by_cik.setdefault(t["cik"], []).append(t)

    f_fetch = filings_fetcher or (lambda cik, onl, cut: sec_filings(cik, onl, cutoff=cut))
    b_fetch = body_fetcher or _fetch_8k_body
    cf_fetch = companyfacts_fetcher or fin_store.fetch_companyfacts_single

    new_events = 0
    ciks_checked = 0
    always_crit = set(sec_cfg["always_critical_8k_items"])
    lead_item = sec_cfg["leadership_8k_item"]
    lead_min_pts = float(sec_cfg["leadership_min_points"])
    info_items = set(sec_cfg["informative_8k_items"])
    from src import i18n
    item_labels = i18n.pick_map(sec_cfg, "item_labels")
    d13_forms = {f.upper() for f in sec_cfg["activist_13d_forms"]}
    context_forms = {f.upper() for f in sec_cfg.get("context_forms") or []}
    init_lookback = (date.fromisoformat(cutoff) - timedelta(days=int(sec_cfg["initial_lookback_days"]))).isoformat()

    for cik, cik_targets in by_cik.items():
        # Release the write lock before the next company's SEC downloads: the web app (marking an
        # alert as read, logging a trade) must not wait for the whole update.
        conn.commit()
        ticker = cik_targets[0]["ticker"]
        sync_row = conn.execute("SELECT * FROM company_sync_state WHERE cik=?", (cik,)).fetchone()
        last_sec = sync_row["last_sec_filed_at"] if sync_row else None
        last_f4 = sync_row["last_form4_filed_at"] if sync_row else None

        rows: List[Dict[str, Any]] = []
        try:
            all_rows = f_fetch(cik, online, cutoff) or []
            rows = [r for r in all_rows if r.get("filingDate", "") <= cutoff]
            ciks_checked += 1
        except Exception as exc:
            logger.warning("No se pudo leer el índice SEC de %s (%s): %s", ticker, cik, exc)

        # Latest SEC filing date for incremental watermark
        latest_sec_date = max((r.get("filingDate", "") for r in rows), default=last_sec)

        # Earliest active DEEP cutoff among tracked strategies for this CIK (so SEC events after DEEP are checked)
        analyses_by_strat: Dict[str, Optional[sqlite3.Row]] = {
            t["strategy_id"]: latest_done_analysis(conn, cik, t["strategy_id"], cutoff) for t in cik_targets
        }
        deep_cut_by_sid = {sid.upper(): str(a["cutoff"]) for sid, a in analyses_by_strat.items() if a is not None and a["cutoff"]}
        earliest_deep = min(deep_cut_by_sid.values()) if deep_cut_by_sid else None

        def _deep_before(known: str) -> bool:
            return any(c < known for c in deep_cut_by_sid.values())

        # Check if a fresh 10-K or 10-Q arrived after the earliest DEEP -> refresh per-company companyfacts JSON once!
        tenk_all = [r for r in rows if r.get("form") == "10-K"]
        tenq_all = [r for r in rows if r.get("form") == "10-Q"]
        if earliest_deep and online:
            newest_fin = max(
                [r["filingDate"] for r in tenk_all + tenq_all if r.get("filingDate", "") > earliest_deep],
                default=None,
            )
            if newest_fin:
                try:
                    cf_fetch(cik)
                except Exception as exc:
                    logger.warning("No se pudo refrescar companyfacts individual de %s: %s", ticker, exc)

        # --- TRIGGER 3 (company-level): SEC 8-K critical/leadership/context & Schedule 13D ---
        sec_since = init_lookback
        if last_sec:
            # 3-day overlap protects against late-indexed SEC filings; dedup_key avoids duplicates
            sec_since = max(init_lookback, (date.fromisoformat(last_sec) - timedelta(days=3)).isoformat())
        if earliest_deep:
            sec_since = max(sec_since, earliest_deep)
        # A temporary gap in the SEC index or an unrelated DEEP review cannot clear a failed read.
        pending_bodies = {
            r["accession"]: r["event_date"] for r in conn.execute(
                "SELECT event_date, json_extract(payload_json, '$.accession') AS accession FROM monitoring_event "
                "WHERE cik=? AND event_type='sec_8k_context' AND event_date<=? "
                "AND json_extract(payload_json, '$.unread_body')=1", (cik, cutoff))
        }

        for r in rows:
            fdate = r.get("filingDate", "")
            if (fdate <= sec_since and r.get("accessionNumber") not in pending_bodies) or fdate > cutoff:
                continue
            form = str(r.get("form") or "").upper().strip()
            acc = str(r.get("accessionNumber") or "")
            url = _sec_filing_url(cik, acc, r.get("primaryDocument", ""))
            has_deep = _deep_before(fdate)

            if form in d13_forms:
                ev = {
                    "cik": cik, "ticker": ticker, "event_type": "sec_13d",
                    "severity": "trigger" if has_deep else "context", "source": "sec", "event_date": fdate,
                    "dedup_key": f"sec_13d:{cik}:{acc}",
                    "title": f"{ticker}: presentación de {form} (inversor activista > 5 %)",
                    "detail": f"Presentado el {fdate} ante la SEC ({acc}). Conviene revisar el impacto sobre gobierno y asignación de capital.",
                    "payload": {"form": form, "accession": acc},
                    "url": url, "recommends_deep": has_deep,
                }
                new_events += int(record_event(conn, _scope_company_event(ev, deep_cut_by_sid, fdate)))
                continue

            if form in context_forms:
                # Amended reports and passive >5 % holders: context for the company, never an automatic review
                ev = {
                    "cik": cik, "strategy_id": "", "ticker": ticker, "event_type": "sec_context_filing",
                    "severity": "context", "source": "sec", "event_date": fdate,
                    "dedup_key": f"sec_ctx_form:{cik}:{acc}",
                    "title": f"{ticker}: {form} presentado (contexto)",
                    "detail": f"Presentado el {fdate} ante la SEC ({acc}). Solo contexto: no dispara revisión.",
                    "payload": {"form": form, "accession": acc},
                    "url": url, "recommends_deep": False,
                }
                new_events += int(record_event(conn, ev))
                continue
            if form not in ("8-K", "8-K/A"):
                continue
            items = _parse_items(r.get("items"))
            item_set = set(items)
            crit_hit = sorted(always_crit & item_set)
            if crit_hit:
                labels = ", ".join(f"{it} ({item_labels.get(it, it)})" for it in crit_hit)
                ev = {
                    "cik": cik, "ticker": ticker, "event_type": "sec_8k_critical",
                    "severity": "trigger" if has_deep else "context", "source": "sec", "event_date": fdate,
                    "dedup_key": f"sec_8k_crit:{cik}:{acc}",
                    "title": f"{ticker}: {form} crítico — ítem {', '.join(crit_hit)}",
                    "detail": f"Presentado el {fdate}: {labels}." + (" Evento corporativo material que recomienda revisar DEEP." if has_deep else " Evento corporativo material (empresa sin análisis DEEP anterior)."),
                    "payload": {"form": form, "accession": acc, "items": items, "critical_items": crit_hit},
                    "url": url, "recommends_deep": has_deep,
                }
                new_events += int(record_event(conn, _scope_company_event(ev, deep_cut_by_sid, fdate)))
            elif lead_item in item_set:
                body = b_fetch(cik, r, online)
                ctx_key = f"sec_8k_ctx:{cik}:{acc}"
                if not body:
                    if conn.execute(
                        "SELECT 1 FROM monitoring_event WHERE dedup_key IN (?, ?) "
                        "AND COALESCE(json_extract(payload_json, '$.unread_body'), 0)=0",
                        (ctx_key, f"sec_8k_lead:{cik}:{acc}"),
                    ).fetchone():
                        continue  # Losing the cache cannot reverse a successful read.
                    # Unreadable text (no network, SEC error): say so and read it again on the next run
                    # instead of filing it as an informative change.
                    pending_bodies[acc] = fdate
                    ev = {
                        "cik": cik, "ticker": ticker, "event_type": "sec_8k_context",
                        "severity": "context", "source": "sec", "event_date": fdate,
                        "dedup_key": ctx_key,
                        "title": f"{ticker}: {form} 5.02 pendiente de lectura (cambio en dirección o consejo)",
                        "detail": f"Presentado el {fdate} (ítems {', '.join(items)}). No se pudo leer el texto; se intentará de nuevo en la próxima actualización para comprobar si hay relevo de CEO o CFO.",
                        "payload": {"form": form, "accession": acc, "items": items, "unread_body": True},
                        "url": url, "recommends_deep": False,
                    }
                    new_events += int(record_event(conn, ev))
                    continue
                affected = {sid for sid, when in deep_cut_by_sid.items() if when < fdate}
                if pending_bodies.pop(acc, None):
                    # Only a verified reading of THIS filing can settle it in a later review.
                    for sid in deep_cut_by_sid.keys() - affected:
                        row = conn.execute("SELECT content FROM result WHERE analysis_id=? AND name='evidence'",
                                           (analyses_by_strat[sid]["id"],)).fetchone()
                        evidence = json.loads(row["content"]) if row else {}
                        if acc not in reviewed_bodies(evidence):
                            affected.add(sid)
                    has_deep = bool(affected)
                lsig = S.leadership_auditor([{"items": items, "filed_at": fdate, "text": body}])
                if (lsig.value or 0.0) >= lead_min_pts:
                    ev = {
                        "cik": cik, "ticker": ticker, "event_type": "sec_8k_leadership",
                        "severity": "trigger" if has_deep else "context", "source": "sec", "event_date": fdate,
                        "dedup_key": f"sec_8k_lead:{cik}:{acc}",
                        "title": f"{ticker}: relevo en alta dirección (CEO/CFO) en {form} 5.02",
                        "detail": f"Presentado el {fdate}: {lsig.detail}." + (" Recomienda revisar DEEP." if has_deep else " Solo informativo (sin análisis DEEP anterior)."),
                        "payload": {"form": form, "accession": acc, "items": items, "points": lsig.value, "leadership_detail": lsig.detail},
                        "url": url, "recommends_deep": has_deep,
                    }
                    ev = _assign_scope(ev, sorted(affected))
                    # The «pending reading» notice of this filing gives way to the leadership alert
                    conn.execute("DELETE FROM monitoring_event WHERE dedup_key=? AND status='unread' AND "
                                 "json_extract(payload_json, '$.unread_body')=1", (ctx_key,))
                    conn.execute("UPDATE monitoring_event SET payload_json=json_set(json_remove(payload_json, "
                                 "'$.unread_body'), '$.recovered', 1), title=?, detail=? WHERE dedup_key=? AND "
                                 "json_extract(payload_json, '$.unread_body')=1",
                                 (f"{ticker}: {form} 5.02 leído", f"{fdate} ({acc})", ctx_key))
                elif (lsig.value or 0.0) > 0:
                    ev = {
                        "cik": cik, "strategy_id": "", "ticker": ticker, "event_type": "sec_8k_context",
                        "severity": "context", "source": "sec", "event_date": fdate,
                        "dedup_key": ctx_key,
                        "title": f"{ticker}: relevo ordenado en la dirección ({form} 5.02)",
                        "detail": f"Presentado el {fdate}: {lsig.detail}. Un relevo planificado es contexto; no dispara revisión.",
                        "payload": {"form": form, "accession": acc, "items": items, "points": lsig.value, "leadership_detail": lsig.detail},
                        "url": url, "recommends_deep": False,
                    }
                else:
                    ev = {
                        "cik": cik, "strategy_id": "", "ticker": ticker, "event_type": "sec_8k_context",
                        "severity": "context", "source": "sec", "event_date": fdate,
                        "dedup_key": ctx_key,
                        "title": f"{ticker}: {form} 5.02 informativo (consejero o retribución)",
                        "detail": f"Presentado el {fdate} (ítems {', '.join(items)}). Sin relevo de CEO ni CFO; no dispara revisión.",
                        "payload": {"form": form, "accession": acc, "items": items},
                        "url": url, "recommends_deep": False,
                    }
                new_events += int(record_event(conn, ev))
            elif info_items & item_set:
                hit_info = sorted(info_items & item_set)
                labels = ", ".join(item_labels.get(it, it) for it in hit_info)
                ev = {
                    "cik": cik, "strategy_id": "", "ticker": ticker, "event_type": "sec_8k_context",
                    "severity": "context", "source": "sec", "event_date": fdate,
                    "dedup_key": f"sec_8k_ctx:{cik}:{acc}",
                    "title": f"{ticker}: {form} informativo ({labels})",
                    "detail": f"Presentado el {fdate} (ítems {', '.join(items)}). Solo contexto.",
                    "payload": {"form": form, "accession": acc, "items": items},
                    "url": url, "recommends_deep": False,
                }
                new_events += int(record_event(conn, ev))

        # --- TRIGGER 4 (company-level): Form 4 insiders ---
        ins_events, latest_f4_new = _evaluate_insiders_for_cik(
            cik, ticker, rows, cutoff, earliest_deep or "", online, c, form4_fetcher=form4_fetcher
        )
        for iev in ins_events:
            iev = _scope_company_event(iev, deep_cut_by_sid, iev.pop("known_date", None) or iev["event_date"])
            new_events += int(record_event(conn, iev))
            if iev["event_type"] == "insider_sale_cluster":
                _drop_folded_sales(conn, iev, int(c["triggers"]["insiders"]["aggregation_window_days"]))

        # Update per-company incremental sync watermark (held back to an 8-K whose text is still unread)
        sec_mark = max(filter(None, [last_sec, latest_sec_date]), default=None)
        if pending_bodies:
            sec_mark = min(filter(None, [sec_mark, *pending_bodies.values()]))
        upsert(
            conn,
            "company_sync_state",
            {
                "cik": cik,
                "ticker": ticker,
                "last_sec_filed_at": sec_mark,
                "last_form4_filed_at": max(filter(None, [last_f4, latest_f4_new]), default=None),
                "last_news_date": sync_row["last_news_date"] if sync_row else None,
                "last_calendar_sync": sync_row["last_calendar_sync"] if sync_row else None,
                "last_updated_at": _now(),
            },
            ["cik"],
        )

        # --- Strategy-specific triggers: Results, Deep Check, Relative Drawdown vs SPY, Freshness ---
        stock_df = market_data.get(ticker)
        cur_price, cur_price_dt = _price_on_or_before(stock_df, cutoff, total_return=False)

        for t in cik_targets:
            sid = t["strategy_id"]
            # --- Strategy exit monitoring (Portfolio only: FAST deterioration + overextension vProf/SMA) ---
            for fev in _evaluate_fast_and_overextension_exit(
                t, cutoff, stock_df, strat_cfgs.get(sid.upper()), fast_snaps.get(sid.upper()), conn=conn
            ):
                new_events += int(record_event(conn, fev))

            a = analyses_by_strat.get(sid)
            if a is None:
                # Company tracked without DEEP yet: check 30d drawdown vs SPY as context only
                rel30 = _relative_return(
                    stock_df, spy_df,
                    (date.fromisoformat(cutoff) - timedelta(days=int(mkt_cfg["short_window_days"]))).isoformat(),
                    cutoff,
                )
                if rel30 and rel30["relative_ret"] <= -float(mkt_cfg["drawdown_30d_pct"]):
                    ev = {
                        "cik": cik, "strategy_id": sid, "ticker": ticker, "event_type": "relative_drop_30d",
                        "severity": "context", "source": "market", "event_date": rel30["end_date"],
                        "dedup_key": f"rel30_nodeep:{cik}:{sid}:{cutoff[:7]}",
                        "title": f"{ticker}: caída relativa de {rel30['relative_ret'] * 100:.1f} % en 30 días frente a SPY",
                        "detail": (
                            f"Acción {rel30['stock_ret'] * 100:+.1f} % frente a SPY {rel30['spy_ret'] * 100:+.1f} % "
                            f"({rel30['start_date']} → {rel30['end_date']}). Aún sin análisis DEEP asignado."
                        ),
                        "payload": rel30, "url": "/portfolio" if t["in_portfolio"] else "/watchlist",
                        "recommends_deep": False,
                    }
                    new_events += int(record_event(conn, ev))
                continue

            deep_cut = a["cutoff"]
            aid = int(a["id"])

            # --- TRIGGER 1: New 10-K or >= 2 new 10-Q since last DEEP ---
            new_10ks = [r for r in tenk_all if deep_cut < r.get("filingDate", "") <= cutoff]
            new_10qs = [r for r in tenq_all if deep_cut < r.get("filingDate", "") <= cutoff]
            # Deduplicate by reportDate
            seen_k_rep = {}
            for r in new_10ks:
                seen_k_rep.setdefault(r.get("reportDate") or r["accessionNumber"], r)
            uniq_10ks = sorted(seen_k_rep.values(), key=lambda x: x["filingDate"], reverse=True)
            seen_q_rep = {}
            for r in new_10qs:
                seen_q_rep.setdefault(r.get("reportDate") or r["accessionNumber"], r)
            uniq_10qs = sorted(seen_q_rep.values(), key=lambda x: x["filingDate"], reverse=True)

            if len(uniq_10ks) >= int(res_cfg["new_10k_count"]):
                latest_k = uniq_10ks[0]
                ev = {
                    "cik": cik, "strategy_id": sid, "ticker": ticker, "event_type": "new_10k",
                    "severity": "trigger", "source": "sec", "event_date": latest_k["filingDate"],
                    "dedup_key": f"new_10k:{cik}:{sid}:{aid}:{latest_k['accessionNumber']}",
                    "title": f"{ticker}: nuevo informe anual 10-K publicado ({latest_k['filingDate']})",
                    "detail": (
                        f"Nuevo 10-K (cierre {latest_k.get('reportDate') or '?'}) posterior al último DEEP ({deep_cut}). "
                        "Conviene rehacer DEEP a ciegas con el ejercicio completo."
                    ),
                    "payload": {"accession": latest_k["accessionNumber"], "report_date": latest_k.get("reportDate"), "analysis_id": aid},
                    "url": _sec_filing_url(cik, latest_k["accessionNumber"], latest_k.get("primaryDocument", "")),
                    "recommends_deep": True,
                }
                new_events += int(record_event(conn, ev))
            elif len(uniq_10qs) >= int(res_cfg["new_10q_count"]):
                latest_q = uniq_10qs[0]
                dates_txt = ", ".join(r["filingDate"] for r in uniq_10qs[:3])
                ev = {
                    "cik": cik, "strategy_id": sid, "ticker": ticker, "event_type": "two_new_10q",
                    "severity": "trigger", "source": "sec", "event_date": latest_q["filingDate"],
                    "dedup_key": f"two_10q:{cik}:{sid}:{aid}:{latest_q['accessionNumber']}",
                    "title": f"{ticker}: {len(uniq_10qs)} nuevos informes trimestrales 10-Q desde el último DEEP",
                    "detail": f"Publicados tras el DEEP del {deep_cut}: {dates_txt}. Conviene revisar DEEP a ciegas.",
                    "payload": {"count": len(uniq_10qs), "dates": [r["filingDate"] for r in uniq_10qs], "analysis_id": aid},
                    "url": _sec_filing_url(cik, latest_q["accessionNumber"], latest_q.get("primaryDocument", "")),
                    "recommends_deep": True,
                }
                new_events += int(record_event(conn, ev))
            elif len(uniq_10qs) == 1:
                q1 = uniq_10qs[0]
                ev = {
                    "cik": cik, "strategy_id": sid, "ticker": ticker, "event_type": "new_10q_context",
                    "severity": "context", "source": "sec", "event_date": q1["filingDate"],
                    "dedup_key": f"one_10q:{cik}:{sid}:{aid}:{q1['accessionNumber']}",
                    "title": f"{ticker}: 1 nuevo trimestre 10-Q publicado ({q1['filingDate']})",
                    "detail": f"Trimestre cerrado {q1.get('reportDate') or '?'} revisado por la capa determinista de seguimiento.",
                    "payload": {"accession": q1["accessionNumber"], "report_date": q1.get("reportDate"), "analysis_id": aid},
                    "url": _sec_filing_url(cik, q1["accessionNumber"], q1.get("primaryDocument", "")),
                    "recommends_deep": False,
                }
                new_events += int(record_event(conn, ev))

            # --- TRIGGER 2: Deterministic deep check (Layer 1 + Layer 2, zero LLM) ---
            try:
                dc = TRK.evaluate_deterministic(
                    conn, a, cutoff,
                    price_override=cur_price, price_date_override=cur_price_dt,
                    record_checks=True,
                )
                ass = dc["assessment"]
                rs = dc["rules_summary"]
                path_closest = dc["path_info"].get("closest")
                has_new_q = bool(dc["has_new_filings"] or uniq_10ks or uniq_10qs)
                hit_level = ass["thesis_level"] >= int(dc_cfg["min_alert_level"])
                hit_inv = bool(dc_cfg["trigger_on_invalidation"]) and rs["inv_triggered"] >= 1
                hit_missed = bool(dc_cfg["trigger_on_missed_milestone"]) and rs["missed"] >= 1
                hit_bear = bool(dc_cfg["trigger_on_bear_path"]) and (
                    (dc["path_info"].get("new_quarters", 0) > 0 and path_closest == "bear")
                    or dc["heading"] == "bear"
                )
                if hit_level or hit_inv or hit_missed or hit_bear:
                    period_key = dc.get("latest_period") or cutoff[:7]
                    ev = {
                        "cik": cik, "strategy_id": sid, "ticker": ticker, "event_type": "deep_check_deviation",
                        "severity": "trigger", "source": "deep_check", "event_date": cutoff,
                        "dedup_key": f"deep_dev:{cik}:{sid}:{aid}:{period_key}:{ass['thesis_level']}:{rs['inv_triggered']}:{rs['missed']}",
                        "title": (
                            f"{ticker}: desviación fundamental — alerta nivel {ass['alert_level']} "
                            f"({ass['thesis_state']})"
                        ),
                        "detail": (
                            f"Seguimiento determinista ({'con nuevos trimestres' if has_new_q else 'hitos/reglas'}): "
                            f"{ass['reason']}. {dc['path_info'].get('note', '')}"
                        ),
                        "payload": {
                            "analysis_id": aid, "thesis_state": ass["thesis_state"],
                            "alert_level": ass["alert_level"], "thesis_level": ass["thesis_level"],
                            "inv_triggered": rs["inv_triggered"], "missed": rs["missed"],
                            "path_closest": path_closest, "new_critical_reds": dc["new_critical_reds"],
                        },
                        "url": f"/deep/{aid}",
                        "recommends_deep": True,
                    }
                    new_events += int(record_event(conn, ev))
                    # One unread deviation per analysis: a change of level replaces the unread previous one
                    conn.execute(
                        "DELETE FROM monitoring_event WHERE event_type='deep_check_deviation' AND cik=? AND strategy_id=? "
                        "AND status='unread' AND dedup_key<>? AND json_extract(payload_json, '$.analysis_id')=?",
                        (cik, sid, ev["dedup_key"], aid),
                    )
            except Exception as exc:
                logger.warning("Deterministic deep check failed for %s (%s): %s", ticker, sid, exc)

            # --- TRIGGER 5: Strong relative drawdown vs SPY ---
            rel_deep = _relative_return(stock_df, spy_df, deep_cut, cutoff)
            if rel_deep and rel_deep["relative_ret"] <= -float(mkt_cfg["drawdown_since_deep_pct"]):
                ev = {
                    "cik": cik, "strategy_id": sid, "ticker": ticker, "event_type": "relative_drop_since_deep",
                    "severity": "trigger", "source": "market", "event_date": rel_deep["end_date"],
                    "dedup_key": f"rel_deep:{cik}:{sid}:{aid}",
                    "title": f"{ticker}: caída relativa de {rel_deep['relative_ret'] * 100:.1f} % frente a SPY desde el último DEEP",
                    "detail": (
                        f"Desde {deep_cut} hasta {rel_deep['end_date']}: {ticker} {rel_deep['stock_ret'] * 100:+.1f} % "
                        f"frente a SPY {rel_deep['spy_ret'] * 100:+.1f} % (umbral −{mkt_cfg['drawdown_since_deep_pct'] * 100:.0f} %). "
                        "Conviene revisar si el mercado descuenta algo que cambió en el negocio."
                    ),
                    "payload": {**rel_deep, "analysis_id": aid},
                    "url": f"/deep/{aid}",
                    "recommends_deep": True,
                }
                new_events += int(record_event(conn, ev))

            short_start = (date.fromisoformat(cutoff) - timedelta(days=int(mkt_cfg["short_window_days"]))).isoformat()
            rel_30 = _relative_return(stock_df, spy_df, short_start, cutoff)
            if rel_30 and rel_30["relative_ret"] <= -float(mkt_cfg["drawdown_30d_pct"]):
                ev = {
                    "cik": cik, "strategy_id": sid, "ticker": ticker, "event_type": "relative_drop_30d",
                    "severity": "trigger", "source": "market", "event_date": rel_30["end_date"],
                    "dedup_key": f"rel_30d:{cik}:{sid}:{cutoff[:7]}",
                    "title": f"{ticker}: caída relativa de {rel_30['relative_ret'] * 100:.1f} % en 30 días frente a SPY",
                    "detail": (
                        f"Últimos {mkt_cfg['short_window_days']} días ({rel_30['start_date']} → {rel_30['end_date']}): "
                        f"{ticker} {rel_30['stock_ret'] * 100:+.1f} % vs SPY {rel_30['spy_ret'] * 100:+.1f} % "
                        f"(umbral −{mkt_cfg['drawdown_30d_pct'] * 100:.0f} %)."
                    ),
                    "payload": {**rel_30, "analysis_id": aid},
                    "url": f"/deep/{aid}",
                    "recommends_deep": True,
                }
                new_events += int(record_event(conn, ev))

            # --- TRIGGER 6: Temporal freshness (> 6m Portfolio, > 12m Watchlist) ---
            age_days = (date.fromisoformat(cutoff) - date.fromisoformat(deep_cut)).days
            if t["in_portfolio"] and age_days > int(fresh_cfg["portfolio_max_days"]):
                ev = {
                    "cik": cik, "strategy_id": sid, "ticker": ticker, "event_type": "deep_stale_portfolio",
                    "severity": "trigger", "source": "freshness", "event_date": cutoff,
                    "dedup_key": f"stale_pf:{cik}:{sid}:{aid}",
                    "title": f"{ticker}: análisis DEEP con {age_days} días de antigüedad (Portfolio > {fresh_cfg['portfolio_max_days']} d)",
                    "detail": f"Último DEEP fechado el {deep_cut}. Al estar en Portfolio conviene refrescar la tesis cada 6 meses.",
                    "payload": {"age_days": age_days, "deep_cutoff": deep_cut, "analysis_id": aid, "context": "portfolio"},
                    "url": f"/deep/{aid}",
                    "recommends_deep": True,
                }
                new_events += int(record_event(conn, ev))
            elif t["in_watchlist"] and age_days > int(fresh_cfg["watchlist_max_days"]):
                ev = {
                    "cik": cik, "strategy_id": sid, "ticker": ticker, "event_type": "deep_stale_watchlist",
                    "severity": "trigger", "source": "freshness", "event_date": cutoff,
                    "dedup_key": f"stale_wl:{cik}:{sid}:{aid}",
                    "title": f"{ticker}: análisis DEEP con {age_days} días de antigüedad (Watchlist > {fresh_cfg['watchlist_max_days']} d)",
                    "detail": f"Último DEEP fechado el {deep_cut}. En Watchlist conviene revisar la tesis anualmente.",
                    "payload": {"age_days": age_days, "deep_cutoff": deep_cut, "analysis_id": aid, "context": "watchlist"},
                    "url": f"/deep/{aid}",
                    "recommends_deep": True,
                }
                new_events += int(record_event(conn, ev))

            # --- Automatic technical entry-level check (when NO DEEP review is needed: price-only update) ---
            open_trig_pair = conn.execute(
                f"SELECT COUNT(*) FROM monitoring_event WHERE cik = ? AND {pair_event_sql()} "
                "AND event_date<=? AND recommends_deep = 1 AND status IN ('unread', 'read')",
                (cik, *pair_event_params(sid), cutoff),
            ).fetchone()[0]
            if open_trig_pair == 0 and cur_price_dt and (
                date.fromisoformat(cutoff) - date.fromisoformat(cur_price_dt)
            ).days <= fresh_cfg["technical_max_days"]:
                for lvl_ev in _check_technical_entry_levels(
                    conn, cik, ticker, sid, aid, cur_price, cutoff, position_pct=(position_fills or {}).get(cik)
                ):
                    new_events += int(record_event(conn, lvl_ev))

    # Classify each tracked target into review_run_item (point 27 & point 51 separation)
    price_only_list: List[Dict[str, Any]] = []
    entry_hit_list: List[Dict[str, Any]] = []
    deep_req_list: List[Dict[str, Any]] = []
    unchanged_cnt = 0
    for t in targets:
        ck = t["cik"]
        sid = t["strategy_id"] or "EXTERNAL"
        tk = t["ticker"]
        _st.ensure_company(conn, ck, tk, t.get("name", ""), is_external=(sid == "EXTERNAL"))
        cur_px, _ = _price_on_or_before(market_data.get(tk), cutoff, total_return=False)
        a_row = latest_done_analysis(conn, ck, sid, cutoff)
        open_trig = 0
        if a_row is not None:
            open_trig = int(conn.execute(
                f"SELECT COUNT(*) FROM monitoring_event WHERE cik = ? AND {pair_event_sql()} "
                "AND event_date<=? AND recommends_deep = 1 AND status IN ('unread', 'read')",
                (ck, *pair_event_params(sid), cutoff),
            ).fetchone()[0])
        hit_row = conn.execute(
            "SELECT title FROM monitoring_event WHERE cik = ? AND strategy_id = ? "
            "AND event_type IN ('technical_entry_level_hit', 'technical_tranche_expired') "
            "AND event_date = ? AND status IN ('unread', 'read') LIMIT 1",
            (ck, sid, cutoff),
        ).fetchone()
        if open_trig > 0:
            outcome = "deep_required"
            detail = f"{open_trig} disparador(es) activo(s) de revisión DEEP"
            deep_req_list.append({"cik": ck, "ticker": tk, "strategy_id": sid, "detail": detail})
        elif hit_row is not None:
            outcome = "entry_level_hit"
            detail = hit_row["title"]
            entry_hit_list.append({"cik": ck, "ticker": tk, "strategy_id": sid, "detail": detail, "price_usd": cur_px})
        elif cur_px is not None:
            outcome = "price_only"
            detail = f"Solo ajuste de precio ({F.price(cur_px)})"
            price_only_list.append({"cik": ck, "ticker": tk, "strategy_id": sid, "price_usd": cur_px})
        else:
            outcome = "unchanged"
            detail = "Sin cambios"
            unchanged_cnt += 1
        upsert(
            conn,
            "review_run_item",
            {
                "review_run_id": review_run_id,
                "cik": ck,
                "strategy_id": sid,
                "ticker": tk,
                "outcome": outcome,
                "detail": detail,
                "price_usd": cur_px,
                "expected_return": None,
            },
            ["review_run_id", "cik", "strategy_id"],
        )

    from src.labels import strategy_label as _strat_lbl
    _tk_counts: Dict[str, int] = {}
    for _t in targets:
        _tk_counts[_t["ticker"]] = _tk_counts.get(_t["ticker"], 0) + 1

    def _fmt_item(x: Dict[str, Any]) -> str:
        if _tk_counts.get(x["ticker"], 0) > 1 and x.get("strategy_id"):
            return f"{x['ticker']} ({_strat_lbl(x['strategy_id'])})"
        return x["ticker"]

    conn.execute(
        "UPDATE review_run SET finished_at=?, price_only_count=?, deep_required_count=?, unchanged_count=?, summary_json=? WHERE id=?",
        (
            _now(),
            len(price_only_list) + len(entry_hit_list),
            len(deep_req_list),
            unchanged_cnt,
            json.dumps({
                "price_only": [_fmt_item(x) for x in price_only_list],
                "entry_level_hit": [_fmt_item(x) for x in entry_hit_list],
                "deep_required": [_fmt_item(x) for x in deep_req_list],
                "unique_tickers": len({t["cik"] for t in targets}),
                "total_pairs": len(targets),
            }, ensure_ascii=False),
            review_run_id,
        ),
    )
    conn.commit()
    _st.sync_all_states(conn, as_of=cutoff)
    triggers_active = conn.execute(
        "SELECT COUNT(*) FROM monitoring_event WHERE recommends_deep=1 AND status IN ('unread', 'read')"
    ).fetchone()[0]
    return {
        "targets": len(targets),
        "ciks_checked": ciks_checked,
        "new_events": new_events,
        "triggers_active": triggers_active,
        "review_run_id": review_run_id,
        "price_only": price_only_list,
        "entry_level_hit": entry_hit_list,
        "deep_required": deep_req_list,
    }


def update_event_status(conn: sqlite3.Connection, event_id: int, status: str) -> Dict[str, Any]:
    """Marks a monitoring event as read, dismissed, unread or resolved."""
    st = str(status or "").strip().lower()
    if st not in ("unread", "read", "dismissed", "resolved"):
        raise ValueError(f"Estado de evento inválido: {status}")
    row = conn.execute("SELECT * FROM monitoring_event WHERE id=?", (event_id,)).fetchone()
    if not row:
        raise ValueError(f"Evento {event_id} no encontrado.")
    if st == "unread" and row["status"] in ("resolved", "dismissed"):
        # Reopened: pending again for every strategy it applies to, not only for the ones not yet reviewed
        pl = json.loads(row["payload_json"] or "{}") or {}
        pl.pop("resolved_strategies", None)
        conn.execute(
            "UPDATE monitoring_event SET status=?, decided_at=?, resolved_by_analysis_id=NULL, payload_json=? WHERE id=?",
            (st, _now(), json.dumps(pl, ensure_ascii=False), event_id),
        )
    else:
        conn.execute(
            "UPDATE monitoring_event SET status=?, decided_at=? WHERE id=?",
            (st, _now(), event_id),
        )
    conn.commit()
    return dict(conn.execute("SELECT * FROM monitoring_event WHERE id=?", (event_id,)).fetchone())


def resolve_triggers_for_analysis(
    conn: sqlite3.Connection,
    cik: str,
    strategy_id: str,
    new_analysis_id: int,
    new_cutoff: str,
    event_types: Optional[Sequence[str]] = None,
    reviewed_8k: Optional[set[str]] = None,
) -> int:
    """Closes for `(cik, strategy_id)` the open DEEP-review triggers up to `new_cutoff` (only those of
    `event_types` when given: a review without LLM closes only the numeric ones). A company-level event
    shared with other strategies stays open until each of them has been reviewed."""
    sid = str(strategy_id or "").strip().upper()
    only = f" AND event_type IN ({','.join('?' * len(event_types))})" if event_types else ""
    rows = conn.execute(
        f"SELECT id, strategy_id, event_type, payload_json FROM monitoring_event WHERE cik=? AND {pair_event_sql()} "
        "AND recommends_deep=1 AND status IN ('unread', 'read') AND event_date <= ?" + only,
        (cik, *pair_event_params(sid), new_cutoff, *(event_types or ())),
    ).fetchall()
    now = _now()
    tracked: Optional[set] = None
    if reviewed_8k is not None:
        rows = [r for r in rows if not r["event_type"].startswith("sec_8k_")
                or json.loads(r["payload_json"] or "{}").get("accession") in reviewed_8k]
    for r in rows:
        if r["strategy_id"]:
            conn.execute(
                "UPDATE monitoring_event SET status='resolved', resolved_by_analysis_id=?, decided_at=? WHERE id=?",
                (new_analysis_id, now, r["id"]),
            )
            continue
        pl = json.loads(r["payload_json"] or "{}") or {}
        done = sorted(set(pl.get("resolved_strategies") or []) | {sid})
        scope = pl.get("strategies")
        if scope is None:  # recorded before events carried their strategies: the pairs analysed today
            if tracked is None:
                tracked = {
                    t["strategy_id"].upper() for t in tracked_targets(conn)
                    if t["cik"] == cik and latest_done_analysis(conn, cik, t["strategy_id"], new_cutoff) is not None
                }
            scope = sorted(tracked)
        pl["resolved_strategies"] = done
        if set(scope) <= set(done):
            conn.execute(
                "UPDATE monitoring_event SET status='resolved', resolved_by_analysis_id=?, decided_at=?, payload_json=? "
                "WHERE id=?",
                (new_analysis_id, now, json.dumps(pl, ensure_ascii=False), r["id"]),
            )
        else:
            conn.execute("UPDATE monitoring_event SET payload_json=? WHERE id=?",
                         (json.dumps(pl, ensure_ascii=False), r["id"]))
    conn.commit()
    return len(rows)


def mark_weekly_reviewed(conn: sqlite3.Connection, as_of: Optional[str] = None) -> str:
    """Stores the timestamp of the user's last weekly review for the 'Resumen desde tu última revisión' view."""
    ts = as_of or _now()
    upsert(conn, "monitoring_meta", {"key": "last_weekly_review_at", "value": ts, "updated_at": _now()}, ["key"])
    conn.commit()
    return ts


def get_last_weekly_review(conn: sqlite3.Connection) -> Optional[str]:
    row = conn.execute("SELECT value FROM monitoring_meta WHERE key='last_weekly_review_at'").fetchone()
    return row["value"] if row else None


def get_read_deep_ids(conn: sqlite3.Connection) -> set:
    """Returns the set of DEEP analysis IDs already opened or dismissed from the Home 'ready to read' banner."""
    try:
        row = conn.execute("SELECT value FROM monitoring_meta WHERE key='deep_read_ids'").fetchone()
        if not row or not row["value"]:
            return set()
        raw = json.loads(row["value"])
        return {int(x) for x in raw if str(x).isdigit()} if isinstance(raw, list) else set()
    except Exception:
        return set()


def mark_deep_read(conn: sqlite3.Connection, analysis_ids: Sequence[int]) -> set:
    """Marks one or more DEEP analysis IDs as read so the Home 'ready to read' banner clears automatically."""
    ids = {int(x) for x in analysis_ids if x is not None}
    if not ids:
        return get_read_deep_ids(conn)
    cur = get_read_deep_ids(conn) | ids
    # Keep bounded to the most recent 200 IDs
    kept = sorted(cur)[-200:]
    upsert(
        conn,
        "monitoring_meta",
        {"key": "deep_read_ids", "value": json.dumps(kept), "updated_at": _now()},
        ["key"],
    )
    conn.commit()
    return set(kept)
