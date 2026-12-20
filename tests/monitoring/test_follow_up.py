"""Context filings, unread 8-Ks, localized alerts, Home visibility and one update at a time."""
from __future__ import annotations

import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

from src import i18n
from src.db import connect
from src.monitoring import update as mon_update
from src.monitoring.triggers import evaluate_triggers, localize_event
from src.screening.config.settings import settings

from tests.monitoring.test_triggers import _MKT_MARCH, _seed_pair


def _filing(form, day, acc, items=""):
    return {"form": form, "filingDate": day, "reportDate": "", "accessionNumber": acc, "primaryDocument": "d.htm",
            "items": items}


CONTEXT = [_filing("10-K/A", "2026-03-02", "0001-26-000031"), _filing("10-Q/A", "2026-03-03", "0001-26-000032"),
           _filing("SC 13G", "2026-03-04", "0001-26-000033"), _filing("8-K", "2026-03-05", "0001-26-000034", "4.02")]


def test_amendments_and_passive_holders_are_context_and_402_still_triggers(tmp_path: Path):
    conn = connect(tmp_path / "t.db")
    _seed_pair(conn, "VALUE_INVESTING", "2026-01-15", in_portfolio=True)
    run = lambda: evaluate_triggers(conn, "2026-03-25", _MKT_MARCH, online=False, filings_fetcher=lambda *a: CONTEXT,
                                    body_fetcher=lambda *a: "")
    run()
    rows = conn.execute("SELECT event_type, severity, recommends_deep, title FROM monitoring_event "
                        "WHERE event_type IN ('sec_context_filing', 'sec_8k_critical') ORDER BY event_date").fetchall()
    assert [(r["event_type"], r["severity"], r["recommends_deep"]) for r in rows] == [
        ("sec_context_filing", "context", 0), ("sec_context_filing", "context", 0),
        ("sec_context_filing", "context", 0), ("sec_8k_critical", "trigger", 1)]
    first = conn.execute("SELECT COUNT(*) FROM monitoring_event").fetchone()[0]
    run()                                                        # second update: no duplicates
    assert conn.execute("SELECT COUNT(*) FROM monitoring_event").fetchone()[0] == first


def test_an_unread_8k_stays_pending_after_another_one_is_read(tmp_path: Path):
    conn = connect(tmp_path / "t.db")
    _seed_pair(conn, "VALUE_INVESTING", "2026-01-15", in_portfolio=True)
    filings = [_filing("8-K", "2026-03-10", "0001-26-000041", "5.02"), _filing("8-K", "2026-03-18", "0001-26-000042", "5.02")]
    body = "Item 5.02. The Board accepted the resignation of Jane Doe as Chief Executive Officer effective immediately."
    reader = lambda cik, row, onl: body if row["accessionNumber"].endswith("42") else ""
    evaluate_triggers(conn, "2026-03-25", _MKT_MARCH, online=False, filings_fetcher=lambda *a: filings, body_fetcher=reader)
    kinds = {r["dedup_key"].split(":")[-1]: r["event_type"] for r in conn.execute(
        "SELECT dedup_key, event_type FROM monitoring_event WHERE event_type LIKE 'sec_8k%'")}
    assert kinds == {"0001-26-000041": "sec_8k_context", "0001-26-000042": "sec_8k_leadership"}
    assert conn.execute("SELECT last_sec_filed_at FROM company_sync_state").fetchone()[0] == "2026-03-10"
    evaluate_triggers(conn, "2026-03-26", _MKT_MARCH, online=False, filings_fetcher=lambda *a: filings,
                      body_fetcher=lambda *a: "")
    assert conn.execute("SELECT COUNT(*) FROM monitoring_event WHERE event_type='sec_8k_context'").fetchone()[0] == 1
    conn.close()


def test_unread_filing_survives_a_later_review_and_a_temporary_index_gap(tmp_path):
    conn = connect(tmp_path / "t.db")
    _seed_pair(conn, "VALUE_INVESTING", "2026-01-15", in_portfolio=True)
    old = _filing("8-K", "2026-03-10", "0001-26-000041", "5.02")
    new = _filing("10-Q/A", "2026-03-22", "0001-26-000043")

    def update(day, rows, body=""):
        evaluate_triggers(conn, day, _MKT_MARCH, online=False, filings_fetcher=lambda *a: rows,
                          body_fetcher=lambda *a: body)
        return conn.execute("SELECT last_sec_filed_at FROM company_sync_state").fetchone()[0]

    assert update("2026-03-25", [old, new]) == old["filingDate"]
    conn.execute("UPDATE analysis SET cutoff='2026-03-15'")
    assert update("2026-03-26", [new]) == old["filingDate"]
    body = "Item 5.02. The Board accepted the resignation of Jane Doe as Chief Executive Officer effective immediately."
    for day in ("2026-03-27", "2026-03-28"):
        assert update(day, [old, new], body) == new["filingDate"]
        events = conn.execute("SELECT event_type, recommends_deep FROM monitoring_event WHERE event_type LIKE 'sec_8k%'")
        assert [tuple(r) for r in events] == [("sec_8k_leadership", 1)]
    conn.close()


def test_structured_alerts_are_shown_in_the_active_language_and_prose_is_kept():
    ev = {"event_type": "sec_8k_critical", "ticker": "DECK", "event_date": "2026-03-05", "title": "DECK: 8-K crítico — ítem 4.02",
          "detail": "x", "payload_json": '{"form": "8-K", "accession": "a", "critical_items": ["4.02"]}'}
    with i18n.language_context("en"):
        out = localize_event(ev)
        assert out["title"] == "DECK: critical 8-K — item 4.02" and "Accounting restatement" in out["detail"]
        prose = {**ev, "event_type": "sec_8k_leadership", "title": "DECK: relevo en alta dirección"}
        assert localize_event(prose)["title"] == "DECK: relevo en alta dirección"
    assert localize_event(ev)["title"] == "DECK: 8-K crítico — ítem 4.02"


def test_home_hides_alerts_of_companies_no_longer_followed(tmp_path, monkeypatch):
    from src.ui.app import create_app

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    conn = connect()
    _seed_pair(conn, "VALUE_INVESTING", "2026-01-15", in_portfolio=False)          # active Watchlist
    evaluate_triggers(conn, "2026-03-25", _MKT_MARCH, online=False, filings_fetcher=lambda *a: CONTEXT[:1],
                      body_fetcher=lambda *a: "")
    client = TestClient(create_app())
    marker = "10-K/A presentado"
    assert marker in client.get("/").text
    conn.execute("UPDATE watchlist_item SET status='archived'")
    conn.commit()
    assert marker not in client.get("/").text
    assert marker in client.get("/company/DECK?strategy=value_investing&tab=novedades").text
    conn.execute("UPDATE watchlist_item SET status='active'")
    conn.commit()
    assert marker in client.get("/").text
    conn.close()


def test_a_second_update_waits_for_the_running_one(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    trace = []

    def worker(name, hold):
        with mon_update.serialized_update():
            trace.append(f"{name}+")
            with mon_update.serialized_update():                # nested call in the same thread: no deadlock
                time.sleep(hold)
            trace.append(f"{name}-")

    first = threading.Thread(target=worker, args=("a", 0.6))
    first.start()
    time.sleep(0.2)
    second = threading.Thread(target=worker, args=("b", 0.0))
    second.start()
    first.join()
    second.join()
    assert trace == ["a+", "a-", "b+", "b-"]
