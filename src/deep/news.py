"""News headlines of the year before the cutoff (Finnhub, free plan, optional) and their tone.

Context only: the tone never enters a score or a signal. One LLM call per company groups the headlines in
themes with their tone; Python checks that every headline it cites exists. The thesis may cite headlines
only for «what the market believes».
Without FINNHUB_API_KEY in .env this step is skipped. Finnhub keeps about one year of news, so a cutoff
older than that gets fewer or no headlines.
"""
import json
import logging
import os
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import requests

from src.db import upsert
from src.deep.validate import check_forbidden
from src.deep.collect import cache_dir
from src.deep.config import load, prompt

logger = logging.getLogger(__name__)
URL = "https://finnhub.io/api/v1/company-news"


def _month(ticker: str, start: str, end: str, key: Optional[str], online: bool) -> Optional[list]:
    """Headlines of one window (Finnhub returns at most about 250 per request: about three months of a
    large company, so the year is asked month by month). A window that has closed is cached for good."""
    dest = cache_dir() / "news" / f"{ticker}_{start}_{end}.json"
    if dest.is_file():
        return json.loads(dest.read_text(encoding="utf-8"))
    if not key or not online:
        return None
    for attempt in range(4):
        r = requests.get(URL, params={"symbol": ticker, "from": start, "to": end, "token": key}, timeout=30)
        if r.status_code == 429 and attempt < 3:
            time.sleep(2 * (attempt + 1))
            continue
        r.raise_for_status()
        rows = r.json()
        break
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    return rows


def headlines(ticker: str, cutoff: str, online: bool) -> Optional[List[Dict[str, Any]]]:
    """[{id, date, source, headline, summary}] latest first, at most max_headlines spread over the year
    (the same number per month); None without a key and without cache."""
    cfg = load()["news"]
    key = os.getenv(cfg["key_env"])
    end, first = date.fromisoformat(cutoff), date.fromisoformat(cutoff) - timedelta(days=cfg["lookback_days"])
    months = []
    while end > first:
        start = max(first, end - timedelta(days=30))
        rows = _month(ticker, start.isoformat(), end.isoformat(), key, online)
        if rows is None:
            return None
        months.append(rows)
        end = start - timedelta(days=1)
    per_month = max(1, cfg["max_headlines"] // len(months))
    seen, out = set(), []
    for rows in months:
        taken = 0
        for x in sorted(rows, key=lambda x: -x.get("datetime", 0)):
            d = datetime.fromtimestamp(x.get("datetime", 0), timezone.utc).date().isoformat()
            h = (x.get("headline") or "").strip()
            if not first.isoformat() <= d <= cutoff or not h or h.lower() in seen or taken >= per_month:
                continue
            seen.add(h.lower())
            taken += 1
            out.append({"id": f"N{len(out) + 1}", "date": d, "source": x.get("source", ""), "headline": h,
                        "summary": (x.get("summary") or "")[: cfg["summary_chars"]]})
    return out


def check(answer: Dict[str, Any], ids: set) -> List[str]:
    from src.contracts import NEWS_TONES, normalize_tone

    errors = []
    ov = normalize_tone(answer.get("overall"))
    if not ov or not isinstance(answer.get("themes"), list):
        errors.append("Falta el tono general o la lista de temas")
    else:
        answer["overall"] = ov
    if answer.get("summary") and not answer.get("themes"):
        errors.append("Resumen sin titulares citados")
    for i, t in enumerate(answer.get("themes") or []):
        tn = normalize_tone(t.get("tone"))
        if tn not in NEWS_TONES:
            errors.append(f"themes[{i}]: tono no válido")
        else:
            t["tone"] = tn
        bad = [h for h in t.get("headlines") or [] if h not in ids]
        if not t.get("headlines") or bad:
            errors.append(f"themes[{i}]: titulares inexistentes o vacíos {bad}")
    return errors + check_forbidden(answer)


def tone(conn: sqlite3.Connection, aid: int, company: str, ticker: str, cutoff: str, online: bool, *, rows=None) -> str:
    """Optional context. Exclude stale or invalid summaries without blocking the analysis."""
    if rows is None:
        rows = headlines(ticker, cutoff, online)
    if not rows:
        conn.execute("DELETE FROM argument WHERE analysis_id=? AND kind='news'", (aid,))
        conn.commit()
        return "skipped"
    lines = "\n".join(f"{r['id']} [{r['date']} · {r['source']}] {r['headline']}" + (f" — {r['summary']}" if r["summary"] else "")
                      for r in rows)
    user = prompt("news.md").format(company=company, ticker=ticker, cutoff=cutoff, n=len(rows), headlines=lines)
    from src.deep.argue import ask_valid
    key, answer, errors = ask_valid(conn, f"news:{ticker}", user, lambda a: check(a, {r["id"] for r in rows}),
                                    "news_system.md", optional=True)
    if answer is None:
        return "waiting"
    if errors:
        answer = {}
    # Market-view claims can cite the original headlines even when the tone was rejected.
    answer["headlines"] = {r["id"]: r for r in rows}
    upsert(conn, "argument", {"analysis_id": aid, "kind": "news", "llm_key": key, "content": answer,
                              "valid": int(not errors), "errors": errors}, ["analysis_id", "kind"])
    conn.commit()
    return "invalid" if errors else "done"
