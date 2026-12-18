"""The SEC identification must be the user's own: the default and the .env.example value are refused."""
import pytest

from src.fetch import sec_http


@pytest.mark.parametrize("ua", ["", "investment_bot@example.com", "Nombre Apellido tu-email@ejemplo.com", "Jane Doe"])
def test_placeholder_identification_is_refused(ua, monkeypatch):
    monkeypatch.setattr(sec_http.settings, "SEC_USER_AGENT", ua)
    with pytest.raises(RuntimeError, match="SEC_USER_AGENT"):
        sec_http.user_agent()


def test_real_identification_is_sent(monkeypatch):
    monkeypatch.setattr(sec_http.settings, "SEC_USER_AGENT", "Jane Doe jane@mail.test")
    assert sec_http.user_agent() == "Jane Doe jane@mail.test"
