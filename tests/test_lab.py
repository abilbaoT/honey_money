"""Unit & UI tests for the Strategy Laboratory (`src/lab.py` + `/lab` web routes)."""
from __future__ import annotations

import json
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

    # 3. Seed synthetic last_eval distributions and verify 1-click auto-calibration
    LAB._eval_path(slug).write_text(json.dumps({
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


def test_lab_web_routes_render_all_6_tabs_and_forms(tmp_path: Path, monkeypatch):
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
