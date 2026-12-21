"""End-to-end verification of dynamic strategy discovery (`src/strategy_registry.py`).

Proves that dropping a new strategy JSON into `config/strategies/` (with zero Python changes)
automatically exposes it in CLI resolution, SQLite `strategy_registry`, FAST state sync,
Macro allocation (`macro_profile`), Ajustes (`allocation.base_weights`), and the web UI,
and that archiving/removing the JSON preserves its display name in SQLite for historical records.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import shutil

from fastapi.testclient import TestClient

from src import db, labels, state, strategy, strategy_registry as reg, user_settings
from src.macro import config as macro_cfg, engine as macro_engine
from src.monitoring import triggers as mon_triggers
from src.portfolio import config as portfolio_cfg, journal as portfolio_journal
from src.screening.config.settings import settings
from src.ui.app import create_app


def _copy_strategies_with_fourth(tmp_path: Path, *, include_fourth: bool = True, macro_profile: str = "defensive_value") -> Path:
    sdir = tmp_path / "strategies"
    sdir.mkdir(parents=True, exist_ok=True)
    for src_file in sorted(reg.STRATEGIES_DIR.glob("*.json")):
        shutil.copy2(src_file, sdir / src_file.name)
    if include_fourth:
        base = json.loads((sdir / "value_investing.json").read_text(encoding="utf-8"))
        fourth = copy.deepcopy(base)
        fourth["strategy_id"] = "QUALITY_DIVIDEND"
        fourth["strategy_version"] = "1.0.0"
        fourth["metadata"] = {
            "display_name": "Dividendos de Calidad",
            "cli_key": "quality-dividend",
            "aliases": ["qdiv", "quality_dividend"],
            "short": "qdiv",
            "color": "#7c3aed",
            "benchmark": "SPY",
            "macro_profile": macro_profile,
            "order": 4,
            "active": True,
        }
        (sdir / "quality_dividend.json").write_text(json.dumps(fourth, ensure_ascii=False, indent=2), encoding="utf-8")
    return sdir


def test_builtin_strategies_load_metadata_and_sync_to_sqlite(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    reg.clear_cache()

    specs = reg.all_strategies()
    ids = [s.strategy_id for s in specs]
    assert ids == ["VALUE_INVESTING", "MID_LARGE_COMPOUNDER", "SMALL_CAP_ASYMMETRY"]
    assert specs[0].display_name == "Value Investing"
    assert specs[1].display_name == "Compounders"
    assert specs[2].display_name == "Small Caps"
    assert all(s.has_deep_profile for s in specs)

    conn = db.connect(tmp_path / "federales.db")
    try:
        rows = conn.execute(
            "SELECT strategy_id, cli_key, display_name, active, has_deep_profile, macro_profile "
            "FROM strategy_registry ORDER BY sort_order"
        ).fetchall()
        assert [(r["strategy_id"], r["cli_key"], r["display_name"], r["active"]) for r in rows] == [
            ("VALUE_INVESTING", "value-investing", "Value Investing", 1),
            ("MID_LARGE_COMPOUNDER", "mid-large", "Compounders", 1),
            ("SMALL_CAP_ASYMMETRY", "small", "Small Caps", 1),
        ]
    finally:
        conn.close()


def test_fourth_strategy_discovered_end_to_end_without_python_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    sdir = _copy_strategies_with_fourth(tmp_path, include_fourth=True, macro_profile="defensive_value")
    monkeypatch.setattr(reg, "STRATEGIES_DIR", sdir)
    monkeypatch.setattr(strategy, "STRATEGIES_DIR", sdir)
    reg.clear_cache()

    try:
        # 1. Registry, labels, triggers and CLI resolution discover the 4th strategy automatically
        assert "QUALITY_DIVIDEND" in reg.valid_strategy_ids()
        assert "QUALITY_DIVIDEND" in labels.valid_strategy_ids()
        assert labels.strategy_label("QUALITY_DIVIDEND") == "Dividendos de Calidad"
        assert labels.strategy_cli_key("QUALITY_DIVIDEND") == "quality-dividend"
        assert labels.normalize_strategy_id("qdiv") == "QUALITY_DIVIDEND"
        assert strategy.path_of("quality-dividend") == (sdir / "quality_dividend.json").resolve()
        assert strategy.key_of("QUALITY_DIVIDEND") == "quality-dividend"
        loaded = strategy.load("quality-dividend")
        assert loaded["strategy_id"] == "QUALITY_DIVIDEND"
        assert not reg.has_deep_profile("QUALITY_DIVIDEND")
        assert "QUALITY_DIVIDEND" in mon_triggers._strategy_config_map()

        # 2. SQLite strategy_registry syncs the 4th strategy and FAST import marks it is_latest=1
        conn = db.connect(tmp_path / "federales.db")
        try:
            reg_row = conn.execute(
                "SELECT * FROM strategy_registry WHERE strategy_id='QUALITY_DIVIDEND'"
            ).fetchone()
            assert reg_row is not None
            assert reg_row["display_name"] == "Dividendos de Calidad"
            assert reg_row["active"] == 1
            assert reg_row["has_deep_profile"] == 0

            run_dir = tmp_path / "runs" / "2026-12-10_quality-dividend"
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "run.json").write_text(json.dumps({
                "strategy_id": "QUALITY_DIVIDEND",
                "strategy_version": "1.0.0",
                "data_cutoff": "2026-12-10",
            }), encoding="utf-8")
            (run_dir / "company_scores.json").write_text(json.dumps({
                "strategy_id": "QUALITY_DIVIDEND",
                "strategy_version": "1.0.0",
                "data_cutoff": "2026-12-10",
                "companies": [
                    {
                        "cik": "0000123456",
                        "ticker": "DIVC",
                        "name": "Dividend Corp",
                        "quality": {"score": 88.0, "covered": True, "pillars": {}},
                        "valuation": {"score": 92.0},
                        "selection": {"rank": 1, "combined": 90.0, "selected": True, "gate": "auto"},
                    }
                ],
            }), encoding="utf-8")

            rid = state.import_fast_run_to_db(conn, run_dir)
            assert rid is not None
            fr = conn.execute("SELECT is_latest, strategy_key FROM fast_run WHERE id=?", (rid,)).fetchone()
            assert fr["is_latest"] == 1
            assert fr["strategy_key"] == "quality-dividend"

            state.sync_all_states(conn, as_of="2026-12-10")
            st_row = state.get_pair_state(conn, "0000123456", "QUALITY_DIVIDEND", as_of="2026-12-10")
            assert st_row is not None
            assert st_row["stage"] == "fast_candidate"
            assert st_row["allowed_action"] == "run_deep"

            # 3. user_settings handles 4 strategies smoothly (default 0% for the new one, 4-value input accepted)
            w_row = next(r for r in user_settings.rows() if r["key"] == "allocation.base_weights")
            assert "Dividendos de Calidad" in w_row["label"]
            assert w_row["value"]["QUALITY_DIVIDEND"] == 0.0
            parsed = user_settings.validate("allocation.base_weights", "35 / 35 / 15 / 15")
            assert parsed == {
                "VALUE_INVESTING": 0.35,
                "MID_LARGE_COMPOUNDER": 0.35,
                "SMALL_CAP_ASYMMETRY": 0.15,
                "QUALITY_DIVIDEND": 0.15,
            }

            # 4. Macro allocation: with 0% base weight it stays 0%; with positive weight it inherits macro_profile tilts
            mcfg = macro_cfg.load()
            rates = {
                "level": "altos", "us2y_trend_3m": "estables", "trend_3m": "estables", "real_trend_3m": "estables",
                "strategy_hurdle_rates_pct": {"VALUE_INVESTING": 9.0, "MID_LARGE_COMPOUNDER": 10.0, "SMALL_CAP_ASYMMETRY": 11.0, "QUALITY_DIVIDEND": 9.0},
            }
            credit = {"state": "normal", "direction": "estable", "ccc_state": "normal", "nfci_state": "acomodaticias", "sharp_widening": False}
            tactical = {"vix_state": "normal", "iwm_state": "alcista", "qqq_state": "alcista"}

            alloc_zero = macro_engine.suggest_allocation(rates, credit, tactical, {}, mcfg)
            assert alloc_zero["suggested_weights"]["QUALITY_DIVIDEND"] == 0.0
            assert alloc_zero["labels"]["QUALITY_DIVIDEND"] == "Dividendos de Calidad"
            assert abs(sum(alloc_zero["suggested_weights"].values()) - 1.0) < 1e-6

            mcfg_pos = copy.deepcopy(mcfg)
            mcfg_pos["allocation"]["base_weights"] = dict(parsed)
            alloc_pos = macro_engine.suggest_allocation(rates, credit, tactical, {}, mcfg_pos)
            assert alloc_pos["suggested_weights"]["QUALITY_DIVIDEND"] > 0.15  # defensive_value benefits from high_real_rates
            assert abs(sum(alloc_pos["suggested_weights"].values()) - 1.0) < 1e-6

            # Insert a finished DEEP analysis for DIVC under the 4th strategy so Watchlist & Track Record show it too
            conn.execute(
                "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, "
                "deep_config_version, inputs_key, code_commit, price, created_at, updated_at) "
                "VALUES ('0000123456', ?, 'QUALITY_DIVIDEND', '2026-12-10', '2026-09-30', 'done', 'mechanical', "
                "'3.6.3', 'k_qdiv', 'abc', 100.0, '2026-12-10T00:00:00Z', '2026-12-10T00:00:00Z')",
                (rid,),
            )
            conn.commit()
            state.sync_all_states(conn, as_of="2026-12-10")

            # 5. Journal timeline & Web UI render the 4th strategy without any legacy maps
            tl = portfolio_journal.build_company_timeline(conn, "0000123456")
            assert any(e["strategy_id"] == "QUALITY_DIVIDEND" and e["strategy_label"] == "Dividendos de Calidad" for e in tl)

            client = TestClient(create_app(demo_mode=True))
            for url in ("/fast", "/settings", "/watchlist", "/journal?tab=diario", "/allocate", "/track-record?tab=forward"):
                resp = client.get(url)
                assert resp.status_code == 200, f"{url} returned {resp.status_code}"
                assert "Dividendos de Calidad" in resp.text, f"{url} missing 4th strategy label"
            # Portfolio renders cleanly with 200 as well
            assert client.get("/portfolio").status_code == 200

            # 6. Removing the 4th JSON marks it inactive in SQLite while preserving its display name
            (sdir / "quality_dividend.json").unlink()
            reg.clear_cache()
            reg.sync_strategy_registry(conn, commit=True)
            archived = conn.execute(
                "SELECT active, display_name FROM strategy_registry WHERE strategy_id='QUALITY_DIVIDEND'"
            ).fetchone()
            assert archived["active"] == 0
            assert archived["display_name"] == "Dividendos de Calidad"
            assert reg.strategy_label("QUALITY_DIVIDEND", conn=conn) == "Dividendos de Calidad"
            tl_after = portfolio_journal.build_company_timeline(conn, "0000123456")
            assert any(e["strategy_id"] == "QUALITY_DIVIDEND" and e["strategy_label"] == "Dividendos de Calidad" for e in tl_after)
        finally:
            conn.close()
    finally:
        reg.clear_cache()


def test_no_legacy_strategy_maps_or_shims():
    pcfg = portfolio_cfg.load()
    assert "strategies" not in pcfg

    mcfg = macro_cfg.load()
    alloc = mcfg["allocation"]
    assert "strategy_labels" not in alloc
    valid_profiles = set(reg.MACRO_PROFILES)
    for tilt_name, tmap in alloc["tilts"].items():
        assert set(tmap.keys()).issubset(valid_profiles), f"Tilt {tilt_name} uses non-profile keys: {tmap}"

    for legacy_attr in ("STRATEGY_SPECS", "VALID_STRATEGIES", "CLI_KEY_BY_STRATEGY", "STRATEGY_BY_CLI_KEY"):
        assert not hasattr(labels, legacy_attr), f"Legacy shim labels.{legacy_attr} should be removed"
