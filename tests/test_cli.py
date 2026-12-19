"""Command line: a mistake the user can fix ends with one clear line and exit code 2, never a traceback."""
import pytest

from src.cli import main


@pytest.mark.parametrize("argv, expected", [
    (["run", "--strategy", "nonexistent", "--offline", "--cutoff", "2026-12-08"], "Unknown strategy 'nonexistent'"),
    (["score", "--run-dir", "{tmp}/missing"], "run `honey_money screen` first"),
    (["deep", "--run-dir", "{tmp}/missing"], "run `honey_money score` first"),
    (["fetch", "statements", "--run-dir", "{tmp}/missing"], "run `honey_money screen` first"),
    (["fetch", "documents", "--cutoff", "2026-12-08", "--run-dir", "{tmp}/missing"], "run `honey_money screen` first"),
    (["health", "--run-dir", "{tmp}/missing"], "run `honey_money screen` first"),
    (["health", "--accept", "999999"], "proposal 999999 does not exist"),
    (["deep", "reconcile", "--analysis-id", "999999"], "DEEP analysis #999999 does not exist"),
    (["lab", "eval", "--slug", "no_such_draft"], "Lab draft 'no_such_draft' not found"),
    (["study", "no-such-study"], "Unknown study 'no-such-study'"),
])
def test_user_mistakes_give_one_clear_line(argv, expected, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("HONEY_MONEY_DEBUG", raising=False)
    monkeypatch.setenv("HONEY_MONEY_LANG", "en")
    argv = [a.replace("{tmp}", str(tmp_path)) for a in argv]
    assert main(argv) == 2
    err = capsys.readouterr().err
    assert f"honey_money {argv[0]}: error:" in err and expected in err
    assert "Traceback" not in err


def test_missing_draft_in_spanish_is_still_a_cli_error(capsys, monkeypatch):
    monkeypatch.setenv("HONEY_MONEY_LANG", "es")
    assert main(["lab", "eval", "--slug", "no_such_draft"]) == 2
    assert "No existe el borrador «no_such_draft»" in capsys.readouterr().err


def test_debug_variable_keeps_the_traceback(monkeypatch):
    from src.cli import UserError

    monkeypatch.setenv("HONEY_MONEY_DEBUG", "1")
    with pytest.raises(UserError):
        main(["study", "no-such-study"])


def test_empty_deep_check_says_so(capsys):
    assert main(["deep", "check", "--only", "ZZZZZ", "--offline"]) == 0
    assert "No hay análisis DEEP terminados" in capsys.readouterr().out


def test_a_server_on_every_interface_is_opened_locally():
    from src.cli import _local_host

    assert _local_host("0.0.0.0") == "127.0.0.1" and _local_host("::") == "127.0.0.1"
    assert _local_host("localhost") == "localhost" and _local_host("192.168.1.5") == "192.168.1.5"
