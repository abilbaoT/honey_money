"""The plan states what decides it today, why it pauses and what would unlock it, without changing it."""
from src import i18n
from src.technical.planner import _gate_summary

BASE = dict(price=110.0, price_date="2026-12-18", max_p=100.0, thesis_state="intact", alert_level=0,
            review_date="2026-12-01", pending_review=False, restriction=None, events=[], ext_status="NORMAL",
            valid_supports=[{"lower_bound": 90.0, "upper_bound": 95.0}], macro_stressed=False,
            macro_contract={}, weekly_close=110.0, smas={"30w": 100.0, "50w": None})


def test_above_ceiling_names_price_gap_date_and_support_unlock():
    g = _gate_summary("WAIT_FOR_PULLBACK", [], **BASE)
    assert "110" in g["dominant"] and g["value"] == 0.1 and g["date"] == "2026-12-18"
    assert "90.00" in g["next_unlock"] or "90,00" in g["next_unlock"]
    assert g["close_vs_sma"] == {"30w": 0.1, "50w": None}


def test_event_pause_review_block_and_panic_tranches():
    g = _gate_summary("PAUSE_FOR_EVENT", [], **{**BASE, "price": 95.0, "events": [{"date": "2026-12-22"}]})
    assert g["date"] == "2026-12-22" and "2026-12-22" in g["next_unlock"]
    blocked = _gate_summary("BLOCKED", [], **{**BASE, "thesis_state": "broken", "alert_level": 3, "pending_review": True})
    assert blocked["value"] == 3 and blocked["date"] == "2026-12-01" and "DEEP" in blocked["next_unlock"]
    panic = _gate_summary("ENTER_PARTIAL", [{"id": "TRAMO_2_SOPORTE", "status": "PENDING", "expiry_date": "2027-01-15"}],
                          **{**BASE, "price": 95.0, "macro_stressed": True, "macro_contract": {"alert_label": "Pánico"}})
    assert "Pánico" in panic["pause_cause"] and "2027-01-15" in panic["next_unlock"]
    with i18n.language_context("en"):
        assert "Prudent tranches" in _gate_summary("ENTER_PARTIAL", [], **{**BASE, "price": 95.0, "macro_stressed": True,
                                                                         "macro_contract": {"alert_label": "Panic"}})["pause_cause"]
