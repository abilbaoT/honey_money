<p align="center">
  <img src="docs/images/logo-full.png" width="160" height="160" alt="Honey Money" />
</p>

<h1 align="center">Honey Money</h1>

<p align="center">
  <a href="README.md">Español</a> · <strong>English</strong> ·
  <a href="https://abilbaot.github.io/honey_money/">Guía web (ES)</a> ·
  <a href="https://abilbaot.github.io/honey_money/en/">User Guide (EN)</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.12%2B%20(tested%20on%203.14)-166534?style=flat-square" alt="Python 3.12+" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-a66a0f?style=flat-square" alt="MIT License" /></a>
  <a href="https://github.com/abilbaoT/honey_money/actions/workflows/tests.yml"><img src="https://github.com/abilbaoT/honey_money/actions/workflows/tests.yml/badge.svg" alt="Tests CI" /></a>
  <a href="https://abilbaot.github.io/honey_money/en/"><img src="https://img.shields.io/badge/Docs-GitHub%20Pages-166534?style=flat-square" alt="GitHub Pages" /></a>
</p>

**Local, free, bilingual (EN / ES) web application to design, backtest, and run your own fundamental equity strategies on U.S. public companies using official SEC filings.**

Start with `honey_money demo --lang en` after installation. Try a rule on four fictional companies, then see how the results change. The demo runs offline without keys. For real research, Honey Money stores your portfolio in SQLite on your computer and fetches filings and market data from external providers.

---

## 15-Second Tour (Demo Mode)

![Interactive demo of Honey Money](docs/images/demo.gif)

| Home Dashboard | Strategy Lab (`/lab`) |
|---|---|
| ![Honey Money dashboard in demo mode](docs/images/demo_portada.png) | ![Strategy Lab in demo mode](docs/images/demo_lab.png) |

| Portfolio & Capital Allocation | 360° Company View · DEEP Valuation & Scenarios |
|---|---|
| ![Portfolio and capital allocation in demo mode](docs/images/demo_cartera.png) | ![360 company view with DEEP valuation in demo mode](docs/images/demo_vista360_deep.png) |

*(All screenshots and the GIF are generated from `honey_money demo` using four 100% fictional companies: `ALDR`, `VLTR`, `KSTR`, and `BORL`.)*

---

## Why Honey Money

- **Design a strategy in the [Strategy Lab](docs/en/strategy-lab.md).** Clone Value Investing, Compounders or Small Caps, or start from scratch. Choose from 155 accounting and market metrics, exclude sectors, fit scoring curves to percentiles P10–P98 and inspect which companies pass today. Activate the draft when you're ready.
- **Test one change at a time.** Compare an untouched clone with your draft. The 2012–2026 weekly study includes trading costs and separate delisting stress tests. The universe is reconstructed, survivorship bias remains, and the same period informed the rules. Engine Track Record preserves original forecasts for later review.
- **Inspect the evidence.** Python computes FAST scores, growth, cash flow margins, valuation scenarios and portfolio returns. An optional assistant reads filings and proposes assumptions. Open the sources in the 360° view. A report can withhold the valuation ceiling when the business cash flow cannot be isolated.
- **Choose how to work.** Mechanical mode runs without an LLM. If enabled, Codex, Antigravity or Claude Code receives prompts and evidence through its installed client. Access depends on your account. Switch between English and Spanish at any time. Saved narrative stays in its original language.
- **Keep your work.** Export portfolio transactions to CSV for Excel or Portfolio Performance. The portable ZIP in Settings includes the database, custom strategies and profiles. Keep it private.

---

## End-to-End Workflow

```text
Strategy Lab (/lab, design and historical simulation)
  └──► Macro (market regime & allocation bands)
         └──► FAST (accounting screening + Quality & Valuation score across U.S. equities)
                └──► DEEP (10 questions, 3-path growth, FCF−SBC margin, and deterministic DCF)
                       └──► Technical (entry tranches with expiry and strategy-specific exit rules)
                              └──► Watchlist / Portfolio (CSV export) / Journal / SEC & Insider alerts
```

---

## Quick Start

### Option A — Automatic installer (recommended)

Uses **`uv`** to install `honey_money` cleanly in an isolated Python 3.12 environment (no manual venv setup):

- **Windows:** download the repository and double-click [`instalar.bat`](instalar.bat).
- **macOS / Linux:** open the repository directory and run [`bash install.sh`](install.sh).

### Option B — Manual Python Setup (`Python >= 3.12`, tested on `3.14`)

```bash
git clone https://github.com/abilbaoT/honey_money.git
cd honey_money
python -m venv .venv
source .venv/bin/activate       # macOS/Linux (Windows: .venv\Scripts\activate)
pip install -r requirements.txt
pip install -e . --no-deps
```

### 1. Try the 30-second Demo (no network, no API keys)

```bash
honey_money demo --lang en      # English
honey_money demo                # Español
```

This creates a temporary SQLite database with **four fictional companies** (`ALDR`, `VLTR`, `KSTR`, and `BORL`), opens your browser at `http://127.0.0.1:8000` with a **DEMO MODE** banner, and lets you explore every screen right away. Your real database is never touched and the temporary folder is cleaned up when you exit.

### 2. Run on Real U.S. Market Data

1. Copy `.env.example` to `.env` and set `SEC_USER_AGENT` with your name and email (free identifier required by the SEC; no account or password needed). With option B the file goes in the repository folder; with option A, in `%LOCALAPPDATA%\HoneyMoney\.env` (Windows), `~/Library/Application Support/HoneyMoney/.env` (macOS) or `~/.local/share/honey-money/.env` (Linux):
   ```dotenv
   SEC_USER_AGENT=Your Name your-email@example.com
   ```

   Replace the example with your own details. The application rejects the placeholder before contacting the SEC.
2. Run your first FAST screen (the initial `companyfacts.zip` download takes a few minutes; subsequent runs are incremental):
   ```bash
   honey_money run --strategy value-investing
   ```
3. Launch the local web app:
   ```bash
   honey_money ui --lang en
   ```
   Under **Settings**, pick your language (`EN` / `ES`), choose **Mechanical mode (no LLM)** or your subscription assistant (**Codex**, **Antigravity**, or **Claude Code**), and under **Portfolio**, export your transactions to CSV (Excel or Portfolio Performance format).

---

## External Data Sources & Free Keys

Mechanical mode requires no paid API. Keep optional provider keys in `.env`, which Git ignores.

| Service / integration | Requirement | Purpose | If unconfigured |
|---|---|---|---|
| **Demo Mode** (`honey_money demo`) | **None** (offline) | Explore the entire app in EN or ES with 4 fictional companies | — |
| **Yahoo Finance** & **FRED** | **No key** | Historical prices, EUR/USD, dividends/splits, nominal GDP, Macro | Works out of the box |
| **SEC EDGAR** | `SEC_USER_AGENT` *(free, no signup)* | XBRL fundamentals (`companyfacts`), 10-K, 10-Q, 8-K, Form 4, 13D/G | Required for `fetch`, `run`, `deep`, and live monitoring |
| **Finnhub** | `FINNHUB_API_KEY` *(optional free tier)* | Company context headlines and confirmed earnings dates | Headlines skipped; earnings dates estimated via Yahoo / SEC |
| **Twelve Data** | `TWELVE_DATA_API_KEY` *(optional free tier)* | Daily OHLCV history for Technical analysis | Automatic fallback to Yahoo Finance |
| **Massive** *(formerly Polygon.io)* | `MASSIVE_API_KEY` *(optional free tier)* | Single-request daily U.S. market close snapshot | Automatic fallback to incremental Yahoo Finance cache |
| **Mechanical Mode (no LLM)** | **None** (toggle in Settings) | Calibrated base-rate DEEP scenarios & numeric tracking in Python | Labeled "low reliability"; no qualitative filing review |
| **Subscription LLM Assistant** | **Codex**, **Antigravity**, or **Claude Code** | SEC filing review, thesis/antithesis, and EN/ES reports | Mechanical mode remains available |

---

## User Guide & Web Documentation

Read the full documentation on **[GitHub Pages (English)](https://abilbaot.github.io/honey_money/en/)** or **[GitHub Pages (Español)](https://abilbaot.github.io/honey_money/)**, or jump straight into a chapter:

- **[Strategy Lab & Custom Strategies](docs/en/strategy-lab.md)** — design, calibrate, and validate your own fundamental strategies in `/lab` and `src/study/`.
- **[The Three Strategies & Historical Calibration](docs/en/strategies.md)** — *Value Investing*, *Compounders*, and *Small Caps*, exit policies, and full disclosure of the 2012–2026 study.
- **[Screen-by-Screen Guide](docs/en/screens.md)** — every view in the app, including the 360° Scenarios tab and CSV export.
- **[FAQ](docs/en/faq.md)** — installation, mechanical mode, languages, automatic cache pruning, and privacy.
- **[Project scope and roadmap](docs/en/roadmap.md)** — what works today, known limits and future work.

---

## Tests & Repository Layout

```bash
pytest -m "not local_data"
```

```text
src/
  cli.py          Single CLI `honey_money` (ui, demo, run, deep, macro, technical, update, study, lab...)
  i18n.py         EN/ES catalogs, locale formatting, and bilingual prompt loader
  contracts.py    Language-neutral canonical internal codes
  paths.py        Clean separation between packaged config (`config/`) and user data
  demo.py         Bilingual Demo Mode generator in temporary SQLite
  db.py           SQLite schema and local migrations (`data/federales.db`)
  fetch/          SEC EDGAR, price history, splits, and XBRL supplement fetchers
  financials/     Unified XBRL extraction and shared metric catalog
  screening/      Preliminary hygiene and economic mandate filters
  scoring/        Dynamic FAST scoring (quality, valuation, selection, and 10-K cross-check)
  deep/           DEEP analysis, calibrated growth/margin models, Python DCF, and LLM queue
  macro/          Market regime and allocation bands
  technical/      Technical profile, entry plans with expiry and strategy-specific exits
  portfolio/      Portfolio, Watchlist, TWR/IRR, Journal, CSV export, and New Money assistant
  monitoring/     SEC/Insider triggers, headlines, Calendar, and automatic cache pruning
  study/          Historical simulations and stress tests, Engine Track Record, and Lab (`/lab`)
  ui/             Local web app (FastAPI + Jinja2 + HTMX + Tabler + ECharts)
config/           FAST/DEEP strategies, EN/ES prompts, i18n catalogs, and economic parameters
docs/             Bilingual user guides (ES & EN), screenshots, and assets
tests/            Behavior test suite (500+ tests)
```

---

## Important Disclaimer

> **Honey Money is neither a broker nor financial advice.**
> The software transparently applies the user's configured rules, shows which companies meet those strategy criteria, and estimates value ranges from explicit assumptions that may not materialize. Historical backtest figures reflect in-sample calibration and do not guarantee future performance. Every investment decision is solely yours and carries risk of capital loss.
