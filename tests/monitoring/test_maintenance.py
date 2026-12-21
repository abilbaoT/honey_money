"""Tests for automatic disk cache pruning (7.2) and smart FAST refresh proposals (7.3)."""
from __future__ import annotations

import json

import os
from pathlib import Path
import time

from src.db import connect
from src.monitoring.maintenance import fast_refresh_recommendation, prune_disk_caches
from src.screening.config.settings import settings


def test_prune_disk_caches_respects_age_protects_tracked_and_preserves_truth(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")

    # Sacred files that MUST NEVER be deleted
    db_file = tmp_path / "federales.db"
    conn = connect(db_file)
    conn.execute("INSERT INTO company (cik, ticker, name) VALUES ('0000910521','DECK','Deckers')")
    conn.execute(
        "INSERT INTO portfolio_position (cik, ticker, name, strategy_id, status, opened_at) "
        "VALUES ('0000910521','DECK','Deckers','VALUE_INVESTING','open','2026-01-10')"
    )
    conn.commit()
    sec_zip = tmp_path / "sec_edgar" / "companyfacts.zip"
    sec_zip.parent.mkdir(parents=True, exist_ok=True)
    sec_zip.write_bytes(b"X" * 500_000)
    lab_draft = tmp_path / "lab" / "mi_borrador.json"
    lab_draft.parent.mkdir(parents=True, exist_ok=True)
    lab_draft.write_text("{}", encoding="utf-8")

    # Seed recomputable cache files in `sec_facts`: 3 files of 0.6 MB each (limit = 1.0 MB)
    sf_dir = tmp_path / "cache" / "sec_facts"
    sf_dir.mkdir(parents=True, exist_ok=True)
    old_untracked = sf_dir / "CIK0000000111.json"
    old_protected = sf_dir / "CIK0000910521.json"   # DECK in Portfolio -> protected!
    fresh_untracked = sf_dir / "CIK0000000222.json"
    for p in (old_untracked, old_protected, fresh_untracked):
        p.write_bytes(b"0" * 600_000)

    old_ts = time.time() - 20 * 86400
    os.utime(old_untracked, (old_ts, old_ts))
    os.utime(old_protected, (old_ts - 100, old_ts - 100))  # even older, yet protected!

    # Seed `data/runs/` with 2 old Value runs + 1 recent Value run -> oldest deleted, latest always kept
    runs = tmp_path / "runs"
    for nm in ("2026-01-01_value-investing", "2026-03-01_value-investing", "2026-12-01_value-investing", "2026-02-01_small"):
        d = runs / nm
        d.mkdir(parents=True, exist_ok=True)
        (d / "run.json").write_text("{}", encoding="utf-8")

    cfg = {
        "cache_maintenance": {
            "enabled": True,
            "interval_days": 7,
            "min_age_days": 7,
            "max_total_cache_mb": 2.0,
            "subdir_limits_mb": {"sec_facts": 1.25},
            "runs_retention_days": 45,
            "keep_latest_runs_per_strategy": 1,
        }
    }
    res = prune_disk_caches(conn=conn, as_of="2026-12-16", force=False, cfg=cfg)
    assert res["ran"] is True
    assert not old_untracked.exists()       # evicted first
    assert old_protected.exists()           # protected because DECK is open in Portfolio!
    assert fresh_untracked.exists()         # too fresh (< 7 days)
    assert db_file.is_file() and sec_zip.is_file() and lab_draft.is_file()
    # Runs: 2 old value-investing runs pruned, latest value-investing kept, AND only small run kept even though >45d!
    assert res["runs_deleted"] == 2
    assert (runs / "2026-12-01_value-investing").is_dir()
    assert (runs / "2026-02-01_small").is_dir()

    # Running again 2 days later skips automatically due to 7-day cadence
    res2 = prune_disk_caches(conn=conn, as_of="2026-12-18", force=False, cfg=cfg)
    assert res2["ran"] is False
    assert res2["skipped_reason"] == "interval_not_elapsed"
    conn.close()


def test_cache_pressure_cannot_evict_active_tickers_even_when_over_limit(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", cache)
    tech = cache / "technical"
    tech.mkdir(parents=True)
    with connect(tmp_path / "federales.db") as conn:
        for cik, ticker in (("0000910521", "DECK"), ("0001403161", "V")):
            conn.execute("INSERT INTO company (cik, ticker) VALUES (?, ?)", (cik, ticker))
            conn.execute(
                "INSERT INTO portfolio_position (cik, ticker, strategy_id, status, opened_at) "
                "VALUES (?, ?, 'VALUE_INVESTING', 'open', '2026-01-01')",
                (cik, ticker),
            )
        for ticker in ("DECK", "V", "VLO"):
            (tech / f"{ticker}_daily.csv").write_bytes(b"x" * 100)
        archive = cache / "deep" / "submissions" / "CIK0000910521-submissions-001.json"
        archive.parent.mkdir(parents=True)
        archive.write_text("{}", encoding="utf-8")
        cfg = {"cache_maintenance": {"min_age_days": 0, "max_total_cache_mb": 0,
                                     "subdir_limits_mb": {"technical": 0}}}
        prune_disk_caches(conn=conn, cfg=cfg, force=True)
        assert sorted(p.name for p in tech.iterdir()) == ["DECK_daily.csv", "V_daily.csv"]
        assert archive.exists()


def test_fast_refresh_recommendation_on_macro_change_and_earnings_season(tmp_path: Path):
    conn = connect(tmp_path / "fr.db")
    # Seed latest FAST runs on 2026-05-10 for all 3 active strategies
    from src.state import active_versions

    current = active_versions()["fast"]
    for sid in ("VALUE_INVESTING", "MID_LARGE_COMPOUNDER", "SMALL_CAP_ASYMMETRY"):
        conn.execute(
            "INSERT INTO fast_run (run_dir, strategy_id, strategy_version, data_cutoff) VALUES (?,?,?,?)",
            (f"r_{sid}", sid, current[sid], "2026-05-10"),
        )
    def macro(cutoff, level, weights, complete=1):
        payload = json.dumps({"allocation": {"suggested_weights": weights}})
        conn.execute("INSERT INTO macro_snapshot (cutoff, alert_level, alert_label, payload_json, created_at, complete) "
                     "VALUES (?,?,?,?,?,?)", (cutoff, level, "", payload, cutoff, complete))
        conn.commit()

    macro("2026-05-10", 0, {"VALUE_INVESTING": 0.4, "MID_LARGE_COMPOUNDER": 0.4, "SMALL_CAP_ASYMMETRY": 0.2})

    # 1. Fresh (2026-05-20): before Q1 season close (05-31) and Macro unchanged -> NOT recommended
    r_ok = fast_refresh_recommendation(conn, as_of="2026-05-20")
    assert r_ok["recommended"] is False

    # 2. An incomplete reading that changes level changes nothing
    macro("2026-05-21", 3, {"VALUE_INVESTING": 0.6, "MID_LARGE_COMPOUNDER": 0.3, "SMALL_CAP_ASYMMETRY": 0.1}, complete=0)
    assert fast_refresh_recommendation(conn, as_of="2026-05-21")["recommended"] is False

    # 3. A complete reading changes level: only the strategy whose weight rises is proposed
    macro("2026-05-22", 2, {"VALUE_INVESTING": 0.5, "MID_LARGE_COMPOUNDER": 0.35, "SMALL_CAP_ASYMMETRY": 0.15})
    r_mac = fast_refresh_recommendation(conn, as_of="2026-05-22")
    assert [s["strategy_id"] for s in r_mac["strategies"]] == ["VALUE_INVESTING"]
    assert "subió su peso orientativo" in r_mac["strategies"][0]["reasons"][0]

    # 4. After Q1 earnings season closes (2026-06-05 > 2026-05-31): one entry per strategy, causes grouped
    r_sea = fast_refresh_recommendation(conn, as_of="2026-06-05")
    assert len(r_sea["strategies"]) == 3
    value = next(s for s in r_sea["strategies"] if s["strategy_id"] == "VALUE_INVESTING")
    assert len(value["reasons"]) == 2 and any("temporada trimestral Q1" in x for x in value["reasons"])
    assert fast_refresh_recommendation(conn, as_of="2026-06-05") == r_sea          # a second look adds nothing
    # A new strategy version joins the same entry instead of a second card
    conn.execute("UPDATE fast_run SET strategy_version='1.0.0' WHERE strategy_id='SMALL_CAP_ASYMMETRY'")
    small = next(s for s in fast_refresh_recommendation(conn, as_of="2026-06-05")["strategies"]
                 if s["strategy_id"] == "SMALL_CAP_ASYMMETRY")
    assert len(small["reasons"]) == 2 and "versión nueva" in small["reasons"][1]
    conn.close()


def test_inputs_of_an_offline_run_are_never_pruned(tmp_path, monkeypatch):
    # The XBRL of the reports, the parsed 10-K statements and the Yahoo split history are read by an offline FAST and
    # by `fetch splits --offline`; once deleted they only come back online, and the same cutoff gives other results.
    cache = tmp_path / "cache"
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", cache)
    inputs = [cache / "sec_xbrl" / "companies" / "CIK0000088948.json",
              cache / "sec_statements" / "0000088948-26-000010.json", cache / "splits_yahoo.parquet",
              # daily prices of the historical study and the Lab: lost on 17/12/2026 with the oldest study files
              cache / "study" / "prices_strategy_comparison.parquet",
              cache / "study" / "ohlcv_technical_700e02da2d21.parquet"]
    others = [cache / "deep" / "companyfacts" / "CIK0000088948.json",
              cache / "study" / "weekly_scores_728f26131a5b.pkl", cache / "study" / "prices_note.txt"]
    for p in inputs + others:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * 100)
    cfg = {"cache_maintenance": {"min_age_days": 0, "max_total_cache_mb": 0,
                                 "subdir_limits_mb": {"sec_xbrl": 0, "sec_statements": 0, "deep": 0, "study": 0}}}
    prune_disk_caches(conn=None, cfg=cfg, force=True)
    assert all(p.exists() for p in inputs) and not any(p.exists() for p in others)


def test_global_budget_preserves_latest_generation_and_reports_excess(tmp_path, monkeypatch):
    import os
    from src.monitoring import maintenance as m
    from src.financials.config import load_config
    root = tmp_path / "cache"
    monkeypatch.setattr(m.settings, "CACHE_DIR", root)
    monkeypatch.setattr(m.settings, "DATA_DIR", tmp_path)
    current = root / "sec_facts" / f"financial_data_v{load_config().version}" / "a.pkl"
    old = root / "sec_facts/obsolete/a.pkl"
    prices = root / "study/prices_us.parquet"
    for i, p in enumerate((current, old, prices)):
        p.parent.mkdir(parents=True)
        p.write_bytes(bytes(1024 * 1024))
        os.utime(p, (100+i, 100+i))
    cfg = {"cache_maintenance": {"max_total_cache_mb": 1}}
    m.prune_disk_caches(force=True, cfg=cfg)
    assert prices.exists() and current.exists() and not old.exists()
    current.touch()
    cfg["cache_maintenance"]["max_total_cache_mb"] = 0
    assert m.prune_disk_caches(force=True, cfg=cfg)["protected_excess_mb"] == 1
