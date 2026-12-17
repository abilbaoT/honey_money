"""User settings from Ajustes: validation, overrides merged into the config loaders, reset."""
import pytest

from src import user_settings
from src.db import connect
from src.portfolio import config as pf_cfg
from src.technical import config as tech_cfg


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "federales.db"
    monkeypatch.setattr(user_settings, "db_path", lambda: path)
    conn = connect(path)
    yield conn
    conn.close()


def test_validate_reads_spanish_numbers_and_checks_limits():
    assert user_settings.validate("cash_eur", "10.000,50") == 10000.5
    assert user_settings.validate("trades.price_tolerance_pct", "7,5") == 0.075
    assert user_settings.validate("planning.default_tranches_pct", "50 / 25 / 25") == [0.5, 0.25, 0.25]
    with pytest.raises(ValueError):
        user_settings.validate("planning.default_tranches_pct", "40/30/31")      # does not add up to 100
    with pytest.raises(ValueError):
        user_settings.validate("new_money.default_target_position_weight", "80")  # above 50 %
    with pytest.raises(ValueError):
        user_settings.validate("deep_llm_mode", "gpt")


def test_tranche_splits_accept_two_normal_or_three_prudent_parts():
    assert user_settings.validate("planning.default_tranches_pct", "60 / 40") == [0.6, 0.4]
    assert user_settings.validate("planning.stressed_tranches_pct", "34/33/33") == [0.34, 0.33, 0.33]
    with pytest.raises(ValueError):
        user_settings.validate("planning.stressed_tranches_pct", "50/50")
    for raw in ("100", "100/0", "50/49", "NaN/50", "25/25/25/25"):
        with pytest.raises(ValueError):
            user_settings.validate("planning.default_tranches_pct", raw)


def test_saved_values_override_config_until_reset(db):
    assert pf_cfg.load()["new_money"]["default_target_position_weight"] == 0.12
    changed = user_settings.save(db, {
        "new_money.default_target_position_weight": 0.08,
        "planning.stressed_tranches_pct": [0.2, 0.4, 0.4],
        "dividends.default_withholding_rate": 0.15,          # equal to the default: not stored
        "cash_eur": 5000.0,
    })
    assert set(changed) == {"new_money.default_target_position_weight", "planning.stressed_tranches_pct", "cash_eur"}
    assert pf_cfg.load()["new_money"]["default_target_position_weight"] == 0.08
    assert tech_cfg.load()["planning"]["stressed_tranches_pct"] == [0.2, 0.4, 0.4]
    assert tech_cfg.load()["planning"]["default_tranches_pct"] == [0.50, 0.50]   # untouched
    assert user_settings.value("cash_eur") == 5000.0

    user_settings.save(db, {"new_money.default_target_position_weight": 0.12})      # back to the default
    assert "new_money.default_target_position_weight" not in user_settings.stored()

    user_settings.reset(db)
    assert user_settings.stored() == {}
    assert pf_cfg.load()["new_money"]["default_target_position_weight"] == 0.12
    assert user_settings.value("cash_eur") == 0.0


def test_llm_mode_chosen_in_settings_wins(db, monkeypatch):
    from src.deep import llm
    monkeypatch.setenv("DEEP_LLM_BACKEND", "skill")
    assert llm.backend() == "skill"
    user_settings.save(db, {"deep_llm_mode": "none"})
    assert llm.backend() == "none"


def test_macro_tranche_switch_can_be_turned_off(db):
    from src.portfolio import allocator
    snap = {"tactical": {"alert_level": 2, "alert_label": "Tensión"},
            "technical_contract": {"alert_level": 2, "alert_label": "Tensión", "stressed_tranches": True}}
    pf = {"summary": {}, "open_positions": [], "by_strategy": [], "fx_eurusd": 1.1}
    wl = {"active": []}
    on = allocator.evaluate_new_money(db, 1000.0, "EUR", pf, wl, {}, snap, as_of="2026-12-01")
    assert on["macro"]["is_stressed"] is True
    user_settings.save(db, {"macro_auto_prudent_tranches": "off"})
    off = allocator.evaluate_new_money(db, 1000.0, "EUR", pf, wl, {}, snap, as_of="2026-12-01")
    assert off["macro"]["is_stressed"] is False
    assert off["macro"]["tranche_scheme_pct"] == tech_cfg.load()["planning"]["default_tranches_pct"]
