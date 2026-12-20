# Frequently Asked Questions (FAQ)

### Do I need to know Python to install or use Honey Money?
No. On Windows just double-click `instalar.bat` (or run `./install.sh` on macOS/Linux). The 1-click installer uses `uv` to set up an isolated Python 3.12 runtime automatically and gives you the `honey_money` command right away.

### Can I try the app without downloading SEC data or adding API keys?
Yes. Run `honey_money demo --lang en` (or `honey_money demo` for Spanish). It opens a temporary local database populated with four 100% fictional companies (`ALDR`, `VLTR`, `KSTR`, `BORL`) in seconds, completely offline.

### Do I need a paid LLM API key?
No. Honey Money never uses paid API keys. You can run 100% in **Mechanical mode** (pure Python) or connect the CLI assistant from a subscription you already pay for (**Codex**, **Antigravity**, or **Claude Code**).

### Can I create my own fundamental strategies without editing code?
Yes. Open **Explore → Strategy Lab (`/lab`)** to clone an existing strategy or create one from scratch using 155+ SEC accounting and market metrics, auto-calibrate `P10 → P98` scoring curves, preview today's matching companies, backtest on 2012–2026 historical data, and activate it across the whole app in one click.

### Are the 2012–2026 historical returns guaranteed?
No. The built-in strategies (`v1.3.0`) were refined using the 2012–2026 study, so those historical curves reflect **in-sample calibration** and carry inherent overfitting risk. Always inspect the sensitivity and delisted stress tests, and rely on forward-only live cohorts in **Engine Track Record** (`/track-record`) for true out-of-sample evaluation.

### How do I switch between English and Spanish?
Click the **EN / ES** button in the top bar at any time, change it in **Settings**, or pass `--lang en` / `--lang es` to `honey_money ui` or `honey_money demo`. Existing AI reports generated earlier remain in the language in which they were written; new reports follow your active language.

### Can I export my portfolio transactions?
Yes. Under **Portfolio**, click **Export CSV** to download all your buys, sells, dividends, withholdings, and commissions in either **Excel** format or **Portfolio Performance** format.

In Portfolio Performance, import trades as **Portfolio Transactions** and dividends as **Account Transactions**, filtering the rows by type for each import. For a USD security and an EUR account, the exchange rate in this CSV is EUR per USD. Check the currency, fees and withholding in the preview before saving. Excel retains the original USD per EUR quote.

### Does the local cache grow forever on my hard drive?
No. Automatic weekly maintenance checks the downloadable disk caches and prunes the oldest cached files whenever they exceed your configured limit (default `2,500 MB`), always protecting Portfolio/Watchlist companies. Your SQLite database (`federales.db`), `companyfacts.zip`, custom strategies, backups, and the inputs an offline FAST needs to repeat a cutoff (report XBRL, 10-K statements and split history) are never touched.

### Where is my data stored? Is anything uploaded to the cloud?
Honey Money keeps your database and files on your computer. It contacts market and filing data providers. If you enable AI, your subscription assistant also receives prompts and supporting evidence. See [Data, Privacy & Freshness](data-and-privacy.md) for what the backup includes.
