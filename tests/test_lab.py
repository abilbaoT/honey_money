"""Unit & UI tests for the Strategy Laboratory (`src/lab.py` + `/lab` web routes)."""
from __future__ import annotations

import json
import pytest
from pathlib import Path

from fastapi.testclient import TestClient

from src import lab as LAB
from src import strategy as S
from src import strategy_registry as SR
from src.deep import config as DC
from src.screening.config.settings import settings
from src.ui.app import create_app


def _isolate_lab(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    s_dir = tmp_path / "cfg_strategies"
    d_dir = tmp_path / "cfg_deep"
    s_dir.mkdir(parents=True, exist_ok=True)
    d_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(LAB, "strategies_dir", lambda: s_dir)
    monkeypatch.setattr(LAB, "deep_strategies_dir", lambda: d_dir)
    return s_dir, d_dir


def test_metric_catalog_groups_all_metrics_and_marks_non_instant():
    cat = LAB.metric_catalog()
    assert cat["total_count"] >= 150
    assert len(cat["families"]) == 6
    assert cat["featured_count"] >= 35
    by_name = {it["name"]: it for it in cat["items"]}
    # cfo_to_assets and ebitda_to_ev are real catalog metrics not used by built-ins
    assert by_name["cfo_to_assets"]["featured"] is True
    assert by_name["cfo_to_assets"]["instant"] is False
    assert by_name["ebitda_to_ev"]["window"] == "MARKET"
    assert by_name["roic_annual"]["is_series"] is True
    # Direction decides how auto-calibration orients a curve
    assert set(LAB._FEATURED_METRICS) <= set(by_name)                      # no featured name outside the catalog
    for name in ("fcf_after_sbc_ttm", "fcf_after_sbc_to_ebitda_annual", "net_cash_to_assets"):
        assert by_name[name]["higher_is_better"] is True, name
    for name in ("stock_based_compensation_ttm", "interest_expense_ttm", "leverage_change", "revenue_growth_spike_ratio",
                 "goodwill_share_of_asset_growth_3y", "finance_lease_liability", "net_debt", "diluted_shares_growth_yoy"):
        assert by_name[name]["higher_is_better"] is False, name


def test_draft_lifecycle_edits_validation_autocalibration_and_activation(tmp_path: Path, monkeypatch):
    s_dir, d_dir = _isolate_lab(tmp_path, monkeypatch)

    # 1. Create draft from value-investing template
    d = LAB.create_draft("value-investing", "Calidad y Caja", color="#0ea5e9")
    slug = d["slug"]
    assert slug == "calidad_y_caja"
    assert d["strategy"]["strategy_id"] == "CALIDAD_Y_CAJA"
    assert d["deep_profile"]["strategy_id"] == "CALIDAD_Y_CAJA"
    assert LAB.validate_draft(d)["valid"] is True

    # 2. Apply Filter + Scoring (with non-instant metrics cfo_to_assets, accruals_to_assets, ebitda_to_ev) + DEEP/Exits
    orig_ex = list(d["strategy"]["hygiene"]["exclude_profiles"])
    LAB.apply_filter_edits(
        d,
        display_name="Calidad y Caja v1",
        mcap_min_m=400.0,
        mcap_max_m=50000.0,
        exclude_profiles=orig_ex,
        exclude_foreign=True,
        flat_rules=[
            {"metric": "cfo_to_assets", "op": "GTE", "value": 0.08, "reason": "CFO/Activos < 8%"},
            {"metric": "revenue_ttm", "op": "GT", "value": 100e6, "reason": "Ventas < 100M"},
        ],
        keep_complex_rules=False,
    )
    LAB.apply_scoring_edits(
        d,
        pillars_payload=[
            {"id": "caja", "weight": 60, "metrics": [
                {"id": "cfo_to_assets", "catalog_metric": "cfo_to_assets", "weight": 60, "normalization": "absolute", "higher_is_better": True, "curve": [[0.0, 0], [0.25, 100]]},
                {"id": "accruals_to_assets", "catalog_metric": "accruals_to_assets", "weight": 40, "normalization": "blend", "higher_is_better": False, "absolute_weight": 0.5, "curve": [[-0.1, 100], [0.1, 0]]},
            ]},
            {"id": "rentabilidad", "weight": 40, "metrics": [
                {"id": "roic_annual", "catalog_metric": "roic_annual", "aggregate": "recency_mean", "weight": 100, "normalization": "peer", "higher_is_better": True},
            ]},
        ],
        peer_group_by="industry",
        valuation_yields=[
            {"id": "ebitda_ev", "metric": "ebitda_to_ev", "weight": 50},
            {"id": "fcf_sbc_ev", "metric": "fcf_after_sbc_to_ev", "weight": 50},
        ],
        min_quality=58.0,
        quality_exponent=0.70,
        auto_threshold=85.0,
        manual_threshold=75.0,
        max_auto_companies=12,
        penalty_floor=0.55,
        active_signals=["restatement_material", "material_weakness"],
    )
    LAB.apply_deep_and_exit_edits(
        d,
        deep_template_key="mid-large",
        discount_rate=0.105,
        terminal_growth=0.025,
        show_no_growth_bar=True,
        strategy_focus="Empresas con alta conversión de flujo operativo sobre activos.",
        danger_short_label="Erosión de caja",
        use_deep_entry_veto=True,
        macro_profile="quality_growth",
        benchmark="SPY",
        deterioration_mode="quality_or_mandate",
        combined_below=None,
        deterioration_persist_runs=2,
        quality_drop_from_entry=18.0,
        enable_overextension=True,
        overextension_vprof_below=35.0,
        overextension_step1_sma_weeks=30,
        overextension_sma_weeks=50,
        overextension_split_first=0.50,
        entry_tranche_expiry_weeks=4,
    )
    LAB.save_draft(slug, d)
    v = LAB.validate_draft(d)
    assert v["valid"] is True, v
    assert any("companyfacts.zip" in w for w in v["warnings"])

    # 3. A result saved before results carried the draft's fingerprint is kept but shown as outdated
    LAB._eval_path(slug).write_text(json.dumps({"cutoff": "2026-12-08", "distributions": {"x": {}}}), encoding="utf-8")
    old = LAB.load_draft(slug)
    assert old["last_eval"] is None and old["last_eval_stale"] is True and LAB._eval_path(slug).is_file()
    # Seed synthetic last_eval distributions (as the evaluation writes them) and verify 1-click auto-calibration
    LAB._eval_path(slug).write_text(json.dumps({
        "fingerprint": LAB._evaluation_fingerprint(LAB.load_draft(slug)),
        "cutoff": "2026-12-08",
        "distributions": {
            "cfo_to_assets": {"n": 200, "coverage_pct": 95.0, "quantiles": {"p10": 0.01, "p25": 0.05, "p50": 0.10, "p75": 0.16, "p90": 0.24, "p98": 0.38}},
            "accruals_to_assets": {"n": 200, "coverage_pct": 95.0, "quantiles": {"p10": -0.10, "p25": -0.05, "p50": -0.01, "p75": 0.02, "p90": 0.06, "p98": 0.14}},
        },
    }), encoding="utf-8")
    cal = LAB.auto_calibrate_curves(slug)
    assert set(cal["updated"]) == {"cfo_to_assets", "accruals_to_assets"}
    d_cal = LAB.load_draft(slug)
    cfo_curve = d_cal["strategy"]["quality"]["pillars"]["caja"]["metrics"]["cfo_to_assets"]["score"]["curve"]
    acc_curve = d_cal["strategy"]["quality"]["pillars"]["caja"]["metrics"]["accruals_to_assets"]["score"]["curve"]
    assert cfo_curve[0] == [0.01, 0.0] and cfo_curve[-1] == [0.38, 100.0]
    # Lower is better for accruals_to_assets -> descending scores from 100 -> 0 with strictly increasing x
    assert acc_curve[0] == [-0.1, 100.0] and acc_curve[-1] == [0.14, 0.0]

    # 4. Activate draft into isolated config dirs
    res = LAB.activate_draft(slug)
    assert Path(res["strategy_path"]).is_file()
    assert Path(res["deep_profile_path"]).is_file()
    assert (s_dir / f"{slug}.json").is_file()
    assert (d_dir / f"{slug}.json").is_file()
    # Both published JSONs validate cleanly
    pub_s = json.loads((s_dir / f"{slug}.json").read_text(encoding="utf-8"))
    S._check(pub_s, "published")
    assert pub_s["exit_monitoring"]["overextension_step1_sma_weeks"] == 30
    assert pub_s["exit_monitoring"]["entry_tranche_expiry_weeks"] == 4


def test_lab_web_routes_render_all_tabs_and_forms(tmp_path: Path, monkeypatch):
    _isolate_lab(tmp_path, monkeypatch)
    client = TestClient(create_app())

    r0 = client.get("/lab")
    assert r0.status_code == 200
    assert "Laboratorio de estrategias" in r0.text

    # Create draft via POST /lab/new
    r_new = client.post("/lab/new", data={"source_key": "small", "display_name": "Small Calidad"}, follow_redirects=False)
    assert r_new.status_code == 303
    assert "slug=small_calidad" in r_new.headers["location"]

    for tab in ("estrategias", "filtro", "puntuacion", "deep", "probar", "historico"):
        r = client.get(f"/lab?slug=small_calidad&tab={tab}")
        assert r.status_code == 200, f"Lab tab={tab} returned {r.status_code}"

    # Seed inspector cache and test HTMX company X-ray endpoint
    LAB._inspect_path("small_calidad").write_text(json.dumps({
        "DECK": {
            "ticker": "DECK", "cik": "0000910521", "name": "Deckers Outdoor", "sector": "NoDur",
            "passed": True, "quality": 86.2, "quality_before_penalties": 86.2, "valuation": 81.0,
            "vprof": 79.0, "combined": 84.9, "gate": "manual", "penalty_factor": 1.0, "penalties": [],
            "pillars": {"calidad": {"score": 86.2, "weight": 1.0, "metrics": {"cfo_to_assets": {"value": 0.22, "score": 88.0, "weight": 1.0, "status": "OK"}}}},
        }
    }), encoding="utf-8")
    r_ins = client.get("/lab/small_calidad/inspect?q=DECK")
    assert r_ins.status_code == 200
    assert "Deckers Outdoor" in r_ins.text and "84,9" in r_ins.text

    # Delete draft cleanly
    r_del = client.post("/lab/small_calidad/delete", follow_redirects=False)
    assert r_del.status_code == 303
    assert LAB.load_draft("small_calidad") is None


def _registry_sees(monkeypatch, s_dir: Path, d_dir: Path) -> None:
    """Make the registry scan the isolated publish folders too (as a packaged install does)."""
    monkeypatch.setattr(SR, "strategy_dirs", lambda: (SR.STRATEGIES_DIR, s_dir))
    monkeypatch.setattr(SR, "deep_strategy_dirs", lambda: (SR.DEEP_STRATEGIES_DIR, d_dir))
    SR.clear_cache()


def test_a_draft_never_takes_the_name_of_an_installed_strategy(tmp_path: Path, monkeypatch):
    s_dir, d_dir = _isolate_lab(tmp_path, monkeypatch)
    _registry_sees(monkeypatch, s_dir, d_dir)
    try:
        same = LAB.create_draft("value-investing", "Value Investing")
        alias = LAB.create_draft("mid-large", "Value")
        assert same["slug"] == "value_investing_2"
        assert alias["slug"] == "value_2"
        for d in (same, alias):
            meta = d["strategy"]["metadata"]
            assert meta["short"] == d["slug"]
            assert SR.get_strategy(meta["cli_key"]) is None   # nothing installed answers to the new name

        # A strategy_id typed in the JSON tab that belongs to Value would replace it: refused, nothing written.
        d = LAB.load_draft(alias["slug"])
        d["strategy"]["strategy_id"] = "VALUE_INVESTING"
        d["deep_profile"]["strategy_id"] = "VALUE_INVESTING"
        LAB.save_draft(alias["slug"], d)
        with pytest.raises(ValueError, match="Value Investing"):
            LAB.activate_draft(alias["slug"])
        assert not (s_dir / f"{alias['slug']}.json").exists()
        assert SR.get_strategy("VALUE_INVESTING").config_path.parent == SR.STRATEGIES_DIR.resolve()
    finally:
        SR.clear_cache()


def test_activation_and_archive_reach_sqlite_and_new_rules_get_a_new_version(tmp_path: Path, monkeypatch):
    from src.db import connect, db_path

    s_dir, d_dir = _isolate_lab(tmp_path, monkeypatch)
    _registry_sees(monkeypatch, s_dir, d_dir)
    try:
        slug = LAB.create_draft("small", "Pruebas Small")["slug"]
        LAB.activate_draft(slug)

        def registry_row():
            with connect(db_path()) as conn:
                return conn.execute(
                    "SELECT active, fast_version FROM strategy_registry WHERE strategy_id = ?", (slug.upper(),)
                ).fetchone()

        assert tuple(registry_row()) == (1, "1.0.0")
        LAB.activate_draft(slug)                                  # same rules: same version
        assert json.loads((s_dir / f"{slug}.json").read_text(encoding="utf-8"))["strategy_version"] == "1.0.0"

        d = LAB.load_draft(slug)
        d["strategy"]["selection"]["auto_threshold"] = 88.0
        LAB.save_draft(slug, d)
        LAB.activate_draft(slug)
        pub = json.loads((s_dir / f"{slug}.json").read_text(encoding="utf-8"))
        assert pub["strategy_version"] == "1.1.0"
        assert tuple(registry_row()) == (1, "1.1.0")

        LAB.set_strategy_active(slug, False)
        assert registry_row()["active"] == 0
    finally:
        SR.clear_cache()


def test_saving_the_deep_tab_keeps_the_small_caps_agile_exit(tmp_path: Path, monkeypatch):
    _isolate_lab(tmp_path, monkeypatch)
    d = LAB.create_draft("small", "Small Agil")
    agile = json.loads(json.dumps(d["strategy"]["exit_monitoring"]["agile_deterioration"]))
    assert agile["enabled"] is True
    em = d["strategy"]["exit_monitoring"]
    LAB.apply_deep_and_exit_edits(
        d, deep_template_key=None, discount_rate=0.11, terminal_growth=0.025, show_no_growth_bar=True,
        strategy_focus="", danger_short_label="", use_deep_entry_veto=True, macro_profile="small_asymmetry",
        benchmark="IWM", deterioration_mode="quality_or_mandate", combined_below=None,
        deterioration_persist_runs=em["deterioration_persist_runs"], quality_drop_from_entry=None,
        enable_overextension=True, overextension_vprof_below=50.0, overextension_step1_sma_weeks=20,
        overextension_sma_weeks=40, overextension_split_first=0.6, entry_tranche_expiry_weeks=8,
    )
    assert d["strategy"]["exit_monitoring"]["agile_deterioration"] == agile
    assert "ágil" in d["strategy"]["exit_monitoring"]["description"]
    assert LAB.validate_draft(d)["valid"] is True


def test_backtest_simulates_the_drafts_own_rules_cost_and_reference(tmp_path: Path, monkeypatch):
    """The Lab must pass the 2-step overextension exit, the agile rule, the lethal entry veto and the
    study's trading cost of the source strategy to the simulator (they were silently dropped)."""
    import numpy as np
    from src.study import compare as C
    from src.study import exit_study as ES
    from src.study import weekly as W

    _isolate_lab(tmp_path, monkeypatch)
    slug = LAB.create_draft("small", "Small Igual")["slug"]
    fridays = [f"20{12 + i // 52:02d}-{1 + (i % 52) // 5:02d}-{1 + (i % 5) * 5:02d}" for i in range(0, 520, 4)]
    fridays = sorted(set(fridays))
    n = len(fridays)
    nav = np.linspace(1.0, 2.0, n)
    ds = {"study_fridays": fridays, "bench_adj": {"SPY": nav.copy(), "BIL": np.ones(n), "IWM": nav.copy()},
          "scored": {"strategies": {slug: {"delisted_primary": [], "delisted_quality_only": []}}},
          "counts": {}, "tag": "t"}
    calls = []
    monkeypatch.setattr(W, "prepare_dataset", lambda cfg, **kw: calls.append(("prepare", cfg, kw)) or ds)
    monkeypatch.setattr(ES, "load_or_build_timelines", lambda *a, **kw: {})
    agile_marker = object()
    monkeypatch.setattr(C, "_make_agile_deterioration_fn", lambda *a, **kw: agile_marker)

    def fake_sim(_ds, _key, **kw):
        calls.append(("sim", kw))
        return {"nav": nav.copy(), "trades": [], "ops": {"avg_positions": 5.0, "annual_turnover": 0.5, "avg_cash_pct": 0.1}}

    monkeypatch.setattr(C, "simulate_portfolio", fake_sim)
    study = tmp_path / "studies" / "strategy_comparison"
    study.mkdir(parents=True)
    (study / "results.json").write_text(json.dumps({"meta": {"study_version": "1.3.0"}, "strategies": {"small": {
        "meta": {"label": "Small & Micro Caps"}, "strategy_version": "4.4.2",
        "approved_policy": {"threshold": 80, "a1": {"cagr": 0.19, "max_drawdown": -0.46, "sharpe": 0.92, "alpha": {"SPY": 0.05}},
                            "ops": {"avg_positions": 8.1}},
    }}}), encoding="utf-8")

    out = LAB.run_backtest(slug, mode="full")

    cfg = calls[0][1]
    assert cfg["strategies"][0]["cost_bps"] == 40.0 and out["cost_bps"] == 40.0
    assert not calls[0][2]["skip_delisted"]
    assert out["study_threshold"] == 80 and out["threshold"] == 85
    sims = [c[1] for c in calls if c[0] == "sim"]
    assert {kw["threshold"] for kw in sims} == {80, 85}
    assert {kw["delisted_stress_return"] for kw in sims if "delisted_stress_return" in kw} == {0, -0.5, -1}
    for kw in sims:
        assert kw["cost_bps"] == 40.0
        assert kw["step1_sma_weeks"] == 20 and kw["sma_weeks"] == 40
        assert kw["overextension_exit_split"] == (0.6, 0.4)
        assert kw["extra_deterioration_fn"] is agile_marker
        assert kw["val_expensive_below"] == 50.0
    assert all(kw["entry_veto_any_red"] == ["bought_growth", "gross_margin_falling", "structural_slowdown"]
               for kw in sims if kw["deep_entry"])
    assert all(kw["entry_veto_any_red"] is None for kw in sims if not kw["deep_entry"])
    assert out["rules"]["agile_deterioration"] is True
    assert out["references"][0]["label"] == "Small & Micro Caps" and out["references"][0]["cagr"] == 0.19
    client = TestClient(create_app())
    for lang, label in (("es", "Estrés de desaparecidas"), ("en", "Delisted or unpriced stress")):
        page = client.get(f"/lab?slug={slug}&tab=historico&lang={lang}")
        assert label in page.text and "20/40" in page.text

    for mode, periods, sim_mode in [
        ("quality_only", 4, "fast_quality_only"), ("mandate_only", 3, "fast_mandate_only"),
        ("quality_or_mandate", 2, "fast_quality"), ("combined_below", 1, "fast_combined"),
    ]:
        draft = LAB.load_draft(slug)
        draft["strategy"]["exit_monitoring"] = {
            "deterioration_mode": mode, "deterioration_persist_runs": periods,
            "quality_drop_from_entry": 18, "combined_below": 75,
        }
        if mode != "mandate_only":
            draft["strategy"]["exit_monitoring"]["overextension_vprof_below"] = 30
        LAB.save_draft(slug, draft)
        calls.clear()
        quick = LAB.run_backtest(slug, offline=True)
        assert calls[0][2]["offline"] and calls[0][2]["skip_delisted"] and calls[0][2]["annual_only"]
        assert all(not call[1]["deep_entry"] and call[1]["sma_weeks"] == 0 for call in calls[1:])
        rules = quick["rules"]
        assert rules["exit_mode"] == sim_mode
        assert rules["persist_filings"] == (None if mode == "combined_below" else periods)
        assert rules["quality_drop_from_entry"] == (18 if mode.startswith("quality") else None)
        assert rules["overextension_vprof_below"] == (None if mode == "mandate_only" else 30)
        for lang, label in (("es", "salida directa"), ("en", "direct exit")):
            page = client.get(f"/lab?slug={slug}&tab=historico&lang={lang}")
            assert (label in page.text) == (mode != "mandate_only")
            assert "with SMA " not in page.text and "con SMA " not in page.text


def test_ff12_changes_the_calibration_population_and_first_difference(tmp_path, monkeypatch):
    from src.screening.filter import _hygiene
    from src.study.weekly import _spec_no_mcap
    from types import SimpleNamespace

    _isolate_lab(tmp_path, monkeypatch)
    draft = LAB.create_draft("mid-large", "FF12")
    st = draft["strategy"]
    st["hygiene"] = {"exclude_industries": ["Enrgy"]}
    c = SimpleNamespace(facts=SimpleNamespace(cik="1"))
    for hyg in [st["hygiene"], _spec_no_mcap(st)["hygiene"]]:
        assert _hygiene(c, "DEFAULT", hyg, "1311")[0] == "HYGIENE"
        assert _hygiene(c, "DEFAULT", hyg, "7372") is None
    rows = [{"universe": False, "available": ["roa"]}, {"universe": True, "available": []}]
    sample = LAB._catalog_sample(rows, "2026-12-18")
    assert sample["companies"] == 1 and sample["counts"]["roa"] == 0
    before = {"1": {"ticker": "A", "in_universe": True}, "2": {"ticker": "B", "passed": True}}
    after = {"2": {"ticker": "B", "passed": False}, "1": {"ticker": "A", "in_universe": False,
                                                          "reasons": ["industry Enrgy excluded"]}}
    diff = LAB._first_difference(before, after, "2026-12-18")
    assert diff["ticker"] == "A" and diff["rule"] == "in_universe" and "Enrgy" in diff["detail"]


def test_first_difference_ignores_display_format_but_not_a_different_rule():
    old = {"ticker": "ACU", "in_universe": False, "failure_type": "HYGIENE",
           "reasons": ["market cap 258 M$ outside 3600000000-None"], "branches": ["size"]}
    new = dict(old, reasons=["market cap 258 M$ outside 3600000000.0-None"])
    assert LAB._first_difference({"1": old}, {"1": new}, "2026-12-18") is None
    new["branches"] = ["sector"]
    assert LAB._first_difference({"1": old}, {"1": new}, "2026-12-18")["rule"] == "branches"


@pytest.mark.parametrize("lang,label", [("es", "Mandato"), ("en", "Mandate")])
def test_lab_cli_reports_the_funnel_in_the_active_language(monkeypatch, capsys, lang, label):
    from src import cli, i18n

    monkeypatch.setattr(LAB, "load_draft", lambda slug: {})
    monkeypatch.setattr(LAB, "evaluate_draft_today", lambda *a, **kw: {
        "cutoff": "2026-12-18", "elapsed_s": 1, "used_cache": True,
        "funnel": dict(total_sec=200, passed_hygiene=90, passed_mandate=12, auto_selected=2, manual_eligible=4),
    })
    with i18n.language_context(lang):
        cli.main(["lab", "eval", "--slug", "clone"])
    assert f"{label} 12" in capsys.readouterr().out


def test_ff12_edit_invalidates_inspection_and_calibration_sample(tmp_path, monkeypatch):
    _isolate_lab(tmp_path, monkeypatch)
    d = LAB.create_draft("value-investing", "Sector")
    slug = d["slug"]
    LAB._eval_path(slug).write_text(json.dumps({"fingerprint": LAB._evaluation_fingerprint(d),
                                                "distributions": {"roa": {"n": 10}}}), encoding="utf-8")
    LAB._inspect_path(slug).write_text(json.dumps({"A": {"ticker": "A"}}), encoding="utf-8")
    assert LAB.inspect_company(slug, "A")
    d["strategy"]["hygiene"]["exclude_industries"] = ["Enrgy"]
    LAB.save_draft(slug, d)
    assert LAB.load_draft(slug)["last_eval"] is None
    assert LAB.inspect_company(slug, "A") is None


def test_known_10k_block_releases_an_auto_slot_without_changing_draft_gate(tmp_path, monkeypatch):
    import sqlite3
    from src import db

    path = tmp_path / "sample.db"
    monkeypatch.setattr(db, "db_path", lambda: path)
    monkeypatch.setattr(db, "connect", lambda: sqlite3.connect(path))
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE fast_run(id, strategy_id, data_cutoff, is_control);
        CREATE TABLE fast_company_result(fast_run_id, cik, ten_k_check);
        INSERT INTO fast_run VALUES(1, 'SRC', '2026-12-18', 0), (2, 'SRC', '2026-12-18', 1);
        INSERT INTO fast_company_result VALUES(1, '01', 'BLOCKED'), (2, '01', 'MATCH');
    """)
    conn.close()
    companies = {"A": dict(ticker="A", cik="01", gate="auto", quality=95, combined=95),
                 "B": dict(ticker="B", cik="02", gate="manual", quality=93, combined=93)}
    sel = dict(S.load("value-investing")["selection"], max_auto_companies=1)
    assert LAB._contrast_effect("SRC", "2026-12-17", companies, sel) is None
    effect = LAB._contrast_effect("SRC", "2026-12-18", companies, sel)
    assert [(r["ticker"], r["after"]) for r in effect["changes"]] == [("A", "blocked"), ("B", "auto")]
    assert companies["A"]["gate"] == "auto"


def test_publication_failure_restores_both_files_and_draft(tmp_path, monkeypatch):
    s_dir, d_dir = _isolate_lab(tmp_path, monkeypatch)
    slug = LAB.create_draft("mid-large", "Rollback")["slug"]
    before = LAB._draft_path(slug).read_bytes()
    def fail():
        raise RuntimeError("SQLite")
    monkeypatch.setattr(LAB, "_sync_registry", fail)
    with pytest.raises(RuntimeError, match="SQLite"):
        LAB.activate_draft(slug)
    assert not (s_dir / f"{slug}.json").exists()
    assert not (d_dir / f"{slug}.json").exists()
    assert LAB._draft_path(slug).read_bytes() == before


def test_missing_profile_is_not_silently_replaced(tmp_path, monkeypatch):
    _isolate_lab(tmp_path, monkeypatch)
    def missing(_sid):
        raise KeyError("missing profile")
    monkeypatch.setattr(DC, "strategy_profile", missing)
    with pytest.raises(ValueError, match="DEEP"):
        LAB.create_draft("small", "Missing")


def test_saving_untouched_lab_tabs_leaves_every_builtin_strategy_unchanged(tmp_path: Path, monkeypatch):
    """Filter, Scoring and DEEP tabs re-submitted as rendered must not alter a clone: rule ids and order,
    missing-data policies, input parameters, signal factors, peers and yields all survive."""
    import copy

    _isolate_lab(tmp_path, monkeypatch)
    for key in ("value-investing", "mid-large", "small"):
        d = LAB.create_draft(key, f"Igual {key}")
        before = copy.deepcopy(d)
        st = d["strategy"]
        flat, _ = LAB.extract_flat_mandate_rules(st)
        hyg = st["hygiene"]
        lo, hi = hyg.get("market_cap_usd") or [None, None]
        LAB.apply_filter_edits(
            d, display_name=st["metadata"]["display_name"], mcap_min_m=lo / 1e6 if lo else None,
            mcap_max_m=hi / 1e6 if hi else None, exclude_profiles=sorted(hyg["exclude_profiles"]),
            exclude_foreign=bool(hyg.get("exclude_foreign_issuers")), keep_complex_rules=True,
            flat_rules=[{k: r[k] for k in ("id", "metric", "op", "value", "reason", "if_missing")} for r in flat],
        )
        pillars = [{"id": pid, "weight": round(p["weight"] * 100), "metrics": [
            {"id": mid, "catalog_metric": m["input"].get("metric") or m["input"].get("series"),
             "aggregate": m["input"].get("aggregate") or "recency_mean", "weight": round(m["weight"] * 100),
             "normalization": m["score"].get("normalization", "peer"), "higher_is_better": m["score"].get("higher_is_better", True),
             "absolute_weight": m["score"].get("absolute_weight") or 0.5, "curve": m["score"].get("curve") or [[0, 0], [0.25, 100]]}
            for mid, m in p["metrics"].items()]} for pid, p in st["quality"]["pillars"].items()]
        yields = [{"id": yid, "metric": y["metric"], "weight": round(y["weight"] * 100), "implied_return": y.get("implied_return")}
                  for yid, y in st["valuation"]["yields"].items()]
        sel, pen = st["selection"], st["penalties"]
        LAB.apply_scoring_edits(
            d, pillars_payload=pillars, peer_group_by=st["quality"].get("peers", {}).get("group_by", "industry"),
            valuation_yields=yields, min_quality=sel["min_quality"], quality_exponent=sel["quality_exponent"],
            auto_threshold=sel["auto_threshold"], manual_threshold=sel["manual_threshold"],
            max_auto_companies=sel["max_auto_companies"], penalty_floor=pen["floor"],
            active_signals=[r["signal"] for r in pen["rules"] if "signal" in r],
        )
        em, sc = st["exit_monitoring"], d["deep_profile"]["scenarios"]
        LAB.apply_deep_and_exit_edits(
            d, deep_template_key=None, discount_rate=sc["discount_rate"], terminal_growth=0.025,
            show_no_growth_bar=sc.get("show_no_growth_bar", True), strategy_focus="", danger_short_label="",
            use_deep_entry_veto=bool(st.get("use_deep_entry_veto")), macro_profile=st["metadata"]["macro_profile"],
            benchmark=st["metadata"]["benchmark"], deterioration_mode=em["deterioration_mode"],
            combined_below=em.get("combined_below", 75), deterioration_persist_runs=em.get("deterioration_persist_runs", 2),
            quality_drop_from_entry=em.get("quality_drop_from_entry"), enable_overextension=bool(em.get("overextension_vprof_below")),
            overextension_vprof_below=em.get("overextension_vprof_below", 35),
            overextension_step1_sma_weeks=em.get("overextension_step1_sma_weeks", 30),
            overextension_sma_weeks=em.get("overextension_sma_weeks", 50),
            overextension_split_first=(em.get("overextension_exit_split") or [0.5, 0.5])[0],
            entry_tranche_expiry_weeks=em["entry_tranche_expiry_weeks"],
        )
        for block in ("hygiene", "mandate", "quality", "penalties", "valuation", "selection", "metadata"):
            assert d["strategy"][block] == before["strategy"][block], (key, block)
        drop_desc = lambda e: {k: v for k, v in e.items() if k != "description"}
        assert drop_desc(d["strategy"]["exit_monitoring"]) == drop_desc(before["strategy"]["exit_monitoring"]), key
        assert d["deep_profile"] == before["deep_profile"], key


def test_a_lab_terminal_growth_reaches_the_deep_valuation(tmp_path: Path, monkeypatch):
    from src.deep import run as R

    _isolate_lab(tmp_path, monkeypatch)
    d = LAB.create_draft("mid-large", "Terminal propio")
    assert R.policy(d["deep_profile"]).terminal_growth == 0.025          # follows deep.json
    sc = d["deep_profile"]["scenarios"]
    kw = dict(deep_template_key=None, discount_rate=sc["discount_rate"], show_no_growth_bar=True, strategy_focus="",
              danger_short_label="", use_deep_entry_veto=False, macro_profile="quality_growth", benchmark="QQQ",
              deterioration_mode="quality_or_mandate", combined_below=None, deterioration_persist_runs=2,
              quality_drop_from_entry=18.0, enable_overextension=False, overextension_vprof_below=None,
              overextension_step1_sma_weeks=30, overextension_sma_weeks=50, overextension_split_first=0.5,
              entry_tranche_expiry_weeks=4)
    LAB.apply_deep_and_exit_edits(d, terminal_growth=0.03, **kw)
    assert R.policy(d["deep_profile"]).terminal_growth == 0.03


def test_lab_redesign_tabs_humanized_labels_merged_filter_and_autosave(tmp_path: Path, monkeypatch):
    from src import i18n

    _isolate_lab(tmp_path, monkeypatch)
    client = TestClient(create_app())

    # 1. Without any drafts, all 5 tabs still render (tabs 2-5 visibly disabled) and no raw Python IDs appear
    r_en = client.get("/lab?lang=en")
    assert r_en.status_code == 200
    assert "1. Strategies" in r_en.text
    assert "2. Scoring &amp; Filter" in r_en.text
    assert "3. DEEP &amp; Exits" in r_en.text
    assert "4. Test today" in r_en.text
    assert "5. History" in r_en.text
    import re
    visible_html = re.sub(r"<script\b[^>]*>.*?</script>", "", r_en.text, flags=re.S | re.I)
    assert "VALUE_INVESTING" not in visible_html
    assert "MID_LARGE_COMPOUNDER" not in visible_html
    assert "Create new strategy" in r_en.text
    assert "+ Create draft" in r_en.text
    assert "calibrated growth engine" not in r_en.text

    # 2. Catalog has humanized labels (no underscores) and excludes restatement_any
    with i18n.language_context("en"):
        cat = LAB.metric_catalog()
    assert all("_" not in it["label"] for it in cat["items"])
    assert "restatement_any" not in [s["key"] for s in cat["signals"]]
    assert all(s["help"] for s in cat["signals"])

    # 3. Create draft and save merged Scoring + Filter (included sectors inverted to exclude_profiles) via X-Lab-Autosave
    r_new = client.post("/lab/new", data={"source_key": "value-investing", "display_name": "Clean Value"}, follow_redirects=False)
    assert r_new.status_code == 303
    assert "tab=puntuacion" in r_new.headers["location"]

    r_score = client.get("/lab?slug=clean_value&tab=puntuacion&lang=en")
    assert r_score.status_code == 200
    assert "Included sectors (12 Fama-French sectors)" in r_score.text
    assert "Included structural profiles" not in r_score.text
    assert "Live real funnel" not in r_score.text
    assert "Absolute curve" not in r_score.text
    assert "Failed internal control audit" in r_score.text
    assert r_score.text.index("Valuation (price / EV ratios)") < r_score.text.index("Accounting penalties &amp; quality floor")

    d = LAB.load_draft("clean_value")
    orig_ex_profiles = list(d["strategy"]["hygiene"]["exclude_profiles"])
    pillars = [{"id": "quality", "weight": 100, "metrics": [
        {"id": "roa", "catalog_metric": "roa", "aggregate": "recency_mean", "weight": 100, "normalization": "peer", "higher_is_better": True}
    ]}]
    yields = [{"id": "fcf_ev", "metric": "fcf_to_ev", "weight": 100}]
    r_auto = client.post(
        "/lab/clean_value/save-scoring",
        headers={"X-Lab-Autosave": "1"},
        data={
            "filter_included": "1",
            "display_name": "Clean Value Updated",
            "exclude_foreign": "1",
            "pillars_json": json.dumps(pillars),
            "valuation_yields_json": json.dumps(yields),
            "peer_group_by": "industry",
            "min_quality": "55",
            "quality_exponent": "0.70",
            "auto_threshold": "85",
            "manual_threshold": "75",
            "max_auto_companies": "10",
            "penalty_floor": "0.5",
            "active_signals": ["restatement_material", "adverse_icfr"],
        },
    )
    assert r_auto.status_code == 200
    assert r_auto.json()["ok"] is True
    d2 = LAB.load_draft("clean_value")
    assert d2["strategy"]["metadata"]["display_name"] == "Clean Value Updated"
    # Structural profiles from the base template are preserved untouched
    assert d2["strategy"]["hygiene"]["exclude_profiles"] == orig_ex_profiles

    # 4. FF12 Fama-French 12 industries filter works end-to-end (Lab save + FAST hygiene filter)
    from types import SimpleNamespace
    from src.screening.filter import _hygiene
    r_ff12 = client.post(
        "/lab/clean_value/save-scoring",
        headers={"X-Lab-Autosave": "1"},
        data={
            "filter_included": "1",
            "industries_mode": "include",
            "display_name": "Tech & Health Only",
            "include_industries": ["BusEq", "Hlth"],
            "exclude_foreign": "1",
            "pillars_json": json.dumps(pillars),
            "valuation_yields_json": json.dumps(yields),
            "peer_group_by": "industry",
            "min_quality": "55",
            "quality_exponent": "0.70",
            "auto_threshold": "85",
            "manual_threshold": "75",
            "max_auto_companies": "10",
            "penalty_floor": "0.5",
            "active_signals": ["restatement_material"],
        },
    )
    assert r_ff12.status_code == 200 and r_ff12.json()["ok"] is True
    d3 = LAB.load_draft("clean_value")
    ex_ind = set(d3["strategy"]["hygiene"]["exclude_industries"])
    assert "BusEq" not in ex_ind and "Hlth" not in ex_ind and "Enrgy" in ex_ind and "Money" in ex_ind
    dummy_c = SimpleNamespace(facts=SimpleNamespace(is_foreign=False, cik="0000000001"))
    assert _hygiene(dummy_c, "DEFAULT", d3["strategy"]["hygiene"], sic="1311")[0] == "HYGIENE"

    # 5. Tab 3 omits duplicate current template & supports vprof_only overextension exit
    r_deep = client.get("/lab?slug=clean_value&tab=deep&lang=es")
    assert r_deep.status_code == 200
    assert "Mantener actual (Value Investing)" in r_deep.text
    assert "Cambiar a Value Investing" not in r_deep.text
    r_save_deep = client.post(
        "/lab/clean_value/save-deep",
        headers={"X-Lab-Autosave": "1"},
        data={
            "deep_template_key": "",
            "discount_rate_pct": "10.0",
            "terminal_growth_pct": "2.5",
            "deterioration_mode": "quality_only",
            "deterioration_persist_runs": "2",
            "quality_drop_from_entry": "15",
            "overextension_mode": "vprof_only",
            "overextension_vprof_below": "30",
            "entry_tranche_expiry_weeks": "6",
            "macro_profile": "defensive_value",
            "benchmark": "SPY",
        },
    )
    assert r_save_deep.status_code == 200 and r_save_deep.json()["ok"] is True
    d4 = LAB.load_draft("clean_value")
    assert d4["strategy"]["exit_monitoring"]["deterioration_mode"] == "quality_only"
    assert d4["strategy"]["exit_monitoring"]["overextension_vprof_below"] == 30.0
    assert "overextension_sma_weeks" not in d4["strategy"]["exit_monitoring"]



def test_in_a_repository_checkout_a_draft_cannot_claim_a_builtin_file(tmp_path: Path, monkeypatch):
    """In a checkout the user strategies folder is config/strategies itself: `value_investing.json` there
    is Value, never the published copy of a draft called "Value Investing"."""
    _isolate_lab(tmp_path, monkeypatch)
    monkeypatch.setattr(LAB, "strategies_dir", lambda: SR.STRATEGIES_DIR)   # only read here, nothing is activated
    SR.clear_cache()
    d = LAB.create_draft("value-investing", "Value Investing")
    assert d["slug"] == "value_investing_2"
    # A draft saved with that slug before this check existed must not be activated over Value either.
    old = json.loads(json.dumps(d))
    old["strategy"]["strategy_id"] = "VALUE_INVESTING"
    assert LAB._identity_conflict("value_investing", old["strategy"]) == "Value Investing"
