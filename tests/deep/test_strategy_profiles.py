"""Task 2.0 tests: DEEP is 100% decoupled from strategy names and driven by config/deep_strategies/."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import db
from src.deep import config as C, html_report, numbers as N, read, report as R, signals as S, validate, valuation as V, write as W
from src.deep.signals import Signal


def test_src_deep_has_no_hardcoded_strategy_names_or_show_switches():
    forbidden = (
        "MID_LARGE_COMPOUNDER",
        "VALUE_INVESTING",
        "SMALL_CAP_ASYMMETRY",
        "show_pricing_power",
        "show_no_growth_value",
        "show_dividends",
        "show_insider_ownership",
        "strategy_config",
    )
    for py in sorted(Path("src/deep").glob("*.py")):
        src = py.read_text(encoding="utf-8")
        for tok in forbidden:
            assert tok not in src, f"{py.name} still references hardcoded token {tok!r}"


def _render_thesis(profile):
    """The common thesis prompt with the strategy's own wording and a placeholder for everything else."""
    import string

    tpl = C.prompt("thesis.md")
    names = {f for _, f, _, _ in string.Formatter().parse(tpl) if f}
    own = profile["framing"]["thesis_prompt"]
    return tpl.format(**{n: f"<{n}>" for n in names if n not in own}, **own)


def test_profiles_load_and_common_thesis_prompt_takes_strategy_wording():
    profs = C.all_profiles()
    assert {"VALUE_INVESTING", "MID_LARGE_COMPOUNDER", "SMALL_CAP_ASYMMETRY"} <= set(profs)

    val = _render_thesis(C.strategy_profile("VALUE_INVESTING")).lower()
    mid = _render_thesis(C.strategy_profile("MID_LARGE_COMPOUNDER")).lower()
    sml = _render_thesis(C.strategy_profile("SMALL_CAP_ASYMMETRY")).lower()
    assert val.startswith("tarea: tesis value investing sobre")
    assert mid.startswith("tarea: tesis de compounder sobre") and "value investing sobre" not in mid
    assert "asimetría real riesgo/beneficio" in sml and "compounders:" not in sml
    # No strategy-specific copies of the prompts remain (language folders like `en/` are allowed)
    from src.i18n import SUPPORTED_LANGS
    assert not [p for p in C.PROMPTS_DIR.iterdir() if p.is_dir() and p.name not in SUPPORTED_LANGS]


def test_write_prompt_names_the_scenario_question_of_each_strategy():
    rule = {sid: W.scenario_rule(C.strategy_profile(sid)["questions"])
            for sid in ("VALUE_INVESTING", "MID_LARGE_COMPOUNDER", "SMALL_CAP_ASYMMETRY")}
    assert "pregunta 8 " in rule["VALUE_INVESTING"]
    assert "pregunta 9 " in rule["MID_LARGE_COMPOUNDER"]
    assert "pregunta 9 " in rule["SMALL_CAP_ASYMMETRY"]
    assert W.scenario_rule([{"id": "business"}, {"id": "tracking"}]) == ""


def test_thesis_antithesis_smell_test_and_news_reject_advice_words():
    from src.deep import news

    assert validate.check_forbidden({"summary": "Tras adquirir el 80 % de FCP, recompras moderadas."}) == []
    errs = validate.check_forbidden({"verdict": {"headline": "Conviene comprar antes de resultados"}})
    assert errs == ["verdict.headline: no se usa la palabra «comprar»"]
    assert any("vender" in e for e in news.check({"themes": [{"tone": "neutro", "headlines": ["N1"],
                                                               "summary": "Momento de vender"}]}, {"N1"}))


def test_extra_reading_questions_injected_only_when_configured():
    base = "Cuestionario:\n1. Negocio.\n\nFRAGMENTO:\n<<<\n{text}\n>>>"
    assert read._inject_extra_questions(base, []) == base
    injected = read._inject_extra_questions(base, ["Subidas de precio recientes."])
    assert "Preguntas adicionales de la estrategia" in injected
    assert "- Subidas de precio recientes." in injected
    assert injected.index("Subidas de precio") < injected.index("FRAGMENTO:")


def _synthetic_growth_profile():
    """A 4-question synthetic growth strategy with its own danger, framing, extra thesis field and constant mode."""
    return {
        "strategy_id": "SYNTHETIC_GROWTH",
        "version": "1.0.0",
        "framing": {
            "intro": "Estrategia sintética de crecimiento.",
            "danger_name": "agotamiento del crecimiento",
            "danger_title": "Riesgo de crecimiento agotado",
            "danger_short_label": "Riesgo crecimiento",
            "danger_hypothesis": "crece gastando cada vez más sin retorno sobre la inversión",
            "antithesis_role": "defendiendo que el crecimiento se agota y la reinversión no rinde",
            "danger_case_key": "growth_exhaustion_case",
            "danger_case_label": "El caso del agotamiento del crecimiento",
            "slowdown_test": None,
            "required_thesis_fields": [
                {
                    "key": "reinvestment_runway",
                    "label": "pista de reinversión",
                    "enum_field": "length",
                    "enum_values": ["larga", "media", "corta"],
                    "text_field": "tam_evidence",
                    "require_evidence": True,
                    "prompt_schema": '"reinvestment_runway": {"length": "larga|media|corta", "tam_evidence": "...", "evidence": ["F..."]}',
                    "prompt_rule": '"reinvestment_runway": evalúa la pista de reinversión.',
                }
            ],
        },
        "checklist": {
            "tests": {
                "growth_stall": {
                    "signal": "revenue_yoy_acceleration",
                    "label": "Pérdida de tracción en ventas",
                    "red_below": -0.05,
                    "amber_below": -0.01,
                },
                "underinvestment": {
                    "signal": "underinvestment_count",
                    "label": "Recorte de inversión",
                    "red_above": 1.5,
                    "amber_above": 0.5,
                },
            },
            "risk_levels": [
                {"label": "bajo", "max_reds": 0},
                {"label": "alto", "max_reds": None},
            ],
        },
        "reading": {"extra_questions": {"10-K": ["Retorno sobre la nueva inversión."]}},
        "scenarios": {
            "discount_rate": 0.10,
            "mode": "constant",
            "buyback_benchmark": "base",
            "smell_test": False,
            "show_no_growth_bar": False,
        },
        "primary_metrics": ["weighted_return"],
        "rank_by": "weighted_return",
        "questions": [
            {
                "id": "engine",
                "title": "¿Cuál es el motor de crecimiento?",
                "is_intro": True,
                "colored": False,
                "color_rule": "none",
                "signals": ["revenue_ttm", "segment:*"],
                "results": ["R:seg"],
                "data_kinds": [],
                "blocks": ["business_overview", "signals"],
                "write_hint": "Describe el motor de crecimiento.",
            },
            {
                "id": "runway",
                "title": "¿Se agota el crecimiento?",
                "colored": True,
                "color_rule": "risk_level",
                "signals": ["revenue_yoy_acceleration", "underinvestment_count"],
                "results": ["R:reds", "R:tests"],
                "data_kinds": [],
                "blocks": ["checklist", "moat_disruption", "signals"],
                "write_hint": "Evalúa si la pista de crecimiento sigue viva.",
            },
            {
                "id": "downside",
                "title": "¿Qué pasa si la inversión no rinde?",
                "colored": True,
                "color_rule": "bear_balance",
                "signals": ["net_debt"],
                "results": ["R:bear.", "R:price"],
                "data_kinds": ["litigation"],
                "blocks": ["downside_summary", "antithesis"],
                "write_hint": "Caída en el bajista y antítesis del agotamiento.",
            },
            {
                "id": "return",
                "title": "¿Compensa la rentabilidad frente a la tasa exigida?",
                "colored": True,
                "color_rule": "return_weighted",
                "signals": [],
                "results": ["R:weighted_", "R:discount_rate", "R:rank"],
                "data_kinds": [],
                "blocks": ["alternatives"],
                "write_hint": "Rentabilidad ponderada frente a la tasa exigida.",
            },
        ],
        "control_cases": [],
    }


def test_custom_4_question_strategy_runs_end_to_end_without_python_changes(tmp_path):
    prof = _synthetic_growth_profile()

    # 1. Checklist & risk levels use the custom profile (not the value-trap checklist)
    sigs = [
        Signal("revenue_yoy_acceleration", -0.06, "2026-09-30", "freno"),
        Signal("underinvestment_count", 0.0, "2026-09-30", "sin recorte"),
    ]
    rows, reds = S.checklist(sigs, prof)
    assert len(rows) == 2 and reds == 1
    assert S.risk_level(reds, prof) == "alto"

    # 2. Generic required_thesis_fields validator works for custom fields without hardcoding
    pack = validate.Pack({"F1": ("Crecimiento del 20%", "Growth of 20%")}, {"S:revenue_yoy": 0.20}, news={"N1"})
    base_thesis = {
        "summary": "s", "evidence": ["F1"], "signal_explanations": [],
        "scenarios": {k: {"revenue_growth": g, "fcf_margin": m, "narrative": "n", "evidence": ["F1"]}
                      for k, g, m in (("bear", 0.05, 0.15), ("base", 0.12, 0.20), ("bull", 0.18, 0.24))},
        "invalidation": [{"metric": "revenue_yoy", "operator": "<", "threshold": 0.02, "periods": 2, "description": "d"},
                         {"metric": "gross_margin", "operator": "<", "threshold": 0.5, "periods": 2, "description": "d"}],
        "moat": {"type": "costes de cambio", "strength": "fuerte", "why": "w", "evidence": ["F1"]},
        "market_view": {"belief": "b", "evidence": ["N1"]},
        "market_test": [{"claim": "c", "verdict": "contradice", "text": "t", "evidence": ["F1"]}],
        "disruption": [{"vector": "v", "text": "t", "evidence": ["F1"]}],
        "verdict": {"answer": None, "headline": "La pista de reinversión sigue abierta.", "why": "w", "evidence": ["F1"]},
        "signposts": {k: [{"metric": "revenue_yoy", "operator": ">=", "threshold": 0.05, "periods": 2, "description": "d"},
                          {"metric": "gross_margin", "operator": ">=", "threshold": 0.5, "periods": 2, "description": "d"}]
                      for k in ("bear", "base", "bull")},
    }
    req = prof["framing"]["required_thesis_fields"]
    errs_missing = validate.check_thesis(base_thesis, pack, [], {"revenue_yoy": 10, "gross_margin": 10},
                                         has_slowdown=False, required_fields=req)
    assert any("reinvestment_runway" in e for e in errs_missing)
    base_thesis["reinvestment_runway"] = {"length": "larga", "tam_evidence": "Mercado en expansión.", "evidence": ["F1"]}
    assert validate.check_thesis(base_thesis, pack, [], {"revenue_yoy": 10, "gross_margin": 10},
                                 has_slowdown=False, required_fields=req) == []

    # 3. Write validator checks only questions 2..4 for this 4-question strategy
    vals = {"S:revenue_yoy_acceleration": "-6,0 puntos", "R:weighted_return": "14,0 %", "R:discount_rate": "10,0 %"}
    colors = {1: None, 2: "red", 3: "amber", 4: "green"}
    ans4 = {
        "headline": "La pista sigue abierta si mantiene la tracción {F1}.",
        "intro": "Vende software en la nube. Opera por suscripción. Escala con clientes globales.",
        "questions": {
            "2": {"text": "Las ventas se desaceleran {S:revenue_yoy_acceleration} {F1}. Conviene vigilar la tracción.", "tone": "negativo"},
            "3": {"text": "El balance aguanta un bache {F1}. La antítesis vigila el retorno.", "tone": "mixto"},
            "4": {"text": "La rentabilidad ponderada es {R:weighted_return} frente a {R:discount_rate}. Supera el listón.", "tone": "positivo"},
        },
    }
    assert W.check(ans4, vals, {"F1"}, colors, profile=prof) == []

    # 4. Reports (MD summary, MD detail, HTML page, HTML index) adapt to 4 questions and custom danger framing
    conn = db.connect(tmp_path / "g.db")
    run_dir = tmp_path / "2026-11-22_synthetic-growth"
    run_dir.mkdir()
    db.upsert(conn, "company", {"cik": "0009999999", "ticker": "GRWT", "name": "GROWTH CO", "sic": "7372", "industry": "BusEq"}, ["cik"])
    db.upsert(conn, "fast_run", {"run_dir": str(run_dir.resolve()), "strategy_id": "SYNTHETIC_GROWTH", "strategy_version": "1.0.0",
                                 "data_cutoff": "2026-11-22", "code_commit": "abc12345", "companyfacts_modified": "", "imported_at": "2026-11-27"}, ["run_dir"])
    rid = conn.execute("SELECT id FROM fast_run").fetchone()["id"]
    db.upsert(conn, "deep_selection", {"fast_run_id": rid, "cik": "0009999999", "rank": 1, "quality": 90.0, "valuation": 80.0, "combined": 85.0, "reason": "ok"}, ["fast_run_id", "cik"])
    conn.execute("INSERT INTO analysis (cik, fast_run_id, cutoff, stage, deep_config_version, inputs_key, code_commit, price, created_at, updated_at) "
                 "VALUES ('0009999999', ?, '2026-11-22', 'done', '3.0.0', 'kg', 'abc12345', 100.0, '2026-11-27', '2026-11-27')", (rid,))
    aid = conn.execute("SELECT id FROM analysis").fetchone()["id"]
    pol = V.Policy(0.10, 0.025, 5, 5)
    b = V.Base(revenue=1e9, margin=0.20, net_debt=-100e6, shares=10e6, price=100.0, as_of="2026-09-30")
    sc = {"bear": {"revenue_growth": 0.05, "fcf_margin": 0.15}, "base": {"revenue_growth": 0.12, "fcf_margin": 0.20},
          "bull": {"revenue_growth": 0.18, "fcf_margin": 0.24}}
    res = N.compute(sc, b, pol)
    N.store(conn, aid, sc, res, pol)
    res["base"] = {"revenue": b.revenue, "margin": b.margin, "reported_margin": 0.20, "as_of": b.as_of,
                   "net_margin_gap": 0.0, "share_change": 0.0, "shares": b.shares, "price": b.price}
    for k in ("bear", "base", "bull"):
        res["scenarios"][k].pop("rows", None)
    db.upsert(conn, "result", {"analysis_id": aid, "name": "numbers", "content": json.dumps(res)}, ["analysis_id", "name"])
    conn.execute("INSERT INTO signal VALUES (?,?,?,?,?,?)", (aid, "revenue_yoy_acceleration", -0.06, "2026-09-30", "freno", "red"))
    anti = {
        "premortem": "El crecimiento se frenó por saturación.",
        "growth_exhaustion_case": {"argument": "El gasto comercial subió más que las ventas.", "evidence": []},
        "objections": [],
    }
    db.upsert(conn, "argument", {"analysis_id": aid, "kind": "thesis", "llm_key": "k1", "content": base_thesis, "valid": 1, "errors": []}, ["analysis_id", "kind"])
    db.upsert(conn, "argument", {"analysis_id": aid, "kind": "antithesis", "llm_key": "k2", "content": anti, "valid": 1, "errors": []}, ["analysis_id", "kind"])
    conn.commit()

    fast = SimpleNamespace(run_dir=run_dir, strategy_id="SYNTHETIC_GROWTH", strategy_version="1.0.0", data_cutoff="2026-11-22",
                           get=lambda cik: (_ for _ in ()).throw(KeyError(cik)))
    d = R._load(conn, aid, profile=prof)
    txt = {"headline": "La pista sigue abierta.", "intro": "Motor cloud.", "q2": "Tracción vigilada.", "q3": "Balance sólido.", "q4": "Supera tasa."}

    md_sum = R.summary(d, fast, "detalle/GRWT.md", txt)
    assert "Riesgo de crecimiento agotado: alto" in md_sum
    assert "1 señales rojas de 2" in md_sum
    assert "4. " in md_sum and "5. " not in md_sum
    assert "trampa de valor" not in md_sum.lower()

    md_det = R.detail(conn, d, fast, txt)
    assert "El caso del agotamiento del crecimiento:" in md_det
    assert "Pérdida de tracción en ventas" in md_det
    assert "trampa de valor" not in md_det.lower()

    page = html_report.company_html(conn, d, fast, txt)
    assert "Riesgo crecimiento: alto (1 rojas de 2)" in page
    assert "¿Cuál es el motor de crecimiento?" in page
    assert "trampa de valor" not in page.lower()

    idx = html_report.index_html(conn, fast, profile=prof)
    assert "Preguntas 1–4" in idx
    assert "Riesgo crecimiento" in idx
    assert "trampa de valor" not in idx.lower()


def test_value_investing_severity_tiers_strengths_and_value_focus_isolated_from_mid_large():
    val = C.strategy_profile("VALUE_INVESTING")
    mid = C.strategy_profile("MID_LARGE_COMPOUNDER")
    sml = C.strategy_profile("SMALL_CAP_ASYMMETRY")

    # Strategy isolation: each profile keeps its own strengths, triangulation, discount rate and risk levels
    assert any("max_critical_score" in lv for lv in sml["checklist"]["risk_levels"]) and len(sml["strengths"]) == 5
    assert {s["id"] for s in mid["strengths"]}.isdisjoint({s["id"] for s in val["strengths"]})
    assert {s["id"] for s in sml["strengths"]}.isdisjoint({s["id"] for s in val["strengths"]})
    assert sml["scenarios"]["discount_rate"] == 0.11 and mid["scenarios"]["discount_rate"] == 0.10 and val["scenarios"]["discount_rate"] == 0.09

    # Value investing has severity tiers, 5 strengths, growth triangulation, and numeric terminal growth bounds
    assert any("max_critical_score" in lv for lv in val["checklist"]["risk_levels"])
    assert len(val["strengths"]) == 5
    assert val["scenarios"]["growth_triangulation"] is True
    assert val["scenarios"]["terminal_growth_bounds"] == [-0.03, 0.035]

    # Contextual warning reds alone (slowdown + working capital) NEVER escalate risk above "bajo"
    warn_only = [
        Signal("revenue_yoy_acceleration", -0.08, "2026-09-30", "frenazo"),
        Signal("working_capital_vs_sales", 0.22, "2026-09-30", "circulante"),
        Signal("maintenance_fcf_margin_ttm", 0.14, "2026-09-30", "margen caja mant"),
        Signal("maintenance_fcf_margin_vs_3y", 0.01, "2026-09-30", "caja estable"),
        Signal("net_debt_to_maintenance_fcf", -0.5, "2026-09-30", "caja neta"),
        Signal("debt_funded_payout_ratio", 0.3, "2026-09-30", "cubierto"),
        Signal("roic_ttm", 0.25, "2026-09-30", "roic alto"),
        Signal("gross_margin_vs_3y", 0.01, "2026-09-30", "margen firme"),
        Signal("capital_allocation_flags", 0.0, "2026-09-30", "ok"),
    ]
    rows_w, reds_w = S.checklist(warn_only, val)
    assert reds_w == 2
    assert S.risk_level(reds_w, val, rows_w) == "bajo"

    # Relative-drop guard: -7 pts from 53% -> 46% (13% relative) caps at amber, while -7 pts from 15% -> 8% (47% relative) is red
    high_margin_dip = [
        Signal("maintenance_fcf_margin_ttm", 0.46, "2026-09-30", ""),
        Signal("maintenance_fcf_margin_vs_3y", -0.07, "2026-09-30", ""),
    ]
    S.checklist(high_margin_dip, val)
    assert high_margin_dip[1].color == "amber"

    # 1 critical red -> moderado; 2 critical reds -> alto
    one_crit = [Signal(s.name, 5.0 if s.name == "net_debt_to_maintenance_fcf" else s.value, s.as_of, s.detail) for s in warn_only]
    rows_1, reds_1 = S.checklist(one_crit, val)
    assert S.risk_level(reds_1, val, rows_1) == "moderado"

    two_crit = [
        Signal(s.name, -0.08 if s.name == "maintenance_fcf_margin_vs_3y" else (0.08 if s.name == "maintenance_fcf_margin_ttm" else s.value), s.as_of, s.detail)
        for s in one_crit
    ]
    rows_2, reds_2 = S.checklist(two_crit, val)
    assert S.risk_level(reds_2, val, rows_2) == "alto"

    # Strict 5 recalibrated strengths evaluation (value_investing 1.5.0)
    assert val["version"] == "1.5.1"
    sig_map = {
        "no_growth_value_to_price": Signal("no_growth_value_to_price", 1.15, None, ""),
        "goodwill_to_assets": Signal("goodwill_to_assets", 0.05, None, ""),
        "revenue_cagr_3y": Signal("revenue_cagr_3y", 0.08, None, ""),
        "revenue_ttm_yoy": Signal("revenue_ttm_yoy", 0.05, None, ""),
        "reinvestment_to_ocf": Signal("reinvestment_to_ocf", 0.40, None, ""),
        "maintenance_fcf_margin_ttm": Signal("maintenance_fcf_margin_ttm", 0.16, None, ""),
        "maintenance_fcf_margin_vs_3y": Signal("maintenance_fcf_margin_vs_3y", 0.00, None, ""),
        "dio_days_change": Signal("dio_days_change", 25.0, None, ""),   # fails clean_cash (>15d)
        "gross_margin_vs_3y": Signal("gross_margin_vs_3y", 0.01, None, ""),
    }
    st = S.evaluate_strengths(sig_map, val)
    assert sum(x["met"] for x in st) == 4
    assert next(x for x in st if x["id"] == "clean_cash")["met"] is False
    assert len(S.evaluate_strengths(sig_map, mid)) == 5 and not any(x["met"] for x in S.evaluate_strengths(sig_map, mid))

    # Conditional required_thesis_fields: reinvestment_quality only activates when growth_capex_to_revenue >= 4% or reinvestment_to_ocf >= 50%
    from src.deep import argue
    rq_spec = next(f for f in val["framing"]["required_thesis_fields"] if f["key"] == "reinvestment_quality")
    assert argue._field_active(rq_spec, {"growth_capex_to_revenue": 0.015, "reinvestment_to_ocf": 0.20}) is False
    assert argue._field_active(rq_spec, {"growth_capex_to_revenue": 0.12, "reinvestment_to_ocf": 0.30}) is True
    assert argue._field_active(rq_spec, {"growth_capex_to_revenue": 0.01, "reinvestment_to_ocf": 0.65}) is True

    # Structured subfields validation for value_focus
    pack = validate.Pack({"F1": ("Ventas suben 5% por unidades.", "Sales up 5% on volume.")}, {"S:gross_margin_ttm": 0.50}, news={"N1"})
    th = {
        "summary": "s", "evidence": ["F1"], "signal_explanations": [],
        "pricing_power": {"strength": "alto", "evidence_of_hikes": "Estable.", "evidence": ["F1"]},
        "value_focus": {"product_concentration": "invalida", "volume_vs_price": "sano", "internal_catalyst": "claro",
                        "summary": "Texto.", "evidence": ["F1"]},
        "growth_synthesis": {"primary_way": "mixta", "resolution": "Combina abajo arriba y modelo general calibrado.", "evidence": ["F1"]},
        "scenarios": {
            "bear": {"year1_growth": 0.0, "half_life_years": 2.0, "fcf_margin": 0.12, "terminal_growth": -0.015, "narrative": "n", "evidence": ["F1"]},
            "base": {"year1_growth": 0.04, "half_life_years": 3.0, "fcf_margin": 0.16, "terminal_growth": 0.01, "narrative": "n", "evidence": ["F1"]},
            "bull": {"year1_growth": 0.08, "half_life_years": 4.0, "fcf_margin": 0.20, "terminal_growth": 0.025, "narrative": "n", "evidence": ["F1"]},
        },
        "invalidation": [{"metric": "revenue_yoy", "operator": "<", "threshold": -0.05, "periods": 2, "description": "d"},
                         {"metric": "gross_margin", "operator": "<", "threshold": 0.40, "periods": 2, "description": "d"}],
        "moat": {"type": "intangibles (marca, patentes, licencias)", "strength": "media", "why": "w", "evidence": ["F1"]},
        "market_view": {"belief": "b", "evidence": ["N1"]},
        "market_test": [{"claim": "c", "verdict": "contradice", "text": "t", "evidence": ["F1"]}],
        "disruption": [{"vector": "v", "text": "t", "evidence": ["F1"]}],
        "verdict": {"answer": None, "headline": "Tesis de prueba.", "why": "w", "evidence": ["F1"]},
        "signposts": {k: [{"metric": "revenue_yoy", "operator": ">=", "threshold": 0.0, "periods": 2, "description": "d"},
                          {"metric": "gross_margin", "operator": ">=", "threshold": 0.45, "periods": 2, "description": "d"}]
                      for k in ("bear", "base", "bull")},
    }
    req = [f for f in val["framing"]["required_thesis_fields"] if not f.get("when_any_signal")]
    tg_bounds = tuple(val["scenarios"]["terminal_growth_bounds"])
    errs = validate.check_thesis(th, pack, [], {"revenue_yoy": 10, "gross_margin": 10},
                                 has_slowdown=False, required_fields=req, terminal_growth_bounds=tg_bounds)
    assert any("value_focus.product_concentration" in e for e in errs)
    th["value_focus"]["product_concentration"] = "media"
    assert validate.check_thesis(th, pack, [], {"revenue_yoy": 10, "gross_margin": 10},
                                 has_slowdown=False, required_fields=req, terminal_growth_bounds=tg_bounds) == []


def test_compounder_checklist_conditional_red_slowdown_and_expectations():
    mid = C.strategy_profile("MID_LARGE_COMPOUNDER")
    base = [Signal("roic_with_losses_annual", 0.37, None, ""), Signal("reinvestment_to_ocf", 0.6, None, ""),
            Signal("roiic_3y", 0.02, None, ""), Signal("revenue_ttm_yoy", 0.12, None, "")]
    S.checklist(base, mid)
    assert base[2].color == "amber"                       # investing with a high ROIC: not wear yet
    low = [Signal("roic_with_losses_annual", 0.08, None, "")] + base[1:]
    S.checklist(low, mid)
    assert low[2].color == "red"                          # the whole capital earns little too
    calm = [Signal("roic_with_losses_annual", 0.08, None, ""), Signal("reinvestment_to_ocf", 0.1, None, ""),
            Signal("roiic_3y", 0.02, None, "")]
    S.checklist(calm, mid)
    assert calm[2].color == "amber"                       # little reinvestment: no red

    slow = S.structural_slowdown([Signal("revenue_yoy_acceleration", -0.06, None, ""), Signal("revenue_ttm_yoy", 0.05, None, ""),
                                  Signal("revenue_cagr_3y", 0.20, None, ""), Signal("revenue_growth_vs_industry", -0.02, None, ""),
                                  Signal("forward_book_vs_revenue", -0.05, None, "")])
    assert slow.value == 2.0
    collapse = S.structural_slowdown([Signal("revenue_ttm_yoy", 0.12, None, ""), Signal("revenue_cagr_3y", 1.5, None, ""),
                                      Signal("revenue_growth_vs_industry", 0.05, None, ""), Signal("forward_book_vs_revenue", -0.2, None, "")])
    assert collapse.value == 2.0                          # 300 % -> 12 %, still above its industry (Zoom 2022)
    temporary = S.structural_slowdown([Signal("revenue_yoy_acceleration", -0.06, None, ""), Signal("revenue_ttm_yoy", 0.15, None, ""),
                                       Signal("revenue_cagr_3y", 0.18, None, ""), Signal("revenue_growth_vs_industry", 0.04, None, ""),
                                       Signal("forward_book_vs_revenue", 0.03, None, "")])
    assert temporary.value == 0.0

    dist = {"values": [i / 100 for i in range(-10, 30)], "bucket": "x"}
    exp = S.expectations_percentile([Signal("reverse_dcf_growth", 0.28, None, "")], dist)
    assert exp.value > 0.9
    exp2 = S.expectations_percentile([Signal("reverse_dcf_growth", 0.28, None, ""), Signal("reverse_dcf_maintenance_growth", 0.05, None, "")], dist)
    assert exp2.value < 0.5                               # the maintenance-capex variant wins when there is one

    # gross_margin_falling must stay RED even when revenue_ttm_yoy is negative (no red_requires downgrade)
    assert mid["version"] == "2.2.1"
    gm_fall_mid = [Signal("gross_margin_vs_3y", -0.035, None, ""), Signal("revenue_ttm_yoy", -0.11, None, "")]
    S.checklist(gm_fall_mid, mid)
    assert gm_fall_mid[0].color == "red"
    sml = C.strategy_profile("SMALL_CAP_ASYMMETRY")
    gm_fall_sml = [Signal("gross_margin_vs_3y", -0.045, None, ""), Signal("revenue_ttm_yoy", -0.11, None, "")]
    S.checklist(gm_fall_sml, sml)
    assert gm_fall_sml[0].color == "red"

    # structural_fragilities mandatory thesis field is configured in mid_large
    sf_spec = next(f for f in mid["framing"]["required_thesis_fields"] if f["key"] == "structural_fragilities")
    assert set(sf_spec["subfields"]) == {
        "product_patent_concentration",
        "fashion_discount_cycle",
        "regulatory_public_funding",
        "channel_mlm_risk",
        "temporary_windfall",
    }
    ew_q = next(q for q in mid["questions"] if q["id"] == "engine_wear")
    assert "thesis_field:structural_fragilities" in ew_q["blocks"]


def test_scenario_recovery_lets_a_dip_be_followed_by_a_rebound():
    from src.deep import valuation as V

    b = V.Base(revenue=100.0, margin=0.2, net_debt=0.0, shares=1.0, price=250.0)
    p = V.Policy(0.10, 0.025)
    plain = V.project(b, -0.05, 0.2, p, half_life=2.0)
    rebound = V.project(b, -0.05, 0.2, p, half_life=2.0, recovery=0.15)
    assert plain[0]["growth"] == pytest.approx(-0.05) and rebound[0]["growth"] == pytest.approx(-0.05)
    assert plain[1]["growth"] < 0 < rebound[1]["growth"] and rebound[1]["growth"] == pytest.approx(0.15)   # year 2 restarts
    assert rebound[3]["growth"] == pytest.approx(0.025 + (0.15 - 0.025) * 0.5)   # then fades with the half life
    assert V.value_per_share(b, -0.05, 0.2, p, half_life=2.0, recovery=0.15) > V.value_per_share(b, -0.05, 0.2, p, half_life=2.0)
    assert V.implied_return(b, {"x": (-0.05, 0.2, 2.0, 0.025, 0.15)}, p) > V.implied_return(b, {"x": (-0.05, 0.2, 2.0, 0.025)}, p)


def test_value_and_mid_large_scenario_prompts_decouple_recovery_and_extremes():
    from src.deep import argue

    val = C.strategy_profile("VALUE_INVESTING")
    mid = C.strategy_profile("MID_LARGE_COMPOUNDER")
    syn = _synthetic_growth_profile()

    assert val["scenarios"]["recovery"] is True
    assert mid["scenarios"]["recovery"] is True
    assert val["scenarios"]["extremes_rule"] != mid["scenarios"]["extremes_rule"]

    val_schema, val_rule, _ = argue._scenario_prompt_parts(val)
    mid_schema, mid_rule, _ = argue._scenario_prompt_parts(mid)
    syn_schema, syn_rule, _ = argue._scenario_prompt_parts(syn)

    assert '"recovery_growth": null' in val_schema
    assert '"recovery_growth": null' in mid_schema
    assert "recovery_growth" not in syn_schema

    # Both use generic recovery rule; each injects its own decoupled extremes_rule
    assert "bache temporal o pico irrepetible" in val_rule
    assert "sin euforia" in val_rule
    assert "múltiplo a la baja" not in val_rule
    assert "múltiplo a la baja" in mid_rule
    assert "Extremos:" not in syn_rule


def test_reverse_dcf_implied_margin_recovers_target_for_pre_profitable_company():
    from src.deep import fmt as F, run as deep_run

    pol = V.Policy(0.11, 0.025, 5, 5)
    target_m = 0.16
    base0 = V.Base(revenue=200e6, margin=-0.08, net_debt=-40e6, shares=10e6, price=1.0)
    fair_px = V.value_per_share(base0, 0.25, target_m, pol, half_life=4.0)
    priced = V.Base(revenue=200e6, margin=-0.08, net_debt=-40e6, shares=10e6, price=fair_px)

    assert V.reverse_dcf(priced, pol) is None
    assert V.reverse_dcf_half_life(priced, pol, run_rate_growth=0.25)["mode"] == "unsolvable"
    assert V.reverse_dcf_implied_margin(priced, pol, 0.25, half_life=4.0) == pytest.approx(target_m, abs=1e-5)

    # Constant-growth mode round-trip
    fair_const = V.value_per_share(base0, 0.20, 0.14, pol)
    priced_c = V.Base(revenue=200e6, margin=-0.08, net_debt=-40e6, shares=10e6, price=fair_const)
    assert V.reverse_dcf_implied_margin(priced_c, pol, 0.20) == pytest.approx(0.14, abs=1e-5)

    # Negative enterprise value returns None cleanly
    neg_ev = V.Base(revenue=200e6, margin=-0.08, net_debt=-500e6, shares=10e6, price=10.0)
    assert V.reverse_dcf_implied_margin(neg_ev, pol, 0.20) is None

    # Prompt text includes the pre-profitable note and months unit formats properly
    rtxt = deep_run._reverse_text(priced, pol, run_rate_growth=0.25, implied_margin_note="DCF inverso prerentable: 16,0 %, S:reverse_dcf_implied_margin")
    assert "reverse_dcf_implied_margin" in rtxt
    assert F.signal_value("cash_runway_months", 24.0) == "24 meses"


def test_small_cap_profile_v2_checklist_strengths_prompt_and_asymmetry_rendering(tmp_path):
    sml = C.strategy_profile("SMALL_CAP_ASYMMETRY")
    assert sml["version"] == "2.2.1"
    assert sml["scenarios"]["discount_rate"] == 0.11
    assert sml["scenarios"]["recovery"] is True
    assert sml["scenarios"]["growth_triangulation"] is True
    assert sml["primary_metrics"] == ["weighted_return", "asymmetry"]
    assert len(sml["questions"]) == 10
    assert len(sml["control_cases"]) == 8
    assert "asimetría" in _render_thesis(sml).lower()

    # Format check: all placeholders of the common thesis prompt resolve without KeyError
    tpl = C.prompt("thesis.md")
    sample_keys = {
        "company": "Test", "ticker": "TST", "cutoff": "2026-11-22", "framing_intro": "intro",
        "danger_name": "crecimiento frágil", "slowdown_note": "ok", "base": "b", "reverse": "r",
        "coherence_context": "c", "growth_triangulation": "g", "signals": "s", "facts": "f",
        "data": "d", "news": "n", "base_rates": "br", "first_year": 2010, "justify_pct": "90%",
        "reject_pct": "97%", "guidance_dev_pct": "10%", "moat_types": "red", "moat_strengths": "debil",
        "verdicts": "temporal", "extra_fields_json": "", "extra_fields_rules": "",
        "scenarios_schema": "", "scenarios_rule": "", "year1_order_note": "",
        "milestones_min": 1, "milestones_max": 2, "milestones_max_months": 24, "max_deadline": "2028-11-22",
        "milestone_metrics": "revenue_yoy", "scenario_metrics": "revenue_yoy",
        "signposts_min": 2, "signposts_max": 3, "metrics": "revenue_yoy", "min_rules": 2, "max_rules": 5, "groups": "",
    }
    assert "Test (TST)" in tpl.format(**sample_keys, **sml["framing"]["thesis_prompt"])

    # Pre-profitable high-R&D scaler with net cash, long runway and insider alignment -> low risk, 5/5 strengths
    scaler = [
        Signal("diluted_shares_growth_yoy", 0.015, "2026-09-30", ""),
        Signal("sbc_to_gross_profit_ttm", 0.08, "2026-09-30", ""),
        Signal("net_debt_to_operating_income_or_loss", -1.0, "2026-09-30", ""),
        Signal("cash_runway_months", 42.0, "2026-09-30", ""),
        Signal("gross_margin_ttm", 0.65, "2026-09-30", ""),
        Signal("gross_margin_vs_3y", 0.02, "2026-09-30", ""),
        Signal("revenue_ttm_yoy", 0.28, "2026-09-30", ""),
        Signal("pre_rnd_operating_margin_ttm", 0.18, "2026-09-30", ""),
        Signal("operating_margin_ttm", -0.04, "2026-09-30", ""),
        Signal("operating_margin_vs_3y", 0.03, "2026-09-30", ""),
        Signal("revenue_per_share_cagr_3y_or_annual", 0.24, "2026-09-30", ""),
        Signal("acquisitions_to_revenue_3y", 0.0, "2026-09-30", ""),
        Signal("net_cash_to_assets", 0.30, "2026-09-30", ""),
        Signal("insider_ownership_share", 0.14, "2026-09-30", ""),
        Signal("structural_slowdown", 0.0, "2026-09-30", ""),
    ]
    rows_s, reds_s = S.checklist(scaler, sml)
    assert reds_s == 0
    assert S.risk_level(reds_s, sml, rows_s) == "bajo"
    st_s = S.evaluate_strengths({s.name: s for s in scaler}, sml)
    assert sum(1 for x in st_s if x["met"]) == 5

    # Fragile leveraged diluting roll-up -> alto risk, 0/5 strengths
    fragile = [
        Signal("diluted_shares_growth_yoy", 0.12, "2026-09-30", ""),
        Signal("sbc_to_gross_profit_ttm", 0.28, "2026-09-30", ""),
        Signal("net_debt_to_operating_income_or_loss", 10.0, "2026-09-30", ""),
        Signal("cash_runway_months", 11.0, "2026-09-30", ""),
        Signal("gross_margin_ttm", 0.30, "2026-09-30", ""),
        Signal("gross_margin_vs_3y", -0.05, "2026-09-30", ""),
        Signal("revenue_ttm_yoy", 0.18, "2026-09-30", ""),
        Signal("pre_rnd_operating_margin_ttm", -0.02, "2026-09-30", ""),
        Signal("operating_margin_ttm", -0.10, "2026-09-30", ""),
        Signal("operating_margin_vs_3y", -0.06, "2026-09-30", ""),
        Signal("revenue_per_share_cagr_3y_or_annual", 0.04, "2026-09-30", ""),
        Signal("acquisitions_to_revenue_3y", 0.45, "2026-09-30", ""),
        Signal("net_cash_to_assets", -0.25, "2026-09-30", ""),
        Signal("insider_ownership_share", 0.01, "2026-09-30", ""),
        Signal("structural_slowdown", 2.0, "2026-09-30", ""),
    ]
    rows_f, reds_f = S.checklist(fragile, sml)
    assert reds_f >= 6
    assert S.risk_level(reds_f, sml, rows_f) == "alto"
    st_f = S.evaluate_strengths({s.name: s for s in fragile}, sml)
    assert sum(1 for x in st_f if x["met"]) == 0

    # End-to-end rendering with asymmetry badge/column and pre-profitable implied margin fallback
    conn = db.connect(tmp_path / "sc.db")
    run_dir = tmp_path / "2026-11-22_small"
    run_dir.mkdir()
    db.upsert(conn, "company", {"cik": "0008888888", "ticker": "SCAL", "name": "SCALER INC", "sic": "7372", "industry": "BusEq"}, ["cik"])
    db.upsert(conn, "fast_run", {"run_dir": str(run_dir.resolve()), "strategy_id": "SMALL_CAP_ASYMMETRY", "strategy_version": "4.0.0",
                                 "data_cutoff": "2026-11-22", "code_commit": "abc12345", "companyfacts_modified": "", "imported_at": "2026-12-04"}, ["run_dir"])
    rid = conn.execute("SELECT id FROM fast_run").fetchone()["id"]
    db.upsert(conn, "deep_selection", {"fast_run_id": rid, "cik": "0008888888", "rank": 1, "quality": 82.0, "valuation": 84.0, "combined": 82.5, "reason": "ok"}, ["fast_run_id", "cik"])
    conn.execute("INSERT INTO analysis (cik, fast_run_id, cutoff, stage, deep_config_version, inputs_key, code_commit, price, created_at, updated_at) "
                 "VALUES ('0008888888', ?, '2026-11-22', 'done', '3.2.0', 'ks', 'abc12345', 25.0, '2026-12-04', '2026-12-04')", (rid,))
    aid = conn.execute("SELECT id FROM analysis").fetchone()["id"]
    pol = V.Policy(0.11, 0.025, 5, 5)
    b = V.Base(revenue=200e6, margin=-0.05, net_debt=-30e6, shares=10e6, price=25.0, as_of="2026-09-30")
    sc = {
        "bear": {"year1_growth": 0.05, "half_life_years": 2.0, "fcf_margin": 0.03, "terminal_growth": 0.0},
        "base": {"year1_growth": 0.22, "half_life_years": 4.0, "fcf_margin": 0.14, "terminal_growth": 0.025},
        "bull": {"year1_growth": 0.35, "half_life_years": 5.0, "fcf_margin": 0.22, "terminal_growth": 0.035},
    }
    res = N.compute(sc, b, pol, run_rate_growth=0.22)
    N.store(conn, aid, sc, res, pol)
    res["base"] = {"revenue": b.revenue, "margin": b.margin, "reported_margin": -0.05, "as_of": b.as_of,
                   "net_margin_gap": 0.0, "share_change": 0.01, "shares": b.shares, "price": b.price}
    for k in ("bear", "base", "bull"):
        res["scenarios"][k].pop("rows", None)
    db.upsert(conn, "result", {"analysis_id": aid, "name": "numbers", "content": json.dumps(res)}, ["analysis_id", "name"])
    conn.execute("INSERT INTO signal VALUES (?,?,?,?,?,?)", (aid, "reverse_dcf_implied_margin", 0.112, "2026-11-22", "margen año 5 implícito", None))
    the = {"verdict": {"answer": None, "headline": "Asimetría favorable en inflexión."}, "market_view": {"belief": "duda del margen", "evidence": []}, "market_test": []}
    anti = {"premortem": "No escaló.", "fragile_growth_case": {"argument": "Costes fijos altos.", "evidence": []}, "objections": []}
    db.upsert(conn, "argument", {"analysis_id": aid, "kind": "thesis", "llm_key": "k1", "content": the, "valid": 1, "errors": []}, ["analysis_id", "kind"])
    db.upsert(conn, "argument", {"analysis_id": aid, "kind": "antithesis", "llm_key": "k2", "content": anti, "valid": 1, "errors": []}, ["analysis_id", "kind"])
    conn.commit()

    fast = SimpleNamespace(run_dir=run_dir, strategy_id="SMALL_CAP_ASYMMETRY", strategy_version="4.0.0", data_cutoff="2026-11-22",
                           get=lambda cik: (_ for _ in ()).throw(KeyError(cik)))
    d = R._load(conn, aid, profile=sml)
    md_sum = R.summary(d, fast, "detalle/SCAL.md", {})
    assert "**Asimetría:**" in md_sum
    assert "Riesgo de crecimiento frágil" in md_sum
    md_det = R.detail(conn, d, fast, {})
    assert "11,2 %" in md_det and "Margen año 5 que descuenta el precio" in md_det
    page = html_report.company_html(conn, d, fast, {})
    assert "Asimetría:" in page
    idx = html_report.index_html(conn, fast, profile=sml)
    assert "Asimetría (bajista)" in idx
    vals = W.values(conn, d, None, profile=sml)
    assert vals["R:reverse_implied_margin"] == "11,2 %"
    assert "R:bear_fall" in vals and "R:base_bull_upside" in vals


def test_dynamic_scenario_probabilities_option_a_and_tracking_recalc(tmp_path):
    from src.deep import tracking as T

    val_prof = C.strategy_profile("VALUE_INVESTING")
    # Resilient company: 0 critical reds, stable 5y operating margin, 5/5 guidance met, 4/5 strengths
    resilient = [
        Signal("operating_margin_5y_std", 0.025, "2026-09-30", ""),
        Signal("guidance_checked", 5.0, "2026-09-30", ""),
        Signal("guidance_miss_share", 0.0, "2026-09-30", ""),
        Signal("roic_ttm", 0.25, "2026-09-30", ""),
        Signal("roic_5y_min", 0.16, "2026-09-30", ""),
        Signal("gross_margin_vs_industry", 0.10, "2026-09-30", ""),
        Signal("gross_margin_stability_5y", 0.015, "2026-09-30", ""),
        Signal("operating_margin_5y_min", 0.18, "2026-09-30", ""),
        Signal("net_debt_to_maintenance_fcf", 0.2, "2026-09-30", ""),
        Signal("interest_coverage", 15.0, "2026-09-30", ""),
        Signal("maintenance_fcf_margin_vs_3y", 0.01, "2026-09-30", ""),
        Signal("gross_margin_vs_3y", 0.01, "2026-09-30", ""),
    ]
    p_res, basis_res = N.scenario_probabilities(resilient, val_prof)
    assert sum(p_res.values()) == pytest.approx(1.0)
    assert p_res["bear"] < 0.25 and p_res["base"] > 0.50
    assert "guía cumplida" in basis_res and "margen operativo estable" in basis_res

    # Fragile company: 2+ critical reds, volatile margin, 50% guidance misses, 0/5 strengths -> hits bear/bull bounds safely
    fragile = [
        Signal("net_debt_to_maintenance_fcf", 6.0, "2026-09-30", ""),
        Signal("roic_ttm", 0.03, "2026-09-30", ""),
        Signal("gross_margin_vs_3y", -0.05, "2026-09-30", ""),
        Signal("operating_margin_5y_std", 0.18, "2026-09-30", ""),
        Signal("guidance_checked", 4.0, "2026-09-30", ""),
        Signal("guidance_miss_share", 0.50, "2026-09-30", ""),
    ]
    p_fr, basis_fr = N.scenario_probabilities(fragile, val_prof)
    assert sum(p_fr.values()) == pytest.approx(1.0)
    assert 0.35 <= p_fr["bear"] <= 0.45
    assert 0.10 <= p_fr["bull"] < 0.25
    assert p_fr["base"] >= 0.20
    assert "crítica(s) roja(s)" in basis_fr

    # Persistence + tracking.recalculate_return uses stored per-company probabilities (not hardcoded 25/50/25)
    conn = db.connect(tmp_path / "dyn.db")
    pol = V.Policy(0.09, 0.025, 5, 5)
    b = V.Base(revenue=1000.0, margin=0.20, net_debt=0.0, shares=10.0, price=200.0, as_of="2026-09-30")
    sc = {
        "bear": {"year1_growth": -0.02, "half_life_years": 2.0, "fcf_margin": 0.12},
        "base": {"year1_growth": 0.06, "half_life_years": 4.0, "fcf_margin": 0.20},
        "bull": {"year1_growth": 0.12, "half_life_years": 5.0, "fcf_margin": 0.24},
    }
    res_fr = N.compute(sc, b, pol, probabilities=p_fr, probability_basis=basis_fr)
    res_fix = N.compute(sc, b, pol)
    assert res_fr["weighted_return"] < res_fix["weighted_return"]
    assert res_fr["comparison"]["weighted_value"] < res_fix["comparison"]["weighted_value"]

    N.store(conn, 1, sc, res_fr, pol)
    sc_rows = {r["name"]: dict(r) for r in conn.execute("SELECT name, probability, probability_basis FROM scenario WHERE analysis_id=1")}
    assert sc_rows["bear"]["probability"] == pytest.approx(p_fr["bear"])
    assert sc_rows["base"]["probability"] == pytest.approx(p_fr["base"])
    assert sc_rows["bull"]["probability"] == pytest.approx(p_fr["bull"])
    assert "por empresa desde 25/50/25" in sc_rows["base"]["probability_basis"]

    base_info = {"revenue": b.revenue, "margin": b.margin, "shares": b.shares, "as_of": b.as_of}
    recalc_dyn = T.recalculate_return(base_info, 0.0, res_fr["scenarios"], pol, 200.0)
    recalc_fix = T.recalculate_return(base_info, 0.0, res_fix["scenarios"], pol, 200.0)
    assert recalc_dyn == pytest.approx(res_fr["weighted_return"], abs=1e-4)
    assert recalc_dyn < recalc_fix
    conn.close()


def test_small_cap_strict_entry_veto_in_passes_no_llm_and_basic_sheet():
    from src.deep import run as deep_run

    sml = C.strategy_profile("SMALL_CAP_ASYMMETRY")
    assert set(sml["checklist"]["entry_veto_any_red"]) == {"bought_growth", "gross_margin_falling", "structural_slowdown"}

    # 1 red on a non-lethal critical alert (e.g. dilution) -> allowed (< 2 critical reds)
    ok_res = {"critical_reds": 1, "critical_red_names": ["dilution"], "strengths_met": 2}
    assert S.passes_no_llm(ok_res, [{"max_critical_reds": 1, "min_strengths": 0}], profile=sml) is True

    # 1 red on a lethal alert (gross_margin_falling) -> vetoed at entry!
    veto_res = {"critical_reds": 1, "critical_red_names": ["gross_margin_falling"], "strengths_met": 4}
    assert S.passes_no_llm(veto_res, [{"max_critical_reds": 1, "min_strengths": 0}], profile=sml) is False

    # basic_sheet exposes entry_veto_hits & entry_blocked for UI rendering
    sigs_veto = [Signal("gross_margin_vs_3y", -0.05, "2026-09-30", "margen cae")]
    sheet = deep_run.basic_sheet(sigs_veto, sml, None)
    assert sheet["entry_blocked"] is True
    assert len(sheet["entry_veto_hits"]) == 1
    assert sheet["entry_veto_hits"][0]["test"] == "gross_margin_falling"


