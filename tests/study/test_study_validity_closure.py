"""Step 6 closure tests: common study validity reader across Track Record and Lab
(missing, outdated, incompatible, and current studies in ES and EN)."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from src import db, i18n, lab as LAB
from src.screening.config.settings import settings
from src.study import track_record as TR
from src.ui.app import create_app


def _make_valid_comparison_json(*, study_version="1.4.0", strategy_versions=None, with_pbt=True) -> dict:
    sver = strategy_versions or {"value-investing": "2.2.2", "mid-large": "4.2.4", "small": "4.4.4"}
    fridays = [f"2012-01-{6 + i:02d}" for i in range(5)]
    strats = {}
    for sk, ver in sver.items():
        s = {
            "meta": {"label": sk},
            "strategy_id": sk.upper().replace("-", "_"),
            "strategy_version": ver,
            "approved_policy": {
                "threshold": 85 if sk == "value-investing" else 80,
                "a1": {"cagr": 0.16, "max_drawdown": -0.30, "sharpe": 0.85, "alpha": {"SPY": 0.03}, "rolling": {"SPY": {"5y": {"beat_rate": 0.8}}}},
                "a2": {"cagr": 0.18, "max_drawdown": -0.28, "sharpe": 0.90},
                "ops": {"avg_positions": 8.0, "annual_turnover": 0.35},
                "survivorship": {"stress": {"0%": {"a1_cagr": 0.12}, "-50%": {"a1_cagr": 0.10}, "-100%": {"a1_cagr": 0.08}}},
                "series": {"a1_nav": [1.0, 1.02, 1.03, 1.05, 1.08]},
            },
            "thresholds": {},
        }
        if with_pbt:
            s["policy_by_threshold"] = {
                "85": {"threshold": 85, "automatic_threshold": 90 if sk == "value-investing" else 85,
                       "a1": {"cagr": 0.15}, "a2": {"cagr": 0.17}, "mean_positions": 8.0, "mean_exposure": 0.9, "cash_only_weeks": 0, "manual_entries": []},
            }
        strats[sk] = s
    return {
        "meta": {
            "study_version": study_version,
            "generated_at": "2026-12-19T20:05:05+00:00",
            "start_date": "2012-01-06",
            "end_date": "2026-11-20",
            "years": 14.87,
            "weeks": 777,
            "counts": {"listed_with_snaps": 2401, "delisted_with_snaps": 3033},
        },
        "fridays": fridays,
        "benchmarks": {"SPY": {"metrics": {"cagr": 0.139, "max_drawdown": -0.31, "sharpe": 0.80}}},
        "benchmark_series": {"SPY": [1.0, 1.01, 1.02, 1.03, 1.04]},
        "strategies": strats,
        "combined": {},
        "recommended_combined": {
            "policy_small80": {
                "thresholds": {"value-investing": 85, "mid-large": 80, "small": 80},
                "modes": {
                    "a1": {
                        "fixed_40_40_20": {"metrics": {"cagr": 0.19, "max_drawdown": -0.28, "sharpe": 0.95}},
                        "macro_bands": {"metrics": {"cagr": 0.1964, "max_drawdown": -0.27, "sharpe": 1.0}},
                    },
                    "a2": {
                        "fixed_40_40_20": {"metrics": {"cagr": 0.21, "max_drawdown": -0.26, "sharpe": 1.05}},
                        "macro_bands": {"metrics": {"cagr": 0.2181, "max_drawdown": -0.25, "sharpe": 1.1}},
                    },
                },
            }
        },
        "macro": {"version": "2.4.4", "months_evaluated": 179, "months_with_oas": 35},
    }


def test_common_study_reader_distinguishes_missing_incompatible_outdated_current(tmp_path):
    sdir = tmp_path / "studies" / "strategy_comparison"

    # 1. Missing
    st_miss = TR.inspect_comparison_study(sdir)
    assert st_miss["status"] == "missing" and st_miss["is_current"] is False
    assert "honey_money study compare" in st_miss["regenerate_cmd"]
    sum_miss = TR.load_study_summary(sdir)
    assert sum_miss["available"] is False and sum_miss["study_status"] == "missing"

    # 2. Incompatible (corrupt JSON & incomplete structure)
    sdir.mkdir(parents=True)
    (sdir / "results.json").write_text("{corrupt", encoding="utf-8")
    st_bad = TR.inspect_comparison_study(sdir)
    assert st_bad["status"] == "incompatible" and st_bad["is_current"] is False and st_bad["readable"] is False
    sum_bad = TR.load_study_summary(sdir)
    assert sum_bad["available"] is False and sum_bad["study_status"] == "incompatible"

    (sdir / "results.json").write_text(json.dumps({"meta": {"study_version": "1.4.0"}}), encoding="utf-8")
    st_inc = TR.inspect_comparison_study(sdir)
    assert st_inc["status"] == "incompatible" and st_inc["readable"] is False

    # 3. Outdated (1.3.0 with old strategy versions and missing policy_by_threshold)
    old_payload = _make_valid_comparison_json(
        study_version="1.3.0",
        strategy_versions={"value-investing": "2.2.1", "mid-large": "4.2.2", "small": "4.4.2"},
        with_pbt=False,
    )
    (sdir / "results.json").write_text(json.dumps(old_payload), encoding="utf-8")
    st_old = TR.inspect_comparison_study(sdir)
    assert st_old["status"] == "outdated" and st_old["is_current"] is False and st_old["readable"] is True
    assert st_old["version"] == "1.3.0" and st_old["expected_version"] == "1.4.0"
    assert st_old["generated_at"] == "2026-12-19T20:05:05+00:00"
    assert st_old["reasons"]
    sum_old = TR.load_study_summary(sdir)
    assert sum_old["available"] is True and sum_old["is_current"] is False and sum_old["study_status"] == "outdated"

    # 4. Current (1.4.0 matching all 3 strategies & policy_by_threshold)
    cur_payload = _make_valid_comparison_json()
    (sdir / "results.json").write_text(json.dumps(cur_payload), encoding="utf-8")
    st_cur = TR.inspect_comparison_study(sdir)
    assert st_cur["status"] == "current" and st_cur["is_current"] is True and st_cur["readable"] is True
    sum_cur = TR.load_study_summary(sdir)
    assert sum_cur["available"] is True and sum_cur["is_current"] is True and sum_cur["study_status"] == "current"


def test_track_record_and_lab_ui_never_present_outdated_study_as_current(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    sdir = data_dir / "studies" / "strategy_comparison"
    sdir.mkdir(parents=True)
    monkeypatch.setattr(settings, "DATA_DIR", data_dir)
    monkeypatch.setattr(settings, "CACHE_DIR", data_dir / "cache")
    conn = db.connect(data_dir / "federales.db")
    conn.close()

    # Write outdated 1.3.0 study
    old_payload = _make_valid_comparison_json(
        study_version="1.3.0",
        strategy_versions={"value-investing": "2.2.1", "mid-large": "4.2.2", "small": "4.4.2"},
        with_pbt=False,
    )
    (sdir / "results.json").write_text(json.dumps(old_payload), encoding="utf-8")

    # Lab helper must flag study as outdated and NOT mark references as current
    refs, ref_status = LAB._load_reference_benchmarks_with_status()
    assert ref_status["status"] == "outdated" and ref_status["is_current"] is False
    assert all(r.get("is_current") is False for r in refs)

    client = TestClient(create_app())
    for lang, expected_phrase in (("es", "desactualizado"), ("en", "outdated")):
        r = client.get(f"/track-record?tab=history&lang={lang}")
        assert r.status_code == 200
        assert expected_phrase in r.text.lower()
        assert "1.3.0" in r.text and "1.4.0" in r.text
        assert "honey_money study compare" in r.text

    # Upgrade to current 1.4.0 -> both Track Record and Lab mark it current
    (sdir / "results.json").write_text(json.dumps(_make_valid_comparison_json()), encoding="utf-8")
    refs2, ref_status2 = LAB._load_reference_benchmarks_with_status()
    assert ref_status2["status"] == "current" and ref_status2["is_current"] is True
    assert len(refs2) == 3 and all(r.get("is_current") is True for r in refs2)
    r_cur = client.get("/track-record?tab=history&lang=es")
    assert r_cur.status_code == 200 and "1.4.0" in r_cur.text
    assert "desactualizado" not in r_cur.text.lower()
