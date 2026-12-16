import os
from dotenv import load_dotenv
from pathlib import Path

from src.paths import app_home_dir, config_dir, default_data_dir, env_file

# Secrets and local settings live in .env (repo root in dev, user app home in packaged installs).
load_dotenv(dotenv_path=env_file())


class Config:
    # API Keys
    SEC_USER_AGENT = os.getenv("SEC_USER_AGENT", "investment_bot@example.com")

    SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
    SEC_FACTS_URL = "https://www.sec.gov/Archives/edgar/daily-index/xbrl/companyfacts.zip"

    # Data & Config directories
    FEDERALES_ROOT = app_home_dir()
    CONFIG_DIR = config_dir()
    DATA_DIR = default_data_dir()
    SEC_DIR = Path(os.getenv("SEC_EDGAR_DIR", str(DATA_DIR / "sec_edgar")))
    # FEDERALES_FACTS_ZIP: an archived companyfacts.zip, to reproduce a past run exactly
    FACTS_ZIP_PATH = Path(os.getenv("FEDERALES_FACTS_ZIP", str(SEC_DIR / "companyfacts.zip")))
    # Recomputable per-company results (safe to delete)
    CACHE_DIR = Path(os.getenv("FEDERALES_CACHE_DIR", str(DATA_DIR / "cache")))


settings = Config()
