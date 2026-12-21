"""What the company says, checked by Python: the structured data of the reading (`datum` table) turned
into numbers.

- Guidance against what was reported: revenue and GAAP EPS of each guided period.
- Adjusted EPS against GAAP EPS in the earnings releases.
- One-offs of the last 12 months: the starting margin without them.
- Revenue of the acquired companies: organic growth.
- Future dates that may move the price.

Only verified data (quote found and its numbers in the quote) of documents filed on or before the
cutoff is used.
"""
import json
import re
import sqlite3
import unicodedata
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

from src.deep.capital import raw_facts
from src.deep.config import load
from src.deep.read import number_in, reading_version
from src.deep.signals import Signal, _d, quarters, ttm
from src.financials.facts import CompanyFacts


def data(conn: sqlite3.Connection, doc_ids: List[str], kind: str,
         profile: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    version = reading_version(profile)
    marks = ",".join("?" * len(doc_ids)) or "''"
    rows = conn.execute(f"SELECT x.*, d.filed_at, d.form, d.section, d.period_end, d.url FROM datum x JOIN document d ON d.id=x.document_id "
                        f"WHERE x.verified=1 AND x.kind=? AND x.questionnaire_version=? AND d.id IN ({marks}) ORDER BY d.filed_at",
                        (kind, version, *doc_ids)).fetchall()
    return [dict(r, fields=json.loads(r["fields"])) for r in rows]


# ---------------------------------------------------------------------------
# Fiscal calendar
# ---------------------------------------------------------------------------

def fiscal_years(cik: str, cutoff: str) -> Dict[int, str]:
    """{fiscal year as the company names it: its end date}: the fiscal year of the first 10-K that
    reported each yearly period."""
    first: Dict[str, Tuple[str, int]] = {}
    for tag in ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "NetIncomeLoss"):
        for unit in raw_facts(cik).get(tag, {}).get("units", {}).values():
            for f in unit:
                if f.get("form") != "10-K" or f.get("fp") != "FY" or not f.get("start") or f["filed"] > cutoff or not f.get("fy"):
                    continue
                if not 350 <= (_d(f["end"]) - _d(f["start"])).days <= 380:
                    continue
                if f["end"] not in first or f["filed"] < first[f["end"]][0]:
                    first[f["end"]] = (f["filed"], f["fy"])
    return {fy: end for end, (_, fy) in sorted(first.items())}


def period_end(cal: Dict[int, str], fy: int, q: int) -> Optional[str]:
    """End of quarter q (0: the whole year) of fiscal year fy; years after the last known are extrapolated."""
    if not cal:
        return None
    last = max(cal)
    end = cal.get(fy) or (_d(cal[last]) + timedelta(days=round(365.25 * (fy - last)))).isoformat()
    return end if q == 0 else (_d(end) - timedelta(days=round(91.31 * (4 - q)))).isoformat()


def actual(cf: CompanyFacts, metric: str, end: str, q: int) -> Optional[float]:
    """Reported value of a guided period; EPS on the share basis after every known split (see guidance_check)."""
    from src.deep.signals import eps_on_latest_basis

    concept = "revenue" if metric == "revenue" else "eps_diluted"
    if q == 0:
        for e, f in cf.annual.get(concept, {}).items():
            if abs((_d(e) - _d(end)).days) <= 20:
                return f.val if concept == "revenue" else eps_on_latest_basis(cf, f.val, f.filed)
        if concept == "revenue":
            t = ttm(quarters(cf, "revenue"))
            return t[1] if t and abs((_d(t[0]) - _d(end)).days) <= 20 else None
        return None
    q_pt = next((f for f in cf.quarters.get(concept, []) if f.val is not None and abs((_d(f.end) - _d(end)).days) <= 20), None)
    if q_pt is None:
        return None
    return q_pt.val if concept == "revenue" else eps_on_latest_basis(cf, q_pt.val, q_pt.filed)


def guidance_check(conn, doc_ids: List[str], cf: CompanyFacts, cik: str, cutoff: str,
                   profile: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """[{metric, fiscal_year, fiscal_quarter, end, low, high, actual, result, issued}]: for every guided
    period already reported, the last guidance issued before the period ended against the reported value."""
    cal = fiscal_years(cik, cutoff)
    latest: Dict[tuple, Dict[str, Any]] = {}
    for d in data(conn, doc_ids, "guidance", profile=profile):
        if d["filed_at"] > cutoff:
            continue
        f = d["fields"]
        try:
            key = (f["metric"], int(f["fiscal_year"]), int(f.get("fiscal_quarter") or 0))
            low, high = float(f["low"]), float(f["high"] if f.get("high") is not None else f["low"])
        except (KeyError, TypeError, ValueError):
            continue
        if key[0] not in ("revenue", "eps_gaap"):
            continue
        reported = (low, high)
        factor: Optional[float] = 1.0
        limitation: Optional[str] = None
        if key[0] == "eps_gaap":
            # EPS guidance keeps its figure and basis; it is normalised once to the basis after later splits.
            # If the issuer has multiple share classes with conflicting splits, abstain instead of transferring a factor.
            from src.financials.facts import conflicting_class_splits, split_factor_after
            evs = getattr(cf, "split_events", None) or []
            if conflicting_class_splits(evs, d["filed_at"], "9999-12-31", cover_classes=getattr(cf, "cover_classes", None)):
                factor = None
                limitation = (
                    "clases de acciones con factores de split distintos tras la guía: "
                    "no se compara el BPA consolidado sin clase explícita"
                )
            else:
                factor = split_factor_after(evs, d["filed_at"], "9999-12-31")
                low, high = low / factor, high / factor
        end = period_end(cal, key[1], key[2])
        if not end or d["filed_at"] > end:
            continue                                          # guidance given after the period closed
        a = None if limitation else actual(cf, key[0], end, key[2])
        if a and not 0.5 <= a / ((low + high) / 2 or 1) <= 2:
            continue                                          # mislabelled period (a quarter read as the year)
        if key not in latest or d["filed_at"] >= latest[key]["issued"]:
            latest[key] = {"metric": key[0], "fiscal_year": key[1], "fiscal_quarter": key[2], "end": end,
                           "low": min(low, high), "high": max(low, high), "issued": d["filed_at"], "url": d["url"], "quote": d["quote"],
                           "reported_low": min(reported), "reported_high": max(reported), "split_factor": factor,
                           "limitation": limitation}
    out = []
    for g in sorted(latest.values(), key=lambda g: (g["end"], g["metric"])):
        if g.get("limitation"):
            g["actual"] = None
            g["result"] = None
        else:
            a = actual(cf, g["metric"], g["end"], g["fiscal_quarter"])
            g["actual"] = a
            g["result"] = None if a is None else "por debajo" if a < g["low"] else "por encima" if a > g["high"] else "dentro"
        out.append(g)
    return out


def guidance_signals(checks: List[Dict[str, Any]], cutoff: str) -> List[Signal]:
    done = [g for g in checks if g["result"]]
    if not done:
        return [Signal("guidance_checked", 0.0, cutoff, "sin guía publicada en cifras en las notas de resultados leídas, "
                       "o sin periodos guiados ya cerrados")]
    miss = [g for g in done if g["result"] == "por debajo"]
    label = {"revenue": "ingresos", "eps_gaap": "BPA GAAP"}
    detail = "; ".join(f"{label[g['metric']]} {'año' if g['fiscal_quarter'] == 0 else 'T' + str(g['fiscal_quarter'])} "
                       f"FY{g['fiscal_year']}: guía {_n(g['low'], g['metric'])}–{_n(g['high'], g['metric'])}, real {_n(g['actual'], g['metric'])}"
                       f" ({g['result']})" for g in done)
    return [Signal("guidance_miss_share", len(miss) / len(done), done[-1]["end"], f"{len(miss)} de {len(done)} por debajo de la guía: {detail}"),
            Signal("guidance_checked", float(len(done)), done[-1]["end"], f"{len(done)} periodos con guía comparada")]


def _n(v: float, metric: str) -> str:
    return f"{v:.2f} $" if metric == "eps_gaap" else f"{v / 1e6:,.0f} M$"


# ---------------------------------------------------------------------------
# Adjusted against GAAP earnings
# ---------------------------------------------------------------------------

def adjusted_signal(conn, doc_ids: List[str],
                    profile: Optional[Dict[str, Any]] = None) -> List[Signal]:
    rows = {}
    for d in data(conn, doc_ids, "adjusted_eps", profile=profile):
        f = d["fields"]
        try:
            gaap, adj = float(f["gaap"]), float(f["adjusted"])
            key = (int(f["fiscal_year"]), int(f.get("fiscal_quarter") or 0))
        except (KeyError, TypeError, ValueError):
            continue
        if gaap > 0:
            rows[key] = (adj, gaap, d["filed_at"])
    if not rows:
        return []
    keys = sorted(rows)
    detail = "; ".join(f"FY{y} {'año' if q == 0 else 'T' + str(q)}: ajustado {rows[(y, q)][0]:.2f} $ frente a GAAP {rows[(y, q)][1]:.2f} $"
                       for y, q in keys)
    adj, gaap, filed = rows[keys[-1]]
    return [Signal("adjusted_to_gaap_eps", adj / gaap, filed, f"BPA ajustado / BPA oficial del último periodo; evolución: {detail}")]


# ---------------------------------------------------------------------------
# One-offs and organic growth
# ---------------------------------------------------------------------------

def tax_rate(cf: CompanyFacts) -> float:
    v = load()["valuation"]
    lo, hi = v["tax_rate_bounds"]
    tax, pre = ttm(quarters(cf, "income_tax_expense")), ttm(quarters(cf, "pretax_income"))
    rate = tax[1] / pre[1] if tax and pre and pre[1] > 0 else float(v["fallback_tax_rate"])
    return min(hi, max(lo, rate))


NON_CASH = re.compile(r"(?i)impair|deterior|write.?(down|off)|non.?cash|amortiz|depreci|stock.?based|acciones")
GAIN = re.compile(r"(?i)refund|gain|benefit|reimburs|recover|devoluci|reembols|ganancia|beneficio|recuper")
# Cash actually paid or received in the period, in the original English of the filing or in a translation.
_PAID = re.compile(r"(?i)\b(?:paid|pays?|payments?|cash outflows?|disbursed|settled in cash|remitted|pag(?:o|ó|ado|ada|amos|aron)|desembols\w*|abon(?:o|ó|ado))\b")
_RECEIVED = re.compile(r"(?i)\b(?:received|collected|cash inflows?|proceeds|cobr(?:o|ó|ado|ada|amos)|recibi(?:do|da|mos|eron))\b")
_NO_CASH = re.compile(r"(?i)\b(?:reversal|reversed|revers\w*|provision\w*|provisi[oó]n\w*|accru\w*|devengo|reserve[sd]?|dotaci[oó]n)\b")
_TAX_ITEM = re.compile(r"(?i)\b(?:tax(?:es)?|impuestos?|icms|difal|vat|iva|withholding|retenci[oó]n)\b")
_AMOUNT = re.compile(r"\$\s*(\d[\d,]*(?:\.\d+)?)\s*(mil millones|millones|million|billion|thousand|miles|mil)?\b", re.I)
_AMOUNT_SCALE = {"thousand": 1e3, "miles": 1e3, "mil": 1e3, "million": 1e6, "millones": 1e6, "billion": 1e9, "mil millones": 1e9}


def cash_evidence(amount: float, quote: str, fields: Dict[str, Any], gain: bool) -> Dict[str, Any]:
    """The part of a one-off proven to have been paid (or, for a gain, received) in cash in its period.

    An explicit `cash_paid_usd` written in the quote counts; otherwise the quote must say the money was paid
    (received) and give the amount next to it, or name the one-off amount itself together with that verb.
    A provision, its reversal or an accrual is not a payment. A partial payment is prorated."""
    explicit = fields.get("cash_paid_usd")
    if isinstance(explicit, (int, float)) and number_in(float(explicit), quote, "usd"):
        paid = min(abs(float(explicit)), abs(amount))
        return {"cash": paid, "share": paid / abs(amount) if amount else 0.0, "basis": "cash_paid_usd"}
    verb = (_RECEIVED if gain else _PAID).search(quote or "")
    if not verb:
        why = "provisión, reversión o devengo sin pago" if _NO_CASH.search(quote or "") else "la cita no acredita un pago"
        return {"cash": 0.0, "share": 0.0, "basis": why}
    tail = quote[verb.end():verb.end() + 120]
    m = _AMOUNT.search(tail)
    if m:
        paid = float(m.group(1).replace(",", "")) * _AMOUNT_SCALE.get((m.group(2) or "").lower(), 1.0)
        if paid > 0:
            paid = min(paid, abs(amount))
            return {"cash": paid, "share": paid / abs(amount) if amount else 0.0, "basis": "importe pagado en la cita"}
    if number_in(abs(amount), quote, "usd") and not _NO_CASH.search(quote[:verb.start()][-40:]):
        return {"cash": abs(amount), "share": 1.0, "basis": "pago del importe citado"}
    return {"cash": 0.0, "share": 0.0, "basis": "pago sin importe comprobable"}


def scaled(amount: float, period_revenue: Optional[float]) -> float:
    """Dollars of an amount the reader may have copied from a table «in thousands» or «in millions»: the
    smallest scale at which it is at least 0.1 % of the revenue of its period."""
    if not period_revenue:
        return amount
    for k in (1, 1e3, 1e6):
        if abs(amount) * k >= 0.001 * period_revenue:
            return amount * k
    return amount


_ONE_OFF_STOP = {
    "de", "del", "la", "el", "las", "los", "en", "por", "con", "para", "un", "una", "y", "o", "a", "al",
    "of", "the", "in", "for", "and", "or", "to", "from", "with", "on", "at",
    "gastos", "gasto", "costes", "coste", "costos", "costo", "partidas", "partida",
    "relacionados", "relacionadas", "relacionado", "relacionada", "incurridos", "incurridas",
    "asociados", "asociadas", "asociado", "asociada", "registrados", "registradas",
    "reconocidos", "reconocidas", "recibidos", "recibidas", "netos", "netas", "neto", "neta",
    "expenses", "expense", "costs", "cost", "related", "incurred", "associated", "net",
    "trimestre", "semestre", "meses", "ano", "quarter", "months", "year",
}
_PERIOD_TOKEN = re.compile(r"^(?:[1-4][tq]|q[1-4]|[12]s|\d+m|fy\d{2,4}|\d{4})$")


def _concept_tokens(text: str) -> set:
    norm = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii").lower()
    toks = re.findall(r"[a-z0-9]+", norm)
    return {t for t in toks if len(t) >= 2 and t not in _ONE_OFF_STOP and not _PERIOD_TOKEN.match(t)}


def _periods_overlap(end_a: str, months_a: int, end_b: str, months_b: int) -> bool:
    """True when (end - months*30d, end] windows overlap."""
    ea, eb = _d(end_a), _d(end_b)
    sa = ea - timedelta(days=30 * months_a)
    sb = eb - timedelta(days=30 * months_b)
    return max(sa, sb) < min(ea, eb)


def one_offs(conn, doc_ids: List[str], cf: CompanyFacts, ttm_end: str,
             profile: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """After-tax cash effect of the one-offs of the last 12 months that the reading identified with a
    quote: costs are added back to the margin and one-off gains (refunds, gains on sales) taken out.
    Per concept, the figure covering the most months up to 12 (no annualizing); overlapping shorter
    sub-periods (e.g. 3m/6m inside a 9m cumulative disclosure) are deduplicated into the wider period.
    An effect in margin points becomes dollars with the revenue of its period. Impairments and other
    non-cash items do not count: the starting margin is a cash margin."""
    rev = dict(quarters(cf, "revenue"))
    rate = tax_rate(cf)
    candidates: List[Dict[str, Any]] = []
    for d in data(conn, doc_ids, "one_off", profile=profile):
        f = d["fields"]
        if f.get("recurring") or NON_CASH.search(str(f.get("concept", ""))):
            continue                       # the starting margin is a cash margin: impairments do not move it
        end, months = f.get("period_end") or d["period_end"], int(f.get("months") or 3)
        try:
            if not end or months > 12 or not 0 <= (_d(ttm_end) - _d(end)).days <= 366 - 30 * months:
                continue
        except ValueError:
            continue
        amount = f.get("amount_usd")
        base = sum(v for e, v in rev.items() if 0 <= (_d(end) - _d(e)).days < 30 * months) or None
        if amount is None and f.get("margin_points") is not None:
            amount = float(f["margin_points"]) * base if base else None
        elif amount is not None and not number_in(amount, d["quote"] or "", "usd"):
            amount = scaled(float(amount), base)
        if amount is None:
            continue
        gain = bool(GAIN.search(str(f.get("concept", ""))))
        sign = -1.0 if gain else 1.0
        signed_amt = sign * abs(float(amount))
        ce = cash_evidence(abs(float(amount)), d["quote"] or "", f, gain)
        candidates.append({
            "concept": f.get("concept"), "amount": signed_amt, "months": months, "end": end,
            "quote": d["quote"], "url": d["url"], "form": d["form"], "datum": d["id"],
            "cash": sign * ce["cash"], "cash_basis": ce["basis"],
            "tax_item": bool(_TAX_ITEM.search(f"{f.get('concept', '')} {d['quote'] or ''}")),
            "_key": str(f.get("concept", "")).strip().lower(),
            "_tokens": _concept_tokens(f.get("concept", "")),
        })
    # Keep wider cumulative periods first so 9m/12m supersede nested 3m/6m disclosures
    candidates.sort(key=lambda x: (-x["months"], -_d(x["end"]).toordinal(), -abs(x["amount"])))
    kept: List[Dict[str, Any]] = []
    for cand in candidates:
        subsumed = False
        for prev in kept:
            if prev["amount"] * cand["amount"] <= 0:
                continue
            if not _periods_overlap(prev["end"], prev["months"], cand["end"], cand["months"]):
                continue
            near_amt = abs(prev["amount"] - cand["amount"]) <= 0.15 * max(abs(prev["amount"]), abs(cand["amount"]))
            same_key = prev["_key"] == cand["_key"]
            if prev["end"] == cand["end"] and prev["months"] == cand["months"]:
                if same_key or near_amt:
                    subsumed = True
                    break
            else:
                ta, tb = prev["_tokens"], cand["_tokens"]
                inter = len(ta & tb)
                union = len(ta | tb)
                jacc = (inter / union) if union else 0.0
                if same_key or jacc >= 0.50 or (inter >= 1 and near_amt):
                    subsumed = True
                    break
        if not subsumed:
            kept.append(cand)
    items, sensitivity = [], []
    for it in kept:
        row = {k: v for k, v in it.items() if not k.startswith("_")}
        # A tax item is already a tax: it gets no further tax shield.
        row["after_tax"] = row["cash"] * (1.0 if row["tax_item"] else 1 - rate)
        if row["cash"]:
            items.append(row)
        else:
            row["after_tax_if_paid"] = row["amount"] * (1.0 if row["tax_item"] else 1 - rate)
            sensitivity.append(row)
    return {"items": items, "pre_tax": sum(i["cash"] for i in items), "after_tax": sum(i["after_tax"] for i in items),
            "tax_rate": rate, "sensitivity": sensitivity,
            "sensitivity_after_tax": sum(i["after_tax_if_paid"] for i in sensitivity),
            "rule": "solo el pago no recurrente comprobado en caja del periodo; sin evidencia, ajuste cero y sensibilidad aparte"}


def organic(conn, doc_ids: List[str], cf: CompanyFacts,
            profile: Optional[Dict[str, Any]] = None) -> List[Signal]:
    """Revenue growth of 12 months without what the acquired companies added (reading of the MD&A)."""
    rev = quarters(cf, "revenue")
    now, prior = ttm(rev), ttm(rev, 4)
    if not now or not prior or not prior[1]:
        return []
    acq = [d for d in data(conn, doc_ids, "acquired_revenue", profile=profile) if d["fields"].get("amount_usd")]
    total = now[1] / prior[1] - 1
    if not acq:
        return [Signal("organic_revenue_growth", total, now[0], "la lectura no identifica ingresos de empresas compradas: "
                       "todo el crecimiento cuenta como propio")]
    last = acq[-1]
    added = float(last["fields"]["amount_usd"]) * min(12, int(last["fields"].get("months") or 12)) / max(1, int(last["fields"].get("months") or 12))
    return [Signal("organic_revenue_growth", (now[1] - added) / prior[1] - 1, now[0],
                   f"crecimiento de 12 meses {total:.1%}, de él {added / prior[1]:.1%} por empresas compradas "
                   f"({added / 1e6:,.0f} M$ según el {last['form']} de {last['filed_at']})")]


def future_dates(conn, doc_ids: List[str], cutoff: str,
                 profile: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    out, seen = [], set()
    for d in data(conn, doc_ids, "date", profile=profile):
        when, what = str(d["fields"].get("date", "")), str(d["fields"].get("event", "")).strip()
        if when[:10] <= cutoff[: len(when[:10])] or (when, what.lower()) in seen:
            continue
        seen.add((when, what.lower()))
        out.append({"date": when, "event": what, "quote": d["quote"], "url": d["url"], "filed_at": d["filed_at"]})
    return sorted(out, key=lambda x: x["date"])
