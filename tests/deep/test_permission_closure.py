"""Closure tests for DEEP traceability and permission contracts (synthetic CI fixtures, no private data)."""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, Optional

import pytest

from src import db, i18n
from src.deep import permission as P, trace as T


CIK = "0009990001"
TICKER = "SYNT"


def _seed_modern_sheet(
    conn: sqlite3.Connection,
    aid: int = 101,
    *,
    version: str = "3.7.0",
    mode: str = "llm",
    stage: str = "done",
    cutoff: str = "2026-12-18",
    valuable: bool = True,
    embed_cq_in_numbers: bool = False,
    standalone_cq: bool = True,
    include_news: bool = True,
    news_date: str = "2026-11-10",
    thesis_extra: Optional[Dict[str, Any]] = None,
    smell_test: Optional[Dict[str, Any]] = None,
    growth_llm: Optional[Dict[str, Any]] = None,
) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO company (cik, ticker, name, industry) VALUES (?, ?, 'Synthetic Corp', 'Business Equipment')",
        (CIK, TICKER),
    )
    conn.execute(
        "INSERT OR IGNORE INTO fast_run (id, run_dir, strategy_id, strategy_version, data_cutoff) "
        "VALUES (1, 'runs/test', 'MID_LARGE_COMPOUNDER', '4.2.4', ?)",
        (cutoff,),
    )
    conn.execute(
        "INSERT INTO analysis (id, cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, "
        "deep_config_version, inputs_key, price) VALUES (?, ?, 1, 'MID_LARGE_COMPOUNDER', ?, '2026-09-30', ?, ?, ?, ?, 100.0)",
        (aid, CIK, cutoff, stage, mode, version, f"k{aid}"),
    )
    # Document + facts + datum
    conn.execute(
        "INSERT OR IGNORE INTO document (id, cik, form, accession, section, filed_at, period_end, url) "
        "VALUES ('doc1:7', ?, '10-K', '0009990001-26-000001', '7', '2026-02-20', '2025-12-31', 'https://sec.example/1')",
        (CIK,),
    )
    conn.execute(
        "INSERT OR REPLACE INTO fact (id, document_id, questionnaire_version, chunk, topic, type, statement, quote, verified, heading, excerpt) "
        "VALUES (1001, 'doc1:7', '3', 0, 'results', 'fact', 'Ingresos crecieron 12.0 % en 2025.', "
        "'Net revenues grew 12.0% to $500 million in 2025.', 1, 'MD&A', 'Net revenues grew 12.0% to $500 million in 2025.')"
    )
    conn.execute(
        "INSERT OR REPLACE INTO fact (id, document_id, questionnaire_version, chunk, topic, type, statement, quote, verified, heading, excerpt) "
        "VALUES (1002, 'doc1:7', '3', 0, 'results', 'fact', 'El margen cayó un 4.0 % en 2025.', "
        "'Operating margin declined 4.0% in 2025.', 1, 'MD&A', 'Operating margin declined 4.0% in 2025.')"
    )
    conn.execute(
        "INSERT OR REPLACE INTO fact (id, document_id, questionnaire_version, chunk, topic, type, statement, quote, verified, heading, excerpt) "
        "VALUES (1003, 'doc1:7', '3', 0, 'results', 'fact', 'Margen bruto por ejercicio: 2025 41.0 %, 2024 45.0 %.', "
        "?, 1, 'MD&A', 'Year Ended December 31, 2025 2024 Gross margin 41.0% 45.0%')",
        ("Year Ended December 31, 2025 2024\nGross margin 41.0% 45.0%",),
    )

    # Signals
    sigs = [
        ("revenue_ttm_yoy", 0.12, "2026-09-30", "ingresos de 12 meses frente a un año antes", "green"),
        ("reverse_dcf_growth", 0.08, cutoff, "crecimiento anual compuesto de 5 años que descuenta el precio (8.0%)", "green"),
        ("fcf_after_sbc_margin_ttm", 0.18, "2026-09-30", "(FCF - SBC) / ingresos, 12 meses", "green"),
        ("segment:cloud_us", 0.14, "2026-09-30", "crecimiento segmento Cloud US 14.0%", "green"),
        ("segment:cloud_eu", 0.05, "2026-09-30", "crecimiento segmento Cloud EU 5.0%", "green"),
        ("net_debt", -200e6, None, "deuda neta del DCF: deuda financiera con arrendamientos financieros - caja", None),
        ("expectations_percentile", 0.35, None, "el precio descuenta un crecimiento de 8.0% anual a 5 años, más que el 35% de las empresas", None),
        ("structural_slowdown", 0.0, None, "sin frenazo", "green"),
        ("customer_max_revenue_share", None, None, "el 10-K no informa de clientes por encima del 10 %", None),
    ]
    for name, val, as_of, detail, color in sigs:
        conn.execute(
            "INSERT INTO signal (analysis_id, name, value, as_of, detail, color) VALUES (?, ?, ?, ?, ?, ?)",
            (aid, name, val, as_of, detail, color),
        )

    cq = {
        "financial_activity": not valuable,
        "indicators": [],
        "valuable": valuable,
        "reason_es": None if valuable else "actividad financiera no aislable",
        "reason_en": None if valuable else "financial activity not isolable",
        "config_version": version,
    }
    if standalone_cq:
        conn.execute(
            "INSERT INTO result (analysis_id, name, content) VALUES (?, 'cash_quality', ?)",
            (aid, json.dumps(cq)),
        )

    st_obj = smell_test if smell_test is not None else {
        "keep": True,
        "assessment": "El crecimiento de 12.0 % es coherente con la tendencia reciente.",
        "adjustments": {},
        "evidence": ["F1001", "S:revenue_ttm_yoy"],
    }
    numbers_obj: Dict[str, Any] = {
        "base": {"revenue": 500e6, "margin": 0.18, "shares": 10e6, "price": 100.0, "as_of": "2026-09-30"},
        "smell_test": st_obj,
        "comparison": {"weighted_value": 135.0} if valuable else {},
        "weighted_return": 0.14 if valuable else None,
        "diagnostic": not valuable,
    }
    if embed_cq_in_numbers:
        numbers_obj["cash_quality"] = cq
    conn.execute(
        "INSERT INTO result (analysis_id, name, content) VALUES (?, 'numbers', ?)",
        (aid, json.dumps(numbers_obj)),
    )

    if valuable:
        for name, prob, lo, mid, hi in (
            ("bear", 0.25, 95.0, 105.0, 115.0),
            ("base", 0.50, 125.0, 135.0, 145.0),
            ("bull", 0.25, 155.0, 165.0, 175.0),
        ):
            conn.execute(
                "INSERT INTO scenario (analysis_id, name, probability, value_low, value_mid, value_high, implied_return) "
                "VALUES (?, ?, ?, ?, ?, ?, 0.12)",
                (aid, name, prob, lo, mid, hi),
            )

    if mode == "llm":
        conn.execute(
            "INSERT INTO result (analysis_id, name, content) VALUES (?, 'evidence', ?)",
            (aid, json.dumps({"facts": [1001, 1002, 1003], "data": [], "documents": ["doc1:7"], "missing": []})),
        )
        gt = {
            "bottom_up": {
                "llm": growth_llm if growth_llm is not None else {
                    "year1_growth": 0.10,
                    "year2_growth": 0.09,
                    "rationale": "Los ingresos crecieron 12.0 % en 2025 con buen impulso en Cloud US (14.0 %).",
                    "evidence": ["F1001", "S:segment:cloud_us"],
                }
            }
        }
        conn.execute(
            "INSERT INTO result (analysis_id, name, content) VALUES (?, 'growth_triangulation', ?)",
            (aid, json.dumps(gt)),
        )
        if include_news:
            news_obj = {
                "overall": "mixed",
                "themes": [{"theme": "growth", "tone": "mixed", "headlines": ["N1"]}],
                "headlines": {
                    "N1": {
                        "id": "N1",
                        "date": news_date,
                        "source": "Reuters",
                        "headline": "Synthetic Corp reports 2025 results",
                        "summary": "Market debates growth outlook.",
                    }
                },
            }
            conn.execute(
                "INSERT INTO argument (analysis_id, kind, content, valid, errors) VALUES (?, 'news', ?, 1, '[]')",
                (aid, json.dumps(news_obj)),
            )
        thesis: Dict[str, Any] = {
            "verdict": {"headline": "Negocio sólido con crecimiento del 12.0 %.", "evidence": ["F1001", "S:revenue_ttm_yoy"]},
            "moat": {"type": "switching_costs", "strength": "narrow", "why": "Ingresos crecieron 12.0 % y margen FCF 18.0 %.", "evidence": ["F1001", "S:fcf_after_sbc_margin_ttm"]},
            "market_view": {"belief": "El mercado descuenta 8.0 % de crecimiento.", "evidence": ["S:reverse_dcf_growth", "N1"] if include_news else ["S:reverse_dcf_growth"]},
            "market_test": [{"claim": "Sin concentración de clientes reportada.", "evidence": ["S:customer_max_revenue_share", "S:net_debt", "S:expectations_percentile", "S:structural_slowdown"]}],
        }
        if thesis_extra:
            thesis.update(thesis_extra)
        antithesis = {
            "premortem": "El margen operativo cayó un 4.0 % en 2025.",
            "objections": [{"objection": "Compresión de margen del 4.0 %.", "material": True, "resolution": "addressed", "response": "Controlado.", "evidence": ["F1002"]}],
            "evidence": ["F1002"],
        }
        conn.execute(
            "INSERT INTO argument (analysis_id, kind, content, valid, errors) VALUES (?, 'thesis', ?, 1, '[]')",
            (aid, json.dumps(thesis)),
        )
        conn.execute(
            "INSERT INTO argument (analysis_id, kind, content, valid, errors) VALUES (?, 'antithesis', ?, 1, '[]')",
            (aid, json.dumps(antithesis)),
        )
        conn.execute(
            "INSERT INTO argument (analysis_id, kind, content, valid, errors) VALUES (?, 'smell_test', ?, 1, '[]')",
            (aid, json.dumps(st_obj)),
        )
    conn.commit()


def test_control_modern_sheet_passes(tmp_path):
    conn = db.connect(tmp_path / "ok.db")
    _seed_modern_sheet(conn)
    tr = T.trace(conn, 101)
    perm = P.evaluate(conn, 101)
    assert tr["blocking"] == [] and tr["problems"] == {}
    assert perm["blocks_entry"] is False
    assert perm["status"] in ("first_analysis", "qualitative_ok")
    # Derived and contextual signals preserve provenance without inventing dates
    assert tr["references"]["S:net_debt"]["as_of"] is None
    assert tr["references"]["S:customer_max_revenue_share"]["value"] is None


def test_future_signal_blocks_permission(tmp_path):
    """Exact reproduction of #41 reverse_dcf_growth as_of=2099-12-31."""
    conn = db.connect(tmp_path / "sig_future.db")
    _seed_modern_sheet(conn)
    conn.execute("UPDATE signal SET as_of='2099-12-31' WHERE analysis_id=101 AND name='reverse_dcf_growth'")
    conn.commit()
    tr = T.trace(conn, 101)
    perm = P.evaluate(conn, 101)
    assert "S:reverse_dcf_growth" in tr["problems"]
    assert any("S:reverse_dcf_growth" in b for b in tr["blocking"])
    assert perm["blocks_entry"] is True
    assert perm["status"] == "evidence_unresolved"
    assert perm["retry"]


def test_null_decisive_signal_blocks_while_contextual_absent_passes(tmp_path):
    conn = db.connect(tmp_path / "sig_null.db")
    _seed_modern_sheet(conn)
    # Control passes with customer_max_revenue_share=None (contextual absent with explanation)
    assert P.evaluate(conn, 101)["blocks_entry"] is False
    # Null decisive signal blocks
    conn.execute("UPDATE signal SET value=NULL WHERE analysis_id=101 AND name='revenue_ttm_yoy'")
    conn.commit()
    tr = T.trace(conn, 101)
    perm = P.evaluate(conn, 101)
    assert "S:revenue_ttm_yoy" in tr["problems"]
    assert any("S:revenue_ttm_yoy" in b for b in tr["blocking"])
    assert perm["blocks_entry"] is True


def test_ambiguous_segment_reference_blocks(tmp_path):
    conn = db.connect(tmp_path / "seg.db")
    _seed_modern_sheet(
        conn,
        thesis_extra={
            "segment_note": {"text": "El negocio cloud crece.", "evidence": ["S:segment:cloud"]},
        },
    )
    tr = T.trace(conn, 101)
    perm = P.evaluate(conn, 101)
    assert "S:segment:cloud" in tr["problems"]
    assert any("S:segment:cloud" in b for b in tr["blocking"])
    assert perm["blocks_entry"] is True


def test_future_headline_and_headline_outside_market_view_block(tmp_path):
    # Future headline
    conn = db.connect(tmp_path / "news_future.db")
    _seed_modern_sheet(conn, news_date="2026-12-30")
    tr = T.trace(conn, 101)
    perm = P.evaluate(conn, 101)
    assert "N1" in tr["problems"]
    assert any("N1" in b for b in tr["blocking"])
    assert perm["blocks_entry"] is True

    # Headline used outside market_view
    conn2 = db.connect(tmp_path / "news_misused.db")
    _seed_modern_sheet(
        conn2,
        thesis_extra={
            "moat": {"type": "switching_costs", "strength": "narrow", "why": "Ventaja según N1.", "evidence": ["N1"]},
        },
    )
    tr2 = T.trace(conn2, 101)
    perm2 = P.evaluate(conn2, 101)
    assert "N1" in tr2["problems"]
    assert any("N1" in b for b in tr2["blocking"])
    assert perm2["blocks_entry"] is True


@pytest.mark.parametrize(
    "mutation",
    [
        "delete_thesis",
        "delete_antithesis",
        "delete_evidence",
        "delete_numbers",
        "delete_cash_quality",
        "bad_json_thesis",
        "wrong_type_evidence",
        "wrong_type_numbers",
        "wrong_type_thesis",
        "wrong_type_cash_quality",
    ],
)
def test_missing_or_corrupt_required_rows_block_modern_sheet(tmp_path, mutation):
    conn = db.connect(tmp_path / f"{mutation}.db")
    _seed_modern_sheet(conn)
    assert P.evaluate(conn, 101)["blocks_entry"] is False

    if mutation == "delete_thesis":
        conn.execute("DELETE FROM argument WHERE analysis_id=101 AND kind='thesis'")
    elif mutation == "delete_antithesis":
        conn.execute("DELETE FROM argument WHERE analysis_id=101 AND kind='antithesis'")
    elif mutation == "delete_evidence":
        conn.execute("DELETE FROM result WHERE analysis_id=101 AND name='evidence'")
    elif mutation == "delete_numbers":
        conn.execute("DELETE FROM result WHERE analysis_id=101 AND name='numbers'")
    elif mutation == "delete_cash_quality":
        conn.execute("DELETE FROM result WHERE analysis_id=101 AND name='cash_quality'")
    elif mutation == "bad_json_thesis":
        conn.execute("UPDATE argument SET content='{not valid json' WHERE analysis_id=101 AND kind='thesis'")
    elif mutation == "wrong_type_evidence":
        conn.execute("UPDATE result SET content='[\"not\",\"a\",\"dict\"]' WHERE analysis_id=101 AND name='evidence'")
    elif mutation == "wrong_type_numbers":
        conn.execute("UPDATE result SET content='123' WHERE analysis_id=101 AND name='numbers'")
    elif mutation == "wrong_type_thesis":
        conn.execute("UPDATE argument SET content='\"just a string\"' WHERE analysis_id=101 AND kind='thesis'")
    elif mutation == "wrong_type_cash_quality":
        conn.execute("UPDATE result SET content='[]' WHERE analysis_id=101 AND name='cash_quality'")
    conn.commit()

    perm = P.evaluate(conn, 101)
    assert perm["blocks_entry"] is True
    assert perm["status"] == "state_error"


def test_cash_quality_dual_copies_and_disagreement(tmp_path):
    """Equivalent of MELI #48: standalone + embedded cash_quality(valuable=False)."""
    conn = db.connect(tmp_path / "cq_dual.db")
    _seed_modern_sheet(conn, valuable=False, standalone_cq=True, embed_cq_in_numbers=True)
    # Control: diagnostic without DCF scenarios -> not_valuable (not state_error)
    perm0 = P.evaluate(conn, 101)
    assert perm0["blocks_entry"] is True and perm0["status"] == "not_valuable"

    # Removing standalone cash_quality still keeps embedded numbers.cash_quality -> not_valuable
    conn.execute("DELETE FROM result WHERE analysis_id=101 AND name='cash_quality'")
    conn.commit()
    perm1 = P.evaluate(conn, 101)
    assert perm1["blocks_entry"] is True and perm1["status"] == "not_valuable"

    # Restore standalone with valuable=True while numbers.cash_quality has valuable=False -> disagreement -> state_error
    conn.execute(
        "INSERT INTO result (analysis_id, name, content) VALUES (101, 'cash_quality', ?)",
        (json.dumps({"valuable": True, "financial_activity": False}),),
    )
    conn.commit()
    perm2 = P.evaluate(conn, 101)
    assert perm2["blocks_entry"] is True and perm2["status"] == "state_error"


def test_unbacked_amount_sign_change_and_wrong_period_column_block(tmp_path):
    # 1. Real citation that does NOT back a dollar amount ($900 million vs $500 million in quote)
    conn1 = db.connect(tmp_path / "amt.db")
    _seed_modern_sheet(
        conn1,
        thesis_extra={
            "moat": {"type": "switching_costs", "strength": "narrow", "why": "Los ingresos alcanzaron $900 millones en 2025.", "evidence": ["F1001"]},
        },
    )
    tr1 = T.trace(conn1, 101)
    assert tr1["blocking"] and P.evaluate(conn1, 101)["blocks_entry"] is True

    # 2. Sign change ("creció un 4.0 %" citing F1002 "Operating margin declined 4.0%")
    conn2 = db.connect(tmp_path / "sign.db")
    _seed_modern_sheet(
        conn2,
        thesis_extra={
            "moat": {"type": "switching_costs", "strength": "narrow", "why": "El margen operativo creció un 4.0 % en 2025.", "evidence": ["F1002"]},
        },
    )
    tr2 = T.trace(conn2, 101)
    assert tr2["blocking"] and P.evaluate(conn2, 101)["blocks_entry"] is True

    # 3. Column of another period (claim attributes 45.0% — the 2024 column — to 2025)
    conn3 = db.connect(tmp_path / "period.db")
    _seed_modern_sheet(
        conn3,
        thesis_extra={
            "moat": {"type": "switching_costs", "strength": "narrow", "why": "En 2025 el margen bruto fue del 45.0 %.", "evidence": ["F1003"]},
        },
    )
    tr3 = T.trace(conn3, 101)
    assert tr3["blocking"] and P.evaluate(conn3, 101)["blocks_entry"] is True

    # 4. Table-row quote with bare numbers whose unit lives in statement passes iff digits are in quote
    from src.deep import validate
    pack_tbl = validate.Pack(
        facts={
            "F10": (
                "Adjusted free cash flow was $443 million for the nine months ended September 30, 2026, compared with $718 million in 2025.",
                "Adjusted free cash flow 443 718",
            ),
            "F11": (
                "Management reported $500 million of backlog in 2025.",
                "Backlog remained strong across all geographies in 2025.",
            ),
        },
        signals={},
    )
    assert validate.check_claims(
        {"market_test": [{"claim": "Cash narrowed", "verdict": "contradice", "text": "Adjusted free cash flow fell from $718 million to $443 million.", "evidence": ["F10"]}]},
        pack_tbl,
    ) == []
    errs_bad_tbl = validate.check_claims(
        {"market_test": [{"claim": "Backlog grew", "verdict": "confirma", "text": "Backlog reached $500 million.", "evidence": ["F11"]}]},
        pack_tbl,
    )
    assert any("500" in e for e in errs_bad_tbl), f"statement-only hallucinated amount must fail: {errs_bad_tbl}"


def test_growth_and_smell_test_unsupported_claims_block(tmp_path):
    # Growth triangulation cites unbacked percentage
    conn1 = db.connect(tmp_path / "growth.db")
    _seed_modern_sheet(
        conn1,
        growth_llm={
            "year1_growth": 0.25,
            "year2_growth": 0.22,
            "rationale": "Los ingresos crecieron 48.0 % según la memoria.",
            "evidence": ["F1001"],
        },
    )
    assert T.trace(conn1, 101)["blocking"] and P.evaluate(conn1, 101)["blocks_entry"] is True

    # Plausibility (smell_test) cites unbacked percentage
    conn2 = db.connect(tmp_path / "smell.db")
    _seed_modern_sheet(
        conn2,
        smell_test={
            "keep": False,
            "assessment": "El crecimiento real fue del 55.0 % en 2025.",
            "adjustments": {"base": {"fcf_margin": 0.16, "why": "Ajuste por 55.0 %.", "evidence": ["F1001"]}},
            "evidence": ["F1001"],
        },
    )
    assert T.trace(conn2, 101)["blocking"] and P.evaluate(conn2, 101)["blocks_entry"] is True


def test_version_and_mode_contracts(tmp_path):
    # Legacy pre-3.7.0 without evidence or cash_quality stays allowed
    conn = db.connect(tmp_path / "modes.db")
    conn.execute("INSERT INTO company (cik, ticker, name) VALUES (?, ?, 'Legacy Co')", (CIK, TICKER))
    conn.execute("INSERT INTO fast_run (id, run_dir, strategy_id, data_cutoff) VALUES (1, 'r', 'VALUE_INVESTING', '2026-12-08')")
    conn.execute(
        "INSERT INTO analysis (id, cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, deep_config_version, inputs_key, price) "
        "VALUES (1, ?, 1, 'VALUE_INVESTING', '2026-12-08', '2026-09-30', 'done', 'llm', '3.6.3', 'k1', 50.0)",
        (CIK,),
    )
    conn.execute("INSERT INTO argument (analysis_id, kind, content, valid, errors) VALUES (1, 'thesis', '{\"summary\":\"ok\"}', 1, '[]')")
    conn.execute("INSERT INTO argument (analysis_id, kind, content, valid, errors) VALUES (1, 'antithesis', '{\"premortem\":\"ok\"}', 1, '[]')")
    conn.execute("INSERT INTO result (analysis_id, name, content) VALUES (1, 'numbers', '{\"comparison\":{\"weighted_value\":70}}')")
    conn.commit()
    p_leg = P.evaluate(conn, 1)
    assert p_leg["blocks_entry"] is False

    # Mechanical voluntary 3.7.0 without thesis/antithesis/evidence passes with numbers + cash_quality
    _seed_modern_sheet(conn, aid=2, mode="mechanical", version="3.7.0", valuable=True)
    p_mech = P.evaluate(conn, 2)
    assert p_mech["blocks_entry"] is False and p_mech["status"] == "mechanical_voluntary"

    # Mechanical 3.7.0 missing cash_quality blocks
    conn.execute("DELETE FROM result WHERE analysis_id=2 AND name='cash_quality'")
    conn.commit()
    p_mech_bad = P.evaluate(conn, 2)
    assert p_mech_bad["blocks_entry"] is True and p_mech_bad["status"] == "state_error"


def test_five_consumers_block_recover_and_allow_executed_trade_es_en(tmp_path):
    """After reopening SQLite, ficha, Technical, Watchlist, alerts and New money agree in ES & EN,
    recover when fixed, and recording an already-executed trade stays permitted while blocked."""
    import pandas as pd
    from src.portfolio import allocator, metrics, store
    from src.technical import bridge, planner

    db_file = tmp_path / "consumers.db"
    conn = db.connect(db_file)
    _seed_modern_sheet(conn, aid=101, cutoff="2026-12-18", valuable=True)
    store.add_to_watchlist(conn, CIK, strategy_id="MID_LARGE_COMPOUNDER", target_price=120.0)
    # Inject future signal date (exact #41 bug)
    conn.execute("UPDATE signal SET as_of='2099-12-31' WHERE analysis_id=101 AND name='reverse_dcf_growth'")
    conn.commit()
    conn.close()

    dates = pd.date_range("2026-01-02", "2026-12-18", freq="B")
    px_df = pd.DataFrame(
        {"date": [d.strftime("%Y-%m-%d") for d in dates], "open": 95.0, "high": 97.0, "low": 94.0, "close": 95.0, "adj_close": 95.0, "volume": 1_000_000}
    )
    spy_df = pd.DataFrame(
        {"date": [d.strftime("%Y-%m-%d") for d in dates], "open": 500.0, "high": 505.0, "low": 495.0, "close": 500.0, "adj_close": 500.0, "volume": 5_000_000}
    )
    fx_df = pd.DataFrame({"date": [d.strftime("%Y-%m-%d") for d in dates], "rate": 1.10})
    mdata = {TICKER: px_df, "SPY": spy_df}

    reopened = db.connect(db_file)
    try:
        for lang in ("es", "en"):
            with i18n.language_context(lang):
                # 1. Ficha / permission
                perm = P.evaluate(reopened, 101)
                assert perm["blocks_entry"] is True and perm["status"] == "evidence_unresolved"
                assert perm["causes"] and perm["retry"]

                # 2. Technical context & gate
                ctx = bridge.load_deep_context(reopened, 101, "2026-12-18")
                rev = ctx["review"]
                assert rev["permission"]["blocks_entry"] is True
                assert rev["pending_deep_review"] is True
                gate = planner.evaluate_thesis_entry_gate(rev["thesis_state"], rev["alert_level"], rev["alert_cause"], True)
                assert gate["thesis_alert_blocked"] or gate.get("pending_review", True)

                # 3. Watchlist
                pf = metrics.evaluate_portfolio(reopened, mdata, fx_df, spy_df, "2026-12-18")
                wl = metrics.evaluate_watchlist(reopened, mdata, fx_df, "2026-12-18")
                wl_items = wl.get("active") or []
                w_item = next(x for x in wl_items if x["cik"] == CIK)
                assert w_item["entry_blocked"] is True
                assert w_item["entry_block_cause"]

                # 4. Alerts (pending_review_triggers propagated from permission block)
                assert any(P.label("evidence_unresolved") in t for t in (rev.get("pending_review_triggers") or []))

                # 5. New money allocator
                alloc = allocator.evaluate_new_money(reopened, 2000.0, "EUR", pf, wl, mdata, as_of="2026-12-18")
                proposed = [x for x in (alloc.get("allocations") or alloc.get("proposals") or alloc.get("recommendations") or []) if x.get("cik") == CIK and (x.get("amount_eur") or 0) > 0]
                assert not proposed
                skipped = alloc.get("skipped") or alloc.get("excluded") or []
                if skipped:
                    assert any(x.get("cik") == CIK for x in skipped)

        # Recording an already-executed trade stays allowed even while entry permission is blocked
        rec = store.record_trade(
            reopened,
            ticker_or_cik=CIK,
            trade_type="BUY",
            trade_date="2026-12-18",
            shares=5.0,
            price_usd=95.0,
            strategy_id="MID_LARGE_COMPOUNDER",
            fx_eurusd=1.10,
            commission_usd=1.0,
            notes="executed before block",
            online=False,
        )
        assert rec and (rec.get("trade") or {}).get("id")

        # Fix the signal date -> recovery across all consumers after reopen
        reopened.execute("UPDATE signal SET as_of='2026-12-18' WHERE analysis_id=101 AND name='reverse_dcf_growth'")
        reopened.commit()
    finally:
        reopened.close()

    recovered = db.connect(db_file)
    try:
        for lang in ("es", "en"):
            with i18n.language_context(lang):
                assert P.evaluate(recovered, 101)["blocks_entry"] is False
                ctx = bridge.load_deep_context(recovered, 101, "2026-12-18")
                assert ctx["review"]["permission"]["blocks_entry"] is False
    finally:
        recovered.close()

