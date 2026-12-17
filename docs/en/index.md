# Welcome to Honey Money

**Honey Money** is a free, local, bilingual (EN / ES) web application to **design, validate, and run your own fundamental U.S. equity strategies** using official SEC filings—estimate transparent value ranges, plan disciplined tranche entries, and monitor your portfolio without spreadsheets or paid APIs.

![Interactive demo of Honey Money](images/demo.gif)

---

## What you can do with Honey Money

1. **Design and test your own strategies (`/lab`):** build custom screening and scoring strategies from 155+ accounting and market metrics, auto-calibrate score curves (`P10 → P98`), preview live U.S. candidates, run a **survivorship-bias-free 2012–2026 weekly backtest**, and activate them across the whole app without writing Python.
2. **Start from three calibrated reference strategies:** *Value Investing*, *Compounders*, and *Small Caps* give you a ready-to-use benchmark—with full transparency on their 2012–2026 in-sample calibration and forward out-of-sample tracking in **Engine Track Record**.
3. **Go deep with numbers in Python and judgment in the LLM:** every calculation (SEC extraction, FAST scores, 3-path growth, `FCF − SBC` margin, deterministic DCF, technical levels, TWR/IRR) is reproducible Python. Optionally connect your existing **Codex**, **Antigravity**, or **Claude Code** subscription for filing review—or run 100% in **Mechanical mode** with zero LLM calls.
4. **Stay disciplined after entry:** 2-tranche entry plans with expiry, 2-step technical exits, automated SEC/Insider triggers, CSV portfolio export (Excel & Portfolio Performance), and automatic disk cache pruning.

---

## Start in 30 seconds (no API keys, no network)

- **1-click install:** double-click `instalar.bat` on Windows or run `./install.sh` on macOS/Linux (uses `uv` to manage an isolated Python 3.12 runtime automatically).
- **Try Demo Mode immediately:**
  ```bash
  honey_money demo --lang en
  ```
  Opens `http://127.0.0.1:8000` with four fictional companies (`ALDR`, `VLTR`, `KSTR`, `BORL`) in a temporary SQLite database.

---

## Where to go next

- **[Company Journey](journey.md)** — the 7-stage funnel from Macro to disciplined exit.
- **[The Three Strategies](strategies.md)** — *Value Investing*, *Compounders*, *Small Caps*, exit rules, and 2012–2026 calibration disclosure.
- **[Strategy Lab & Custom Strategies](strategy-lab.md)** — how to create, calibrate, backtest, and activate your own strategies in `/lab`.
- **[LLM Assistant vs Mechanical Mode](llm-and-mechanical.md)** — subscription assistant setup and pure-Python mode.
- **[Data, Privacy & Freshness](data-and-privacy.md)** — free data sources, local SQLite backups, automatic cache pruning, and objective review triggers.
- **[Recommended Routines](routines.md)** — a 10-minute weekend workflow and a crash-week checklist.
- **[Screen-by-Screen Guide](screens.md)** — complete map of every screen in the app.
- **[Glossary & Limitations](glossary.md)** and **[FAQ](faq.md)**.

!!! note "Disclaimer"
    Honey Money is neither a broker nor financial advice. It applies your configured rules transparently, reports which companies meet those strategy criteria, and estimates value ranges from explicit assumptions that may not hold.
