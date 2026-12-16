"""Behavior tests for blind DEEP differential reconciliation (Python diff + deep-llm queue)."""
from __future__ import annotations

import json
from pathlib import Path

from src.db import connect
from src.deep import llm as deep_llm
from src.deep import reconcile as REC
from src.screening.config.settings import settings


def _insert_finished_analysis(conn, aid: int, cutoff: str, price: float, w_val: float, w_ret: float,
                              base_g: float, base_m: float, roic_val: float, roic_col: str, headline: str):
    conn.execute(
        "INSERT INTO analysis (id, cik, fast_run_id, cutoff, stage, deep_config_version, inputs_key, price) "
        "VALUES (?, '0000910521', 1, ?, 'done', '3.0.0', ?, ?)",
        (aid, cutoff, f"key_{aid}", price),
    )
    nums = {
        "policy": {"discount_rate": 0.09, "terminal_growth": 0.025},
        "weighted_return": w_ret,
        "comparison": {"weighted_value": w_val, "weighted_change": w_val / price - 1.0},
        "margin_of_safety": {"weighted": w_val / price - 1.0, "no_growth": 0.10},
        "scenarios": {
            "bear": {"revenue_growth": base_g - 0.04, "year1_growth": base_g - 0.03, "half_life_years": 3.0, "fcf_margin": base_m - 0.03, "range": {"mid": w_val * 0.75}, "implied_return": w_ret - 0.03},
            "base": {"revenue_growth": base_g, "year1_growth": base_g + 0.01, "half_life_years": 4.0, "fcf_margin": base_m, "range": {"mid": w_val}, "implied_return": w_ret},
            "bull": {"revenue_growth": base_g + 0.04, "year1_growth": base_g + 0.05, "half_life_years": 5.0, "fcf_margin": base_m + 0.03, "range": {"mid": w_val * 1.25}, "implied_return": w_ret + 0.03},
        },
    }
    conn.execute("INSERT INTO result (analysis_id, name, content) VALUES (?, 'numbers', ?)", (aid, json.dumps(nums)))
    for k, mult in (("bear", 0.75), ("base", 1.0), ("bull", 1.25)):
        conn.execute(
            "INSERT INTO scenario (analysis_id, name, probability, value_low, value_mid, value_high, implied_return) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (aid, k, 0.5 if k == "base" else 0.25, w_val * mult * 0.9, w_val * mult, w_val * mult * 1.1, w_ret),
        )
    conn.execute(
        "INSERT INTO signal (analysis_id, name, value, as_of, detail, color) VALUES (?, 'roic_ttm', ?, ?, 'ROIC', ?)",
        (aid, roic_val, cutoff, roic_col),
    )
    conn.execute(
        "INSERT INTO signal (analysis_id, name, value, as_of, detail, color) VALUES (?, 'roic_5y_min', ?, ?, 'ROIC min', ?)",
        (aid, roic_val, cutoff, roic_col),
    )
    conn.execute(
        "INSERT INTO narrative (analysis_id, part, template, text, tone, valid) VALUES (?, 'headline', ?, ?, 'positivo', 1)",
        (aid, headline, headline),
    )


def test_reconcile_python_diff_and_skill_queue(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setenv("DEEP_LLM_BACKEND", "skill")

    conn = connect(tmp_path / "r.db")
    conn.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0000910521', 'DECK', 'Deckers', '3140', 'NoDur')")
    conn.execute("INSERT INTO fast_run (id, run_dir, strategy_id, strategy_version, data_cutoff) VALUES (1, 'r1', 'VALUE_INVESTING', '2.2.0', '2026-01-15')")

    _insert_finished_analysis(conn, 1, "2026-01-15", 100.0, 120.0, 0.13, 0.10, 0.20, 0.28, "green", "Tesis inicial sólida.")
    _insert_finished_analysis(conn, 2, "2026-05-25", 85.0, 96.0, 0.10, 0.06, 0.17, 0.07, "red", "Tesis revisada con menor margen.")

    # Insert a new document & verified fact filed between the two analyses
    conn.execute(
        "INSERT INTO document (id, cik, form, accession, section, filed_at) "
        "VALUES ('acc-new:MDA', '0000910521', '10-K', 'acc-new', 'MDA', '2026-05-22')"
    )
    from src.deep.config import strategy_profile
    from src.deep.read import reading_version
    qv = reading_version(strategy_profile("VALUE_INVESTING"))
    conn.execute(
        "INSERT INTO fact (document_id, questionnaire_version, chunk, topic, type, statement, quote, verified) "
        "VALUES ('acc-new:MDA', ?, 0, 'resultados', 'hecho', 'El margen operativo cayó 300 pbs por mayores descuentos.', 'operating margin fell 300 bps', 1)",
        (qv,),
    )
    conn.commit()

    # 1. Pure deterministic diff
    diff = REC.compute_diff(conn, 1, 2)
    assert diff["prev_analysis_id"] == 1
    assert diff["new_analysis_id"] == 2
    assert abs(diff["valuation"]["weighted_value_change_pct"] - (-0.20)) < 1e-6
    assert abs(diff["valuation"]["weighted_return_delta_pts"] - (-0.03)) < 1e-6
    assert diff["checklist"]["critical_reds_prev"] == 0
    assert diff["checklist"]["critical_reds_new"] == 1
    assert len(diff["new_documents"]) == 1
    assert len(diff["material_changes"]) >= 3

    # 2. First reconcile() call writes request to skill queue, keeps Python diff available immediately
    r1 = REC.reconcile(conn, 2, run_llm=True)
    assert r1["status"] == "waiting"
    assert deep_llm.pending() == 1
    loaded_waiting = REC.load_reconciliation(conn, 2)
    assert loaded_waiting["status"] == "waiting"
    assert loaded_waiting["diff"]["valuation"]["weighted_value_new"] == 96.0

    # 3. Simulate deep-llm skill answering the queued request
    req_file = next(deep_llm.queue_dir().glob("*.request.json"))
    req_payload = json.loads(req_file.read_text(encoding="utf-8"))
    assert req_payload["stage"].startswith("reconcile:DECK:1->2")
    assert "F1" in req_payload["user"]

    resp_file = req_file.with_name(req_file.name.replace(".request.json", ".response.json"))
    resp_file.write_text(json.dumps({
        "headline_shift": "El valor estimado baja un 20 % tras la compresión de márgenes del nuevo 10-K.",
        "verdict": "deterioro",
        "changes": [
            {
                "area": "supuestos",
                "change": "El margen FCF-SBC normal baja del 20 % al 17 %.",
                "cause": "El 10-K de mayo refleja mayores descuentos y caída del margen operativo.",
                "grounded_in_new_evidence": True,
                "evidence": ["F1"],
            }
        ],
        "unexplained_shifts": [],
    }, ensure_ascii=False), encoding="utf-8")

    # 4. Second reconcile() call picks up and validates the response -> status='done'
    r2 = REC.reconcile(conn, 2, run_llm=True)
    assert r2["status"] == "done"
    assert r2["summary"]["verdict"] == "deteriorated"
    assert r2["summary"]["changes"][0]["area"] == "assumptions"
    assert deep_llm.pending() == 0

    # 5. Previous analysis row was never overwritten
    a1 = conn.execute("SELECT cutoff, price, stage FROM analysis WHERE id=1").fetchone()
    assert a1["cutoff"] == "2026-01-15" and a1["price"] == 100.0 and a1["stage"] == "done"

    # 6. Validator catches forbidden advice words and nonexistent citations
    errs = REC._check_reconcile_answer({
        "headline_shift": "Conviene vender esta acción.",
        "verdict": "deterioro",
        "changes": [{"area": "valoracion", "change": "Baja", "cause": "Motivo", "grounded_in_new_evidence": True, "evidence": ["F99"]}],
    }, {"F1"})
    assert any("vender" in e for e in errs)
    assert any("F99" in e for e in errs)
    conn.close()


def test_a_value_change_is_material_only_from_the_configured_threshold(tmp_path: Path, monkeypatch):
    """Weighted value moving 12 % (above monitoring.reconcile.material_value_change_pct = 10 %) is a material
    change; moving 5 % with everything else equal is not."""
    from src.monitoring.config import load as load_mon_cfg

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    th = float(load_mon_cfg()["reconcile"]["material_value_change_pct"])
    conn = connect(tmp_path / "m.db")
    conn.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0000910521', 'DECK', 'Deckers', '3140', 'NoDur')")
    conn.execute("INSERT INTO fast_run (id, run_dir, strategy_id, strategy_version, data_cutoff) VALUES (1, 'r1', 'VALUE_INVESTING', '2.2.0', '2026-01-15')")
    _insert_finished_analysis(conn, 1, "2026-01-15", 100.0, 120.0, 0.13, 0.10, 0.20, 0.28, "green", "Tesis.")
    _insert_finished_analysis(conn, 2, "2026-05-25", 100.0, 120.0 * (1 + th + 0.02), 0.13, 0.10, 0.20, 0.28, "green", "Tesis.")
    _insert_finished_analysis(conn, 3, "2026-06-25", 100.0, 120.0 * (1 + th + 0.02) * 1.05, 0.13, 0.10, 0.20, 0.28, "green", "Tesis.")
    conn.commit()
    assert any(m.startswith("Valor ponderado") for m in REC.compute_diff(conn, 1, 2)["material_changes"])
    assert not any(m.startswith("Valor ponderado") for m in REC.compute_diff(conn, 2, 3)["material_changes"])
