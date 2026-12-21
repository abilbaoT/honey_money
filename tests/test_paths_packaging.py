"""Tests for repo-vs-packaged path resolution and dual-dir custom strategy loading."""
from __future__ import annotations

import json
from pathlib import Path
import shutil

import pytest

from src import paths, strategy, strategy_registry as reg
from src.deep import config as deep_cfg


def test_repo_checkout_paths_default(monkeypatch):
    monkeypatch.delenv("HONEY_MONEY_HOME", raising=False)
    monkeypatch.delenv("HONEY_MONEY_CONFIG_DIR", raising=False)
    monkeypatch.delenv("FEDERALES_DATA_DIR", raising=False)

    assert paths.is_repo_checkout() is True
    assert paths.config_dir() == paths.repo_root() / "config"
    assert paths.app_home_dir() == paths.repo_root()
    assert paths.default_data_dir() == paths.repo_root() / "data"
    assert paths.env_file() == paths.repo_root() / ".env"
    from src.screening.config.settings import settings
    assert paths.user_strategies_dir() == settings.DATA_DIR / "custom_strategies"
    assert paths.user_deep_strategies_dir() == settings.DATA_DIR / "custom_deep_strategies"


def test_packaged_mode_separates_bundled_config_and_user_data(monkeypatch, tmp_path):
    fake_home = tmp_path / "user_home"
    fake_data = fake_home / "data"
    monkeypatch.setattr(paths, "is_repo_checkout", lambda: False)
    monkeypatch.setenv("HONEY_MONEY_HOME", str(fake_home))
    monkeypatch.delenv("FEDERALES_DATA_DIR", raising=False)
    monkeypatch.delenv("HONEY_MONEY_CONFIG_DIR", raising=False)

    from src.screening.config.settings import settings

    monkeypatch.setattr(settings, "DATA_DIR", fake_data)

    assert paths.app_home_dir() == fake_home.resolve()
    assert paths.default_data_dir() == fake_data.resolve()
    assert paths.env_file() == (fake_home / ".env").resolve()
    assert paths.user_strategies_dir() == fake_data / "custom_strategies"
    assert paths.user_deep_strategies_dir() == fake_data / "custom_deep_strategies"


def test_dual_dir_custom_strategy_discovery(monkeypatch, tmp_path):
    bundled_s = tmp_path / "bundled" / "strategies"
    bundled_d = tmp_path / "bundled" / "deep_strategies"
    user_s = tmp_path / "user" / "custom_strategies"
    user_d = tmp_path / "user" / "custom_deep_strategies"
    for d in (bundled_s, bundled_d, user_s, user_d):
        d.mkdir(parents=True)

    # Copy one real strategy + deep profile into bundled dir
    orig_s = paths.repo_root() / "config" / "strategies" / "value_investing.json"
    orig_d = paths.repo_root() / "config" / "deep_strategies" / "value_investing.json"
    shutil.copy2(orig_s, bundled_s / orig_s.name)
    shutil.copy2(orig_d, bundled_d / orig_d.name)

    # Create a custom user strategy + deep profile in user dir
    custom_s = json.loads(orig_s.read_text(encoding="utf-8"))
    custom_s["strategy_id"] = "MY_PACKAGED_TEST"
    custom_s["metadata"].update(short="my_packaged_test", aliases=[])
    custom_s["metadata"]["cli_key"] = "my-packaged-test"
    custom_s["metadata"]["display_name"] = "My Packaged Test"
    (user_s / "my_packaged_test.json").write_text(json.dumps(custom_s), encoding="utf-8")

    custom_d = json.loads(orig_d.read_text(encoding="utf-8"))
    custom_d["strategy_id"] = "MY_PACKAGED_TEST"
    (user_d / "my_packaged_test.json").write_text(json.dumps(custom_d), encoding="utf-8")

    monkeypatch.setattr(reg, "STRATEGIES_DIR", bundled_s)
    monkeypatch.setattr(reg, "DEEP_STRATEGIES_DIR", bundled_d)
    monkeypatch.setattr(reg, "user_strategies_dir", lambda: user_s)
    monkeypatch.setattr(reg, "user_deep_strategies_dir", lambda: user_d)
    monkeypatch.setattr(deep_cfg, "STRATEGIES_DIR", bundled_d)
    monkeypatch.setattr(deep_cfg, "user_deep_strategies_dir", lambda: user_d)
    reg.clear_cache()

    try:
        ids = reg.valid_strategy_ids()
        assert "VALUE_INVESTING" in ids
        assert "MY_PACKAGED_TEST" in ids

        spec = reg.get_strategy("my-packaged-test")
        assert spec is not None
        assert spec.has_deep_profile is True
        assert spec.config_path == (user_s / "my_packaged_test.json").resolve()

        loaded = strategy.load("my-packaged-test")
        assert loaded["strategy_id"] == "MY_PACKAGED_TEST"

        prof = deep_cfg.strategy_profile("MY_PACKAGED_TEST")
        assert prof["strategy_id"] == "MY_PACKAGED_TEST"
    finally:
        reg.clear_cache()


def test_pyproject_bundles_config_and_ui_assets():
    text = (paths.repo_root() / "pyproject.toml").read_text(encoding="utf-8")
    assert 'build-backend = "hatchling.build"' in text
    assert '"config" = "src/_config"' in text
    assert 'honey_money = "src.cli:main"' in text
    assert (paths.repo_root() / "instalar.bat").is_file()
    assert (paths.repo_root() / "install.sh").is_file()


def test_duplicate_ids_and_aliases_cannot_shadow_an_installed_strategy(tmp_path):
    cfg = json.loads(next(reg.STRATEGIES_DIR.glob("*.json")).read_text(encoding="utf-8"))
    clone = tmp_path / "second.json"
    for sid in (cfg["strategy_id"], "SECOND"):
        cfg["strategy_id"] = sid
        clone.write_text(json.dumps(cfg), encoding="utf-8")
        with pytest.raises(ValueError):
            reg._load_specs((reg.STRATEGIES_DIR, tmp_path), ())


def test_checkout_moves_only_local_pairs_and_reopening_is_idempotent(tmp_path, monkeypatch):
    import subprocess
    from src.screening.config.settings import settings
    from src import lab
    cfg = tmp_path / "config"
    shutil.copytree(paths.config_dir(), cfg)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "config"], cwd=tmp_path, check=True, capture_output=True)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path / "data")
    draft = lab.create_draft("value-investing", "Local trial", slug="local_trial")
    for folder, key in (("strategies", "strategy"), ("deep_strategies", "deep_profile")):
        (cfg / folder / "local_trial.json").write_text(json.dumps(draft[key]), encoding="utf-8")
    monkeypatch.setattr(paths, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(reg, "STRATEGIES_DIR", cfg / "strategies")
    monkeypatch.setattr(reg, "DEEP_STRATEGIES_DIR", cfg / "deep_strategies")
    reg.clear_cache()
    try:
        for _ in range(2):
            reg.migrate_checkout_strategies()
            assert (cfg / "strategies/value_investing.json").exists()
            assert (cfg / "deep_strategies/value_investing.json").exists()
            assert reg.get_strategy("local-trial").config_path.parent == settings.DATA_DIR / "custom_strategies"
            assert (settings.DATA_DIR / "custom_deep_strategies/local_trial.json").exists()
            assert not (cfg / "strategies/local_trial.json").exists()
    finally:
        reg.clear_cache()
