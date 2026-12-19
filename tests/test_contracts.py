"""Regression tests for language-neutral internal contracts, segment parsing, and SCHEMA_18."""
from __future__ import annotations

import sqlite3

from src import contracts as C, db, labels
from src.deep import growth, news, reconcile, signals, tracking, validate, write
from src.technical import planner


def test_canonical_normalizers_accept_english_and_legacy_spanish():
    assert C.normalize_thesis_state("intact") == "intact"
    assert C.normalize_thesis_state("intacta") == "intact"
    assert C.normalize_thesis_state("reforzada") == "strengthened"
    assert C.normalize_thesis_state("debilitada") == "weakened"
    assert C.normalize_thesis_state("rota") == "broken"

    assert C.normalize_confidence("high") == "high"
    assert C.normalize_confidence("alta") == "high"
    assert C.normalize_confidence("medio") == "medium"
    assert C.normalize_confidence("baja") == "low"
    assert C.normalize_confidence("unknown") is None

    assert C.normalize_fact_type("hecho") == "fact"
    assert C.normalize_fact_type("declaración") == "statement"
    assert C.normalize_fact_type("inferencia") == "inference"

    assert C.normalize_fact_topic("negocio") == "business"
    assert C.normalize_fact_topic("guía") == "guidance"
    assert C.normalize_fact_topic("otro") == "other"

    assert C.normalize_tone("positivo") == "positive"
    assert C.normalize_tone("negativo") == "negative"
    assert C.normalize_tone("neutro") == "neutral"
    assert C.normalize_tone("mixto") == "mixed"

    assert C.normalize_resolution("respondida") == "rebutted"
    assert C.normalize_resolution("riesgo") == "risk"
    assert C.normalize_resolution("bajista") == "bear"

    assert C.normalize_slowdown_verdict("temporal") == "temporary"
    assert C.normalize_slowdown_verdict("incierto") == "uncertain"
    assert C.normalize_slowdown_verdict("estructural") == "structural"

    assert C.normalize_moat_strength("fuerte") == "strong"
    assert C.normalize_moat_strength("media") == "moderate"
    assert C.normalize_moat_strength("débil") == "weak"

    assert C.normalize_moat_type("efectos de red") == "network_effects"
    assert C.normalize_moat_type("intangibles (marca, patentes, licencias)") == "intangibles"
    assert C.normalize_moat_type("ninguna") == "none"

    assert C.normalize_reconcile_verdict("mejora") == "improved"
    assert C.normalize_reconcile_verdict("sin_cambios_materiales") == "no_material_change"
    assert C.normalize_reconcile_verdict("deterioro") == "deteriorated"
    assert C.normalize_reconcile_verdict("cambio_de_criterio") == "criteria_change"

    assert C.normalize_reconcile_area("valoracion") == "valuation"
    assert C.normalize_reconcile_area("hitos") == "milestones"

    assert C.normalize_bias("optimista") == "optimistic"
    assert C.normalize_bias("prudente") == "conservative"
    assert C.normalize_bias("en línea") == "in_line"

    assert C.normalize_alert_cause("precio") == "price"
    assert C.normalize_alert_cause("tesis") == "thesis"
    assert C.normalize_alert_cause("ambos") == "both"
    assert C.normalize_alert_cause("ninguna") == "none"


def test_parse_segment_detail_bilingual():
    es_tot = C.parse_segment_detail("ingresos de 12 meses 1,250 M$ (62 % de los ingresos totales)")
    assert es_tot == {"months": 12, "rev_m": 1250.0, "share": 0.62, "is_total_basis": True, "parent": None}

    es_child = C.parse_segment_detail("ingresos de 3 meses 310 M$ (18 % del total del eje, parte de NorthAmerica)")
    assert es_child == {"months": 3, "rev_m": 310.0, "share": 0.18, "is_total_basis": False, "parent": "NorthAmerica"}

    en_tot = C.parse_segment_detail("12-month revenue $1,250M (62% of total revenue)")
    assert en_tot == {"months": 12, "rev_m": 1250.0, "share": 0.62, "is_total_basis": True, "parent": None}

    en_child = C.parse_segment_detail("3-month revenue $310M (18% of axis total, part of NorthAmerica)")
    assert en_child == {"months": 3, "rev_m": 310.0, "share": 0.18, "is_total_basis": False, "parent": "NorthAmerica"}

    assert C.parse_geo_share("ingresos de 12 meses 500 M$ (40 % de los ingresos totales)") == 0.40
    assert C.parse_geo_share("12-month revenue $500M (40% of total revenue)") == 0.40


def test_validators_and_gates_accept_both_canonical_and_legacy_spanish():
    pack = validate.Pack({"F1": ("Revenue grew.", "Revenue grew.")}, {"S:revenue_yoy": 0.12})

    # Growth bottom-up confidence
    for conf in ("high", "alta"):
        ans = {"year1_growth": 0.10, "year2_growth": 0.08, "range_y1_y2": {"low": 0.05, "high": 0.12},
               "confidence": conf, "rationale": "Solid order book", "evidence": ["F1"]}
        assert growth.check_bottom_up(ans, pack) == []
        assert ans["confidence"] == "high"

    # News tone
    for tn in ("positive", "positivo"):
        n_ans = {"overall": tn, "themes": [{"theme": "Product", "tone": tn, "text": "Launch", "headlines": ["N1"]}]}
        assert news.check(n_ans, {"N1"}) == []
        assert n_ans["overall"] == "positive"
        assert n_ans["themes"][0]["tone"] == "positive"

    # Reconcile verdict & area
    rec_es = {
        "headline_shift": "Higher margin.",
        "verdict": "mejora",
        "changes": [{"area": "valoracion", "change": "Value +10%", "cause": "New 10-K", "evidence": ["D1"], "grounded_in_new_evidence": True}],
    }
    assert reconcile._check_reconcile_answer(rec_es, {"D1"}) == []
    assert rec_es["verdict"] == "improved"
    assert rec_es["changes"][0]["area"] == "valuation"

    # Technical thesis gate accepts both Spanish and English inputs
    g_es = planner.evaluate_thesis_entry_gate("debilitada", 1, "tesis", False)
    g_en = planner.evaluate_thesis_entry_gate("weakened", 1, "thesis", False)
    assert g_es["fundamental_blocked"] is True
    assert g_en["fundamental_blocked"] is True
    assert g_es["thesis_state"] == "weakened"

    g_price = planner.evaluate_thesis_entry_gate("intacta", 3, "precio", False)
    assert g_price["fundamental_blocked"] is False
    assert g_price["alert_cause"] == "price"

    # Labels translate both canonical English and legacy Spanish cleanly
    assert labels.thesis_state_label("strengthened") == "Tesis reforzada"
    assert labels.thesis_state_label("reforzada") == "Tesis reforzada"
    assert labels.reconcile_verdict_label("improved") == "Mejora"
    assert labels.projection_bias_label("optimistic") == "optimista"


def test_schema_18_migrates_legacy_spanish_columns_idempotently(tmp_path):
    p = tmp_path / "legacy.db"
    conn = sqlite3.connect(p)
    conn.row_factory = sqlite3.Row
    # Apply migrations up to SCHEMA_17
    conn.execute("PRAGMA foreign_keys = OFF")
    for n, script in enumerate(db.MIGRATIONS[:17], start=1):
        conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {n};\nCOMMIT;")
    conn.execute("INSERT INTO company (cik, ticker, name) VALUES ('0000000001', 'AAA', 'Alpha')")
    conn.execute(
        "INSERT INTO fast_run (id, run_dir, strategy_id, strategy_version, data_cutoff, imported_at) "
        "VALUES (1, 'r1', 'VALUE_INVESTING', '2.2.1', '2026-09-30', '2026-10-01')"
    )
    conn.execute(
        "INSERT INTO analysis (id, cik, fast_run_id, strategy_id, cutoff, stage, mode) "
        "VALUES (1, '0000000001', 1, 'VALUE_INVESTING', '2026-09-30', 'done', 'llm')"
    )
    conn.execute(
        "INSERT INTO fact (document_id, questionnaire_version, chunk, topic, type, statement, quote, verified) "
        "VALUES ('d1', '2', 0, 'guia', 'hecho', 's', 'q', 1)"
    )
    conn.execute(
        "INSERT INTO review (analysis_id, cik, reviewed_at, cutoff, reason, thesis_state, alert_level, alert_label, alert_cause) "
        "VALUES (1, '0000000001', '2026-10-02', '2026-10-01', 'test', 'debilitada', 2, 'Salida posible', 'tesis')"
    )
    conn.execute(
        "INSERT INTO technical_plan (cik, strategy_id, ticker, analysis_id, cutoff, plan_status, thesis_state, alert_level, created_at) "
        "VALUES ('0000000001', 'VALUE_INVESTING', 'AAA', 1, '2026-10-01', 'ENTER_INITIAL', 'reforzada', 0, '2026-10-01')"
    )
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")

    # Apply SCHEMA_18 via db.migrate
    ver = db.migrate(conn)
    assert ver == len(db.MIGRATIONS)
    fact_row = conn.execute("SELECT topic, type FROM fact").fetchone()
    assert (fact_row["topic"], fact_row["type"]) == ("guidance", "fact")
    rev_row = conn.execute("SELECT thesis_state, alert_cause FROM review").fetchone()
    assert (rev_row["thesis_state"], rev_row["alert_cause"]) == ("weakened", "thesis")
    tp_row = conn.execute("SELECT thesis_state FROM technical_plan").fetchone()
    assert tp_row["thesis_state"] == "strengthened"
    conn.close()
