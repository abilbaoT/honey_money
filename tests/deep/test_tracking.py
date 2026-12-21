"""Rounds 5 & 6: scenario path interpolation, confirmation milestones, 3-path skeleton, coherence
table, expected vs actual tracking, exit alert levels (0..4) and review text validation."""
import pytest

from src.deep import numbers as N, tracking as T, validate, valuation as V

POL = V.Policy(0.09, 0.025, 5, 5)


def _sample():
    b = V.Base(revenue=1000.0, margin=0.20, net_debt=0.0, shares=10.0, price=150.0, as_of="2026-09-30",
               net_margin_gap=0.01, share_change=0.0, reinvestment_rate=0.05, sales_to_capital=2.0)
    sc = {
        "bear": {"revenue_growth": 0.00, "fcf_margin": 0.14},
        "base": {"revenue_growth": 0.06, "fcf_margin": 0.18},
        "bull": {"revenue_growth": 0.10, "fcf_margin": 0.22},
    }
    res = N.compute(sc, b, POL)
    return b, sc, res


def test_path_interpolation_matches_annual_points_and_midyear():
    b, _, res = _sample()
    rows = res["scenarios"]["base"]["rows"]
    r0, m0 = T.interpolate("2026-09-30", 1000.0, 0.20, rows, "2026-09-30")
    assert r0 == pytest.approx(1000.0) and m0 == pytest.approx(0.20)
    r1, m1 = T.interpolate("2026-09-30", 1000.0, 0.20, rows, "2027-09-30")
    assert r1 == pytest.approx(1060.0) and m1 == pytest.approx(rows[0]["margin"])
    rh, mh = T.interpolate("2026-09-30", 1000.0, 0.20, rows, "2027-03-31")
    assert 1028 < rh < 1031 and rows[0]["margin"] < mh < 0.20


def test_auto_milestones_include_12m_24m_and_active_guidance():
    b, _, res = _sample()
    checks = [{"metric": "revenue", "fiscal_year": 2027, "fiscal_quarter": 0, "end": "2027-03-31",
               "low": 1020.0, "high": 1050.0, "issued": "2026-10-20", "actual": None, "result": None}]
    ms = T.auto_milestones(b, res, checks)
    assert len(ms) == 5  # 12m rev, 12m margin, 24m rev, 24m margin, active FY2027 revenue guidance
    rev12 = ms[0]
    assert rev12["metric"] == "revenue_ttm" and rev12["threshold"] == pytest.approx((1000.0 + 1060.0) / 2)
    assert any("guía de ingresos FY2027" in m["description"] and m["threshold"] == 1020.0 for m in ms)


def test_milestone_and_skeleton_validation():
    _, sc, _ = _sample()
    inv = [{"metric": "revenue_yoy", "operator": "<", "threshold": 0.0, "periods": 2, "description": "caída"}]
    avail = {"revenue_yoy": 10, "fcf_after_sbc_margin_ttm": 10, "dso_days": 10}
    ok_m = [{"metric": "revenue_yoy", "operator": ">=", "threshold": 0.03, "periods": 2, "deadline": "2027-09-30",
             "connection": "sostiene el normal", "description": "crece", "evidence": ["F1"]}]
    assert validate.check_milestones(ok_m, sc, inv, "2026-11-22", avail) == []

    # Out of bear..base band (0.09 > base 0.06)
    too_high = [dict(ok_m[0], threshold=0.09)]
    assert any("entre el bajista" in e for e in validate.check_milestones(too_high, sc, inv, "2026-11-22", avail))

    # Inverted invalidation rule (same threshold 0.0, opposite sign)
    inverted = [dict(ok_m[0], threshold=0.0)]
    assert any("signo cambiado" in e for e in validate.check_milestones(inverted, sc, inv, "2026-11-22", avail))

    # Deadline > 24 months
    too_far = [dict(ok_m[0], deadline="2030-01-01")]
    assert any("deadline" in e for e in validate.check_milestones(too_far, sc, inv, "2026-11-22", avail))

    # Invalidation above bear (0.04 > bear 0.0) & misordered signposts
    bad_inv = [{"metric": "revenue_yoy", "operator": "<", "threshold": 0.04, "periods": 2}]
    bad_sp = {
        "bear": [{"metric": "revenue_yoy", "operator": "<=", "threshold": 0.05, "periods": 2}],
        "base": [{"metric": "revenue_yoy", "operator": ">=", "threshold": 0.03, "periods": 2}],
        "bull": [{"metric": "revenue_yoy", "operator": ">=", "threshold": 0.09, "periods": 2}],
    }
    errs = validate.check_skeleton(sc, bad_inv, bad_sp)
    assert any("por encima del camino bajista" in e for e in errs)
    assert any("no está ordenado" in e for e in errs)


def test_coherence_table_reports_all_seven_checks():
    b, sc, res = _sample()
    lim = {"growth": {"p25": 0.01, "p50": 0.05, "p75": 0.09, "p90": 0.14, "p97": 0.22, "n": 100, "stopped": 0.2,
                      "bucket": "[0.05, 0.1)", "values": [i / 500 for i in range(-10, 90)]},
           "margin": {"p25": -0.05, "p50": -0.01, "p75": 0.03, "p90": 0.08, "p97": 0.15, "n": 100, "stopped": 0.2,
                      "bucket": "[0.1, 0.2)", "values": [(i - 50) / 500 for i in range(100)]}}
    tbl = T.coherence_table(sc, b, res, lim, hist_cagr=0.05, checks=[], the={})
    assert len(tbl) == 7
    assert "bajista: crec." in tbl[1]["detail"]


def test_compare_path_detects_closest_and_below_bear():
    b, _, res = _sample()
    proj = {k: res["scenarios"][k]["rows"] for k in ("bear", "base", "bull")}
    base_info = {"as_of": "2026-09-30", "revenue": 1000.0, "margin": 0.20}
    ser = {
        "revenue_ttm": [("2027-03-31", 920.0), ("2026-12-31", 950.0), ("2026-09-30", 1000.0)],
        "fcf_after_sbc_margin_ttm": [("2027-03-31", 0.12), ("2026-12-31", 0.15), ("2026-09-30", 0.20)],
    }
    p = T.compare_path(base_info, proj, ser)
    assert p["new_quarters"] == 2 and p["closest"] == "bear" and p["below_bear_quarters"] == 2


def test_exit_alert_levels_from_price_and_thesis():
    no_q = {"new_quarters": 0, "closest": None, "below_bear_quarters": 0}
    # Level 0: clean
    a0 = T.assess_alert(100, 200, 0.14, 0.09, 0, 0, 0, no_q, None, False)
    assert a0["alert_level"] == 0 and a0["thesis_state"] == "intact"
    # Level 1: amber/red signal present
    a1 = T.assess_alert(100, 200, 0.14, 0.09, 0, 0, 0, no_q, None, True)
    assert a1["alert_level"] == 1 and a1["alert_cause"] == "thesis"
    # Round 7 C: Level 2 by price is removed (return >= rate stays level 0); Level 3 when return < rate
    a_ok = T.assess_alert(140, 200, 0.10, 0.09, 0, 0, 0, no_q, None, False)
    assert a_ok["alert_level"] == 0 and a_ok["alert_cause"] == "none"
    a3p = T.assess_alert(160, 200, 0.08, 0.09, 0, 0, 0, no_q, None, False)
    assert a3p["alert_level"] == 3 and a3p["alert_cause"] == "price"
    # Level 3 by thesis (2 missed milestones)
    a3 = T.assess_alert(100, 200, 0.14, 0.09, 0, 2, 0, no_q, None, False)
    assert a3["alert_level"] == 3 and a3["thesis_state"] == "weakened"
    # Level 4 by price (reaches bull value)
    a4p = T.assess_alert(205, 200, 0.05, 0.09, 0, 0, 0, no_q, None, False)
    assert a4p["alert_level"] == 4 and a4p["alert_cause"] == "price"
    # Cross-group invalidation rule:
    # - 1 single rule in 1 group (e.g. revenue dip alone like ANET) -> Level 1 monitoring warning (weakened)
    a1_inv = T.assess_alert(100, 200, 0.14, 0.09, 1, 0, 0, no_q, None, False, inv_triggered_metrics=["revenue_yoy"])
    assert a1_inv["alert_level"] == 1 and a1_inv["thesis_state"] == "weakened"
    # - 2 rules inside the SAME group (e.g. gross+operating margin alone like META 2018) -> Level 2 monitoring warning (NOT Level 3/4!)
    a2_same = T.assess_alert(
        100, 200, 0.14, 0.09, 2, 0, 0, no_q, None, False,
        inv_triggered_metrics=["gross_margin", "operating_margin"],
    )
    assert a2_same["alert_level"] == 2 and a2_same["thesis_state"] == "weakened"
    # - Cross-group break (Demand + Profitability/Cash simultaneously, e.g. MED/ENTA/EXTR) -> Level 3 strong alert (broken)
    a3_cross = T.assess_alert(
        100, 200, 0.14, 0.09, 2, 0, 0, no_q, None, False,
        inv_triggered_metrics=["revenue_yoy", "gross_margin"],
    )
    assert a3_cross["alert_level"] == 3 and a3_cross["thesis_state"] == "broken"
    assert "doble confirmación cruzada" in a3_cross["reason"]
    # - Cross-group break PLUS 2 quarters below bear path -> Level 4 high alert (broken)
    a4_cross = T.assess_alert(
        100, 200, 0.14, 0.09, 2, 0, 0, {"new_quarters": 2, "closest": "bear", "below_bear_quarters": 2},
        None, False, inv_triggered_metrics=["revenue_yoy", "operating_margin"],
    )
    assert a4_cross["alert_level"] == 4 and a4_cross["thesis_state"] == "broken"


def test_review_text_validator_blocks_hand_numbers_and_sell_words():
    vals = {"R:price": "77,94 $", "R:implied_return": "13,5 %"}
    assert T._check_review_text({"text": "Al precio de {R:price} la rentabilidad es {R:implied_return}. La tesis sigue intacta."}, vals) == []
    errs = T._check_review_text({"text": "Es venta recomendada a 80 dólares. Fin."}, vals)
    assert any("80" in e for e in errs) and any("venta recomendada" in e for e in errs)


def test_write_fill_deduplicates_alternating_citation_cluster():
    from src.deep import write as W
    links = {"F1": "([10-Q, ago-2026](https://sec.gov/q))", "F2": "([10-K, feb-2026](https://sec.gov/k))"}
    out = W.fill("Riesgos {F1} {F2} {F1} {F2}.", {}, lambda k: links[k])
    assert out == "Riesgos ([10-Q, ago-2026](https://sec.gov/q)) ([10-K, feb-2026](https://sec.gov/k))."


def test_deep_check_is_idempotent_on_same_cutoff(tmp_path):
    import json
    from src import db
    conn = db.connect(tmp_path / "test.db")
    conn.execute("INSERT INTO company (cik, ticker, name) VALUES ('0000000001', 'TST', 'TEST CORP')")
    conn.execute("INSERT INTO fast_run (id, run_dir, strategy_id, strategy_version, data_cutoff, imported_at) "
                 "VALUES (1, ?, 'MID_LARGE_COMPOUNDER', '3.1.0', '2026-11-22', '2026-11-22T00:00:00Z')",
                 (str(tmp_path / "missing"),))
    conn.execute("INSERT INTO analysis (id, cik, fast_run_id, cutoff, stage, deep_config_version, inputs_key, code_commit, price, created_at, updated_at) "
                 "VALUES (1, '0000000001', 1, '2026-11-22', 'done', '2.3.0', 'k', 'c', 100.0, '2026-11-22', '2026-11-22')")
    conn.execute("INSERT INTO result (analysis_id, name, content) VALUES (1, 'numbers', ?)",
                 (json.dumps({"base": {"revenue": 1000.0, "margin": 0.2, "shares": 10.0, "price": 100.0, "as_of": "2026-09-30"},
                              "policy": {"discount_rate": 0.09, "terminal_growth": 0.025},
                              "scenarios": {"bear": {"revenue_growth": 0.01, "fcf_margin": 0.15},
                                            "base": {"revenue_growth": 0.06, "fcf_margin": 0.20},
                                            "bull": {"revenue_growth": 0.10, "fcf_margin": 0.22}},
                              "weighted_return": 0.13}),))
    conn.execute("INSERT INTO scenario (analysis_id, name, probability, value_low, value_mid, value_high, implied_return) "
                 "VALUES (1, 'bull', 0.25, 180.0, 200.0, 220.0, 0.16)")
    path_json = json.dumps(T.compare_path({"as_of": "2026-09-30", "revenue": 1000.0, "margin": 0.2}, {}, {}), ensure_ascii=False)
    conn.execute("INSERT INTO review (analysis_id, cik, reviewed_at, cutoff, reason, thesis_state, alert_level, alert_label, "
                 "alert_cause, price, price_as_of, implied_return, path_closest, path_detail, template, text, llm_key) "
                 "VALUES (1, '0000000001', '2026-11-24T10:00:00Z', '2026-11-24', "
                 "'sin cambios relevantes (revisión inicial o periódica)', 'intacta', 0, 'Tesis intacta', 'ninguna', "
                 "100.0, '2026-11-22', 0.13, NULL, ?, 'orig', 'Texto original del LLM.', 'key123')",
                 (path_json,))
    conn.commit()
    res = T.check(conn, "2026-11-24", only=["TST"])
    assert len(res) == 1 and res[0]["status"] == "done"
    assert res[0]["text"] == "Texto original del LLM."
    assert conn.execute("SELECT COUNT(*) FROM review WHERE analysis_id=1").fetchone()[0] == 1


def test_two_layer_alert_escalation_from_new_strategy_critical_reds():
    path_ok = {"new_quarters": 1, "below_bear_quarters": 0, "closest": "base"}
    # 1 new strategy critical red -> Level 2 debilitada even with 0 specific invalidation/missed milestones
    a2 = T.assess_alert(100.0, 200.0, 0.13, 0.09, inv_triggered=0, missed=0, met=1,
                        path_info=path_ok, heading="base", has_amber_or_red=True,
                        new_critical_reds=1, new_critical_red_labels=["Deuda neta elevada"])
    assert a2["alert_level"] == 2
    assert a2["thesis_state"] == "weakened"
    assert "Deuda neta elevada" in a2["reason"]

    # 2 new strategy critical reds -> Level 3 weakened
    a3 = T.assess_alert(100.0, 200.0, 0.13, 0.09, inv_triggered=0, missed=0, met=0,
                        path_info=path_ok, heading="base", has_amber_or_red=True,
                        new_critical_reds=2, new_critical_red_labels=["Deuda neta elevada", "ROIC bajo"])
    assert a3["alert_level"] == 3
    assert a3["thesis_state"] == "weakened"

    # 0 new critical reds + met milestone + base path -> strengthened
    a0 = T.assess_alert(100.0, 200.0, 0.13, 0.09, inv_triggered=0, missed=0, met=1,
                        path_info=path_ok, heading="base", has_amber_or_red=False,
                        new_critical_reds=0, new_critical_red_labels=[])
    assert a0["alert_level"] == 0
    assert a0["thesis_state"] == "strengthened"


def test_deep_check_two_layers_recomputes_strategy_critical_signals_on_new_filings(tmp_path, monkeypatch):
    import json
    from src import db
    from src.deep.signals import Signal
    from src.financials import store

    conn = db.connect(tmp_path / "test.db")
    conn.execute("INSERT INTO company (cik, ticker, name) VALUES ('0000000002', 'VAL', 'VALUE CORP')")
    conn.execute("INSERT INTO fast_run (id, run_dir, strategy_id, strategy_version, data_cutoff, imported_at) "
                 "VALUES (1, ?, 'VALUE_INVESTING', '2.0.0', '2026-11-22', '2026-11-22T00:00:00Z')",
                 (str(tmp_path / "missing"),))
    conn.execute("INSERT INTO analysis (id, cik, fast_run_id, cutoff, stage, deep_config_version, inputs_key, code_commit, price, created_at, updated_at) "
                 "VALUES (1, '0000000002', 1, '2026-11-22', 'done', '3.0.0', 'k', 'c', 100.0, '2026-11-22', '2026-11-22')")
    conn.execute("INSERT INTO signal VALUES (1, 'net_debt_to_maintenance_fcf', 0.5, '2026-09-30', 'sana', 'green')")
    conn.execute("INSERT INTO signal VALUES (1, 'roic_ttm', 0.25, '2026-09-30', 'alto', 'green')")
    conn.execute("INSERT INTO signal VALUES (1, 'gross_margin_vs_3y', 0.01, '2026-09-30', 'estable', 'green')")
    conn.execute("INSERT INTO result (analysis_id, name, content) VALUES (1, 'numbers', ?)",
                 (json.dumps({"base": {"revenue": 1000.0, "margin": 0.2, "shares": 10.0, "price": 100.0, "as_of": "2026-09-30"},
                              "policy": {"discount_rate": 0.09, "terminal_growth": 0.025},
                              "scenarios": {"bear": {"revenue_growth": 0.01, "fcf_margin": 0.15, "terminal_growth": 0.01},
                                            "base": {"revenue_growth": 0.06, "fcf_margin": 0.20, "terminal_growth": 0.025},
                                            "bull": {"revenue_growth": 0.10, "fcf_margin": 0.22, "terminal_growth": 0.03}},
                              "weighted_return": 0.14}),))
    conn.execute("INSERT INTO scenario (analysis_id, name, probability, value_low, value_mid, value_high, implied_return) "
                 "VALUES (1, 'bull', 0.25, 180.0, 200.0, 220.0, 0.16)")
    conn.commit()

    # Simulate a newer quarter (2026-12-31 > 2026-09-30) where net_debt_to_maintenance_fcf deteriorates into critical red (5.2x)
    monkeypatch.setattr(store, "load", lambda cik, cutoff: object())
    monkeypatch.setattr(T.S, "series", lambda cf: {"revenue_yoy": [("2026-12-31", 0.05), ("2026-09-30", 0.06)]})
    monkeypatch.setattr(T.S, "company_signals", lambda cf, bm=None: [
        Signal("net_debt_to_maintenance_fcf", 5.2, "2026-12-31", "deuda disparada"),
        Signal("roic_ttm", 0.22, "2026-12-31", "roic alto"),
        Signal("gross_margin_vs_3y", -0.015, "2026-12-31", "margen cede"),
    ])
    monkeypatch.setattr(T, "_review_narrative", lambda *args, **kwargs: ("k", "Rev.", "Rev."))
    # Generic strategy checklist is disabled in reviews by default (no generic noise escalation)
    res_clean = T.check(conn, "2027-02-15", only=["VAL"])
    assert len(res_clean) == 1 and res_clean[0]["status"] == "done"
    assert res_clean[0]["assessment"]["alert_level"] == 0
    assert res_clean[0]["path"]["strategy_check"]["review_mode"] == "empresa_y_precio"
    assert res_clean[0]["path"]["strategy_check"]["new_critical_reds"] == []
    assert "strengths_now" not in res_clean[0]["path"]["strategy_check"]


def test_evaluate_deterministic_recomputes_catalog_and_slowdown_with_real_business_model(tmp_path, monkeypatch):
    import json
    from src import db
    from src.deep import capital, run as deep_run
    from src.deep.signals import Signal
    from src.financials import store

    conn = db.connect(tmp_path / "mid.db")
    conn.execute("INSERT INTO company (cik, ticker, name) VALUES ('0000000003', 'CMP', 'COMPOUNDER INC')")
    conn.execute(
        "INSERT INTO fast_run (id, run_dir, strategy_id, strategy_version, data_cutoff, imported_at) "
        "VALUES (1, ?, 'MID_LARGE_COMPOUNDER', '4.1.0', '2026-11-22', '2026-11-22T00:00:00Z')",
        (str(tmp_path / "missing"),),
    )
    conn.execute(
        "INSERT INTO analysis (id, cik, fast_run_id, strategy_id, cutoff, stage, deep_config_version, inputs_key, code_commit, price, created_at, updated_at) "
        "VALUES (1, '0000000003', 1, 'MID_LARGE_COMPOUNDER', '2026-11-22', 'done', '3.3.0', 'k', 'c', 100.0, '2026-11-22', '2026-11-22')"
    )
    conn.execute("INSERT INTO signal VALUES (1, 'acquisitions_to_revenue_3y', 0.05, '2026-09-30', 'bajo', 'green')")
    conn.execute("INSERT INTO signal VALUES (1, 'structural_slowdown', 0.0, '2026-09-30', 'ok', 'green')")
    conn.execute("INSERT INTO signal VALUES (1, 'revenue_growth_vs_industry', -0.05, '2026-09-30', 'bajo ind', 'amber')")
    conn.execute(
        "INSERT INTO result (analysis_id, name, content) VALUES (1, 'numbers', ?)",
        (json.dumps({"base": {"revenue": 1000.0, "margin": 0.2, "shares": 10.0, "price": 100.0, "as_of": "2026-09-30"},
                     "policy": {"discount_rate": 0.10, "terminal_growth": 0.025},
                     "scenarios": {}, "weighted_return": 0.14}),),
    )
    conn.commit()
    from src.deep.current import current_analysis
    a = current_analysis(conn, "0000000003", "MID_LARGE_COMPOUNDER")

    seen_bm = []
    monkeypatch.setattr(store, "load", lambda cik, cutoff: object())
    monkeypatch.setattr(T.S, "series", lambda cf: {"revenue_yoy": [("2026-12-31", 0.02), ("2026-09-30", 0.15)]})
    def fake_company_signals(cf, business_model=None):
        seen_bm.append(business_model)
        return [
            Signal("revenue_yoy_acceleration", -0.08, "2026-12-31", "frenazo"),
            Signal("revenue_ttm_yoy", 0.04, "2026-12-31", "bajo"),
            Signal("revenue_cagr_3y", 0.18, "2026-12-31", "hist"),
        ]
    monkeypatch.setattr(T.S, "company_signals", fake_company_signals)
    monkeypatch.setattr(capital, "raw_facts", lambda cik: {})
    monkeypatch.setattr(deep_run, "catalog_signals", lambda cf, tk, cutoff, prof: [
        Signal("acquisitions_to_revenue_3y", 0.45, "2026-12-31", "compra fuerte"),
    ])

    # When generic checklist is explicitly enabled in config, real business_model and catalog signals are used
    orig_load = T.load
    monkeypatch.setattr(T, "load", lambda: {**orig_load(), "tracking": {**orig_load()["tracking"], "use_generic_checklist_in_reviews": True}})
    ev = T.evaluate_deterministic(conn, a, "2027-02-15", record_checks=False, business_model="ASSET_LIGHT")
    assert seen_bm == ["ASSET_LIGHT"]  # NOT the cutoff string!
    assert len(ev["new_critical_reds"]) == 2
    assert any("Crecimiento comprado" in lbl for lbl in ev["new_critical_reds"])
    assert any("Frenazo estructural" in lbl for lbl in ev["new_critical_reds"])


def test_peak_margin_lines_warns_only_when_sharply_above_history():
    from src.deep import run as deep_run
    from src.financials.facts import CompanyFacts, Fact

    def _cf_with_margins(margins_by_year_recent_first):
        q_rev, q_oi, q_ocf, q_cap, q_sbc = [], [], [], [], []
        yr = 2026
        for m in margins_by_year_recent_first:
            for qs, qm in (("10-01", "12-31"), ("07-01", "09-30"), ("04-01", "06-30"), ("01-01", "03-31")):
                end, start = f"{yr}-{qm}", f"{yr}-{qs}"
                q_rev.append(Fact(100.0, end, start=start, filed=end))
                q_oi.append(Fact(100.0 * m, end, start=start, filed=end))
                q_ocf.append(Fact(100.0 * (m + 0.02), end, start=start, filed=end))
                q_cap.append(Fact(2.0, end, start=start, filed=end))
                q_sbc.append(Fact(0.0, end, start=start, filed=end))
            yr -= 1
        return CompanyFacts(
            cik="0001", standard="us-gaap", currency="USD", filer_category="DOMESTIC_SEC_FILER",
            latest_period_end="2026-12-31", fiscal_years=[],
            quarters={"revenue": q_rev, "operating_income": q_oi, "operating_cash_flow": q_ocf,
                      "capex": q_cap, "stock_based_compensation": q_sbc},
            annual={}, instants={},
        )

    peak_lines = deep_run._peak_margin_lines(_cf_with_margins([0.14, 0.03, 0.03, 0.025, 0.03]), 0.14)
    assert any("AVISO DE MARGEN EN PICO" in ln for ln in peak_lines)
    steady_lines = deep_run._peak_margin_lines(_cf_with_margins([0.15, 0.14, 0.15, 0.13, 0.14]), 0.15)
    assert any("mediana" in ln for ln in steady_lines)
    assert not any("AVISO DE MARGEN EN PICO" in ln for ln in steady_lines)
    turnaround_lines = deep_run._peak_margin_lines(_cf_with_margins([0.03, -0.05, -0.10, -0.14, -0.08]), 0.02)
    assert not any("AVISO DE MARGEN EN PICO" in ln for ln in turnaround_lines)
    assert any("transición reciente desde pérdidas" in ln for ln in turnaround_lines)




def _split_case(tmp_path, monkeypatch):
    import json
    from src import db
    from src.financials import store
    from src.screening.config.settings import settings

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)          # no unified splits registry: only the table
    conn = db.connect(tmp_path / "split.db")
    conn.execute("INSERT INTO company (cik, ticker, name) VALUES ('0000000004', 'SPL', 'SPLIT CORP')")
    conn.execute("INSERT INTO fast_run (id, run_dir, strategy_id, strategy_version, data_cutoff, imported_at) "
                 "VALUES (1, 'runs/x', 'MID_LARGE_COMPOUNDER', '4.2.0', '2026-11-22', '2026-11-22T00:00:00Z')")
    conn.execute("INSERT INTO analysis (id, cik, fast_run_id, strategy_id, cutoff, stage, deep_config_version, inputs_key, "
                 "code_commit, price, created_at, updated_at) VALUES (1, '0000000004', 1, 'MID_LARGE_COMPOUNDER', "
                 "'2026-11-22', 'done', '3.6.0', 'k', 'c', 100.0, '2026-11-22', '2026-11-22')")
    conn.execute("INSERT INTO signal VALUES (1, 'net_debt', 0.0, '2026-09-30', 'sin deuda', NULL)")
    conn.execute("INSERT INTO result (analysis_id, name, content) VALUES (1, 'numbers', ?)",
                 (json.dumps({"base": {"revenue": 1000.0, "margin": 0.2, "shares": 10.0, "price": 100.0, "as_of": "2026-09-30"},
                              "policy": {"discount_rate": 0.10, "terminal_growth": 0.025},
                              "scenarios": {"bear": {"revenue_growth": 0.01, "fcf_margin": 0.15, "probability": 0.25},
                                            "base": {"revenue_growth": 0.06, "fcf_margin": 0.20, "probability": 0.5},
                                            "bull": {"revenue_growth": 0.10, "fcf_margin": 0.22, "probability": 0.25}},
                              "weighted_return": 0.12}),))
    conn.execute("INSERT INTO scenario (analysis_id, name, probability, value_low, value_mid, value_high, implied_return) "
                 "VALUES (1, 'bull', 0.25, 180.0, 200.0, 220.0, 0.16)")
    conn.commit()
    monkeypatch.setattr(store, "load", lambda cik, cutoff: None)
    monkeypatch.setattr(T.S, "series", lambda cf: {})
    from src.deep.current import current_analysis
    return conn, current_analysis(conn, "0000000004", "MID_LARGE_COMPOUNDER")


def test_deep_check_undoes_a_later_split_on_the_price(tmp_path, monkeypatch):
    """After a 4:1 split, 25 $ is the same as 100 $ before it: the recalculated return must not change."""
    conn, a = _split_case(tmp_path, monkeypatch)
    before = T.evaluate_deterministic(conn, a, "2026-12-07", price_override=100.0, price_date_override="2026-11-30",
                                      record_checks=False)
    conn.execute("INSERT INTO corporate_split (cik, ticker, split_date, ratio, source, created_at) "
                 "VALUES ('0000000004', 'SPL', '2026-12-01', 4.0, 'manual', '2026-12-01')")
    after = T.evaluate_deterministic(conn, a, "2026-12-07", price_override=25.0, price_date_override="2026-12-07",
                                     record_checks=False)
    assert before["w_ret"] is not None
    assert after["w_ret"] == pytest.approx(before["w_ret"], abs=1e-9)
    assert after["cur_price"] == 25.0


def test_deep_check_reads_the_market_snapshot_and_never_an_older_one(tmp_path, monkeypatch):
    import pandas as pd

    conn, a = _split_case(tmp_path, monkeypatch)
    folder = tmp_path / "market_data"
    folder.mkdir()
    for day, px in (("2026-11-20", 90.0), ("2026-12-04", 110.0)):
        pd.DataFrame([{"cik": "0000000004", "canonical_ticker": "SPL", "data_cutoff": day, "field_id": "current_price", "value": px},
                      {"cik": "0000000004", "canonical_ticker": "SPL", "data_cutoff": day, "field_id": "beta", "value": 1.1}]
                     ).to_parquet(folder / f"preliminary_market_data_snapshot_{day}.parquet")
    T._SNAP_PRICE_CACHE.clear()
    assert T.latest_price("SPL", "2026-12-07", 100.0, "2026-11-22")[:2] == (110.0, "2026-12-04")
    # Only a snapshot older than the analysis: the analysis price wins
    assert T.latest_price("SPL", "2026-12-01", 100.0, "2026-11-22")[:2] == (100.0, "2026-11-22")


def test_deep_check_prefers_the_newer_daily_close_kept_by_the_update(tmp_path, monkeypatch):
    import pandas as pd
    from src.portfolio import market as M

    conn, a = _split_case(tmp_path, monkeypatch)
    folder = tmp_path / "market_data"
    folder.mkdir()
    pd.DataFrame([{"cik": "0000000004", "canonical_ticker": "SPL", "data_cutoff": "2026-12-04", "field_id": "current_price",
                   "value": 110.0}]).to_parquet(folder / "preliminary_market_data_snapshot_2026-12-04.parquet")
    T._SNAP_PRICE_CACHE.clear()
    monkeypatch.setattr(M, "cache_dir", lambda: tmp_path)
    pd.DataFrame({"Date": ["2026-12-03", "2026-12-16"], "Close": [108.0, 121.0], "Adj Close": [107.0, 121.0]}
                 ).to_csv(tmp_path / "SPL_market.csv", index=False)
    px, day, src = T.latest_price("SPL", "2026-12-17", 100.0, "2026-11-22")
    assert (px, day) == (121.0, "2026-12-16") and "cierre diario" in src
    # A FAST snapshot newer than the saved close still wins, and nothing after the cutoff is read
    assert T.latest_price("SPL", "2026-12-10", 100.0, "2026-11-22")[:2] == (110.0, "2026-12-04")



def test_deep_check_on_a_past_cutoff_never_reviews_a_later_analysis(tmp_path, monkeypatch):
    conn, a = _split_case(tmp_path, monkeypatch)
    conn.execute("INSERT INTO analysis (id, cik, fast_run_id, strategy_id, cutoff, stage, deep_config_version, inputs_key, "
                 "code_commit, price, created_at, updated_at) VALUES (2, '0000000004', 1, 'MID_LARGE_COMPOUNDER', "
                 "'2026-12-05', 'done', '3.6.0', 'k2', 'c', 100.0, '2026-12-05', '2026-12-05')")
    conn.execute("INSERT INTO result (analysis_id, name, content) SELECT 2, name, content FROM result WHERE analysis_id = 1")
    conn.commit()
    reviewed = [r["analysis_id"] for r in T.check(conn, "2026-12-01", only=["SPL"])]
    assert reviewed == [1]
