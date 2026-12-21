"""Local database (SQLite, standard library): one file, data/federales.db, outside git.

Holds what DEEP produces and what later phases follow: companies by CIK, FAST runs with their
provenance, the DEEP selection, documents (index only; texts stay in data/cache), LLM readings and
their facts, signals, theses, scenarios with their assumptions and year-by-year projection, the
measurable rules (invalidation and scenario signposts) with the history of every check, guidance and
base rates. Everything that depends on a date stores that date. A finished analysis is never rewritten:
a change of documents, configuration or cutoff creates a new one (`analysis.inputs_key`); the latest
finished one is the current one.

Schema changes are MIGRATIONS: an ordered list of SQL scripts. `PRAGMA user_version` counts those
applied and `connect` applies the rest, each in one transaction. An applied migration is never edited;
a change is a new one at the end. No migration deletes `llm_call` or `reading`, the only data that
costs tokens to rebuild.
"""
import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

from src.screening.config.settings import settings

SCHEMA = """
-- 1: the first DEEP schema (databases created before migrations already have it)
CREATE TABLE IF NOT EXISTS company (
    cik TEXT PRIMARY KEY, ticker TEXT, name TEXT, sic TEXT, industry TEXT
);
CREATE TABLE IF NOT EXISTS fast_run (
    id INTEGER PRIMARY KEY, run_dir TEXT UNIQUE, strategy_id TEXT, strategy_version TEXT,
    data_cutoff TEXT, code_commit TEXT, companyfacts_modified TEXT, imported_at TEXT
);
CREATE TABLE IF NOT EXISTS deep_selection (
    fast_run_id INTEGER REFERENCES fast_run(id), cik TEXT REFERENCES company(cik),
    rank INTEGER, quality REAL, valuation REAL, combined REAL, reason TEXT,
    PRIMARY KEY (fast_run_id, cik)
);
CREATE TABLE IF NOT EXISTS document (
    id TEXT PRIMARY KEY,                -- accession:section
    cik TEXT, form TEXT, accession TEXT, section TEXT, items TEXT,
    filed_at TEXT, period_end TEXT, url TEXT, text_path TEXT, text_sha256 TEXT, tokens INTEGER,
    prior_id TEXT, changed_share REAL
);
CREATE TABLE IF NOT EXISTS llm_call (
    key TEXT PRIMARY KEY,               -- sha256 of stage + prompt: the same prompt is never asked twice
    stage TEXT, backend TEXT, provider TEXT, model TEXT, tokens_in INTEGER, tokens_out INTEGER,
    seconds REAL, created_at TEXT, response TEXT
);
CREATE TABLE IF NOT EXISTS reading (
    document_id TEXT, questionnaire_version TEXT, chunk INTEGER, llm_key TEXT,
    status TEXT, created_at TEXT,
    PRIMARY KEY (document_id, questionnaire_version, chunk)
);
CREATE TABLE IF NOT EXISTS fact (
    id INTEGER PRIMARY KEY, document_id TEXT, questionnaire_version TEXT, chunk INTEGER,
    topic TEXT, type TEXT, statement TEXT, quote TEXT, verified INTEGER
);
CREATE TABLE IF NOT EXISTS analysis (
    id INTEGER PRIMARY KEY, cik TEXT, fast_run_id INTEGER, cutoff TEXT, stage TEXT,
    deep_config_version TEXT, code_commit TEXT, price REAL, created_at TEXT, updated_at TEXT,
    UNIQUE (cik, fast_run_id)
);
CREATE TABLE IF NOT EXISTS signal (
    analysis_id INTEGER, name TEXT, value REAL, as_of TEXT, detail TEXT, color TEXT,
    PRIMARY KEY (analysis_id, name)
);
CREATE TABLE IF NOT EXISTS argument (
    analysis_id INTEGER, kind TEXT, llm_key TEXT, content TEXT, valid INTEGER, errors TEXT,
    PRIMARY KEY (analysis_id, kind)
);
CREATE TABLE IF NOT EXISTS scenario (
    analysis_id INTEGER, name TEXT, probability REAL, probability_basis TEXT,
    value_low REAL, value_mid REAL, value_high REAL,
    PRIMARY KEY (analysis_id, name)
);
CREATE TABLE IF NOT EXISTS assumption (
    analysis_id INTEGER, scenario TEXT, variable TEXT, year_from INTEGER, year_to INTEGER,
    value REAL, rationale TEXT, evidence TEXT,
    PRIMARY KEY (analysis_id, scenario, variable)
);
CREATE TABLE IF NOT EXISTS text_change (
    accession TEXT, section TEXT, cik TEXT, filed_at TEXT, prior_accession TEXT,
    changed_share REAL, paragraphs INTEGER,      -- 10-K text change against the 10-K of the year before
    PRIMARY KEY (accession, section)
);
CREATE TABLE IF NOT EXISTS invalidation (
    id INTEGER PRIMARY KEY, analysis_id INTEGER, cik TEXT, metric TEXT, operator TEXT,
    threshold REAL, periods INTEGER, description TEXT, created_at TEXT,
    status TEXT, last_checked TEXT, last_values TEXT
);
"""


SCHEMA_2 = """
-- 2: one analysis per set of inputs (a finished one is never rewritten); measurable rules of any kind
--    with the history of every check; guidance read from earnings releases; the year-by-year
--    projection of every scenario; base rates of the universe; implied annual return per scenario.
CREATE TABLE analysis_new (
    id INTEGER PRIMARY KEY, cik TEXT, fast_run_id INTEGER, cutoff TEXT, stage TEXT,
    deep_config_version TEXT, inputs_key TEXT, code_commit TEXT, price REAL, created_at TEXT, updated_at TEXT,
    UNIQUE (cik, fast_run_id, inputs_key)
);
INSERT INTO analysis_new (id, cik, fast_run_id, cutoff, stage, deep_config_version, code_commit, price, created_at, updated_at)
    SELECT id, cik, fast_run_id, cutoff, stage, deep_config_version, code_commit, price, created_at, updated_at FROM analysis;
DROP TABLE analysis;
ALTER TABLE analysis_new RENAME TO analysis;
CREATE TABLE rule (
    id INTEGER PRIMARY KEY, analysis_id INTEGER, cik TEXT,
    kind TEXT,                          -- invalidation | bear | base | bull (signpost of a scenario)
    metric TEXT, operator TEXT, threshold REAL, periods INTEGER, description TEXT, created_at TEXT
);
CREATE TABLE rule_check (
    rule_id INTEGER, checked_at TEXT, cutoff TEXT, status TEXT, last_values TEXT,
    PRIMARY KEY (rule_id, checked_at)
);
INSERT INTO rule (id, analysis_id, cik, kind, metric, operator, threshold, periods, description, created_at)
    SELECT id, analysis_id, cik, 'invalidation', metric, operator, threshold, periods, description, created_at FROM invalidation;
INSERT INTO rule_check (rule_id, checked_at, cutoff, status, last_values)
    SELECT id, COALESCE(last_checked, created_at), created_at, status, last_values FROM invalidation WHERE status IS NOT NULL;
DROP TABLE invalidation;
CREATE TABLE datum (                -- structured data of a reading (guidance, adjusted EPS, one-offs, dates...)
    id INTEGER PRIMARY KEY, document_id TEXT, questionnaire_version TEXT, chunk INTEGER,
    kind TEXT, fields TEXT, quote TEXT, verified INTEGER
);
CREATE TABLE projection (
    analysis_id INTEGER, scenario TEXT, year INTEGER, period_end TEXT, growth REAL, revenue REAL,
    fcf_margin REAL, cash_flow REAL, net_margin REAL, net_income REAL, shares REAL, eps REAL,
    PRIMARY KEY (analysis_id, scenario, year)
);
CREATE TABLE base_rate (
    cutoff TEXT, name TEXT, bucket TEXT, n INTEGER, content TEXT,    -- content: JSON with the distribution
    PRIMARY KEY (cutoff, name, bucket)
);
ALTER TABLE scenario ADD COLUMN implied_return REAL;
"""

SCHEMA_3 = """
-- 3: what Python computes for an analysis beyond the scenario rows (sensitivity, coherence of the DCF,
--    balance in the bear case, implied returns, guidance checks, base rates used, dates), as JSON.
CREATE TABLE result (
    analysis_id INTEGER, name TEXT, content TEXT,
    PRIMARY KEY (analysis_id, name)
);
"""

SCHEMA_4 = """
-- 4: the text of the page, written by the model with markers ({S:...}, {R:...}, {F<n>}) and filled by
--    Python: the summary, the diagnosis of the slowdown and one text per question (part q1..q10).
CREATE TABLE narrative (
    analysis_id INTEGER, part TEXT, template TEXT, text TEXT, tone TEXT, llm_key TEXT, valid INTEGER,
    PRIMARY KEY (analysis_id, part)
);
"""

SCHEMA_5 = """
-- 5: Round 6 — confirmation milestones with deadline/source/rationale/evidence on `rule`, and the
--    `review` log of every `federales deep check` (thesis state, exit alert level, expected vs actual path).
ALTER TABLE rule ADD COLUMN deadline TEXT;
ALTER TABLE rule ADD COLUMN source TEXT;
ALTER TABLE rule ADD COLUMN rationale TEXT;
ALTER TABLE rule ADD COLUMN evidence TEXT;
CREATE TABLE review (
    id INTEGER PRIMARY KEY,
    analysis_id INTEGER REFERENCES analysis(id),
    cik TEXT,
    reviewed_at TEXT,
    cutoff TEXT,
    reason TEXT,
    thesis_state TEXT,
    alert_level INTEGER,
    alert_label TEXT,
    alert_cause TEXT,
    price REAL,
    price_as_of TEXT,
    implied_return REAL,
    path_closest TEXT,
    path_detail TEXT,
    template TEXT,
    text TEXT,
    llm_key TEXT
);
"""

SCHEMA_6 = """
-- 6: Phase 2 — technical profile and valuation-constrained position plans (`federales technical`).
CREATE TABLE IF NOT EXISTS technical_plan (
    id INTEGER PRIMARY KEY,
    cik TEXT,
    ticker TEXT,
    analysis_id INTEGER REFERENCES analysis(id),
    cutoff TEXT,
    config_version TEXT,
    price REAL,
    max_acceptable_price REAL,
    plan_status TEXT,
    regime TEXT,
    extension TEXT,
    technical_reliability TEXT,
    allow_average_down INTEGER,
    allow_pyramiding INTEGER,
    thesis_state TEXT,
    alert_level INTEGER,
    macro_review_watchlist INTEGER,
    profile_json TEXT,
    plan_json TEXT,
    explain_json TEXT,
    created_at TEXT,
    UNIQUE (cik, cutoff)
);
"""

SCHEMA_7 = """
-- 7: Phase 1.5 — maintenance of the data extraction (`federales health`, src/financials/health.py).
DROP TABLE IF EXISTS data_quality_case;          -- ad-hoc versions of the same tables during the phase
DROP TABLE IF EXISTS data_quality_run;
CREATE TABLE data_quality_run (                  -- one row per screened run: kept, it is small
    run_dir TEXT PRIMARY KEY,
    strategy_id TEXT,
    cutoff TEXT,
    measured TEXT,          -- JSON list of the CIKs measured (passed or failed the mandate)
    missing TEXT,           -- JSON list of the CIKs left out for missing data
    categories TEXT,        -- JSON {category: companies}
    review TEXT,            -- '' | skipped: <why> | waiting | done
    recorded_at TEXT
);
CREATE TABLE data_quality_case (                 -- the missing data of each company: deleted once reviewed
    id INTEGER PRIMARY KEY,
    run_dir TEXT,
    strategy_id TEXT,
    cutoff TEXT,
    cik TEXT,
    ticker TEXT,
    metric TEXT,
    status TEXT,
    category TEXT,
    note TEXT,
    UNIQUE (run_dir, cik, metric)
);
CREATE TABLE data_quality_proposal (             -- what the LLM review proposes; the user accepts or rejects it
    id INTEGER PRIMARY KEY,
    run_dir TEXT,
    strategy_id TEXT,
    cutoff TEXT,
    ticker TEXT,
    cik TEXT,
    category TEXT,
    cause TEXT,
    type TEXT,              -- add_tag | custom_pattern | imputation | leave_out
    concept TEXT,
    tag TEXT,
    how TEXT,
    status TEXT,            -- pending | accepted | rejected
    created_at TEXT,
    decided_at TEXT,
    UNIQUE (cik, type, concept, tag)
);
"""

SCHEMA_8 = """
-- 8: Phase 3 — multi-strategy technical plans, manual FAST->DEEP requests, Watchlist, Portfolio,
--    corporate splits, dividends and day-1 periodic snapshots (archive, never delete).
CREATE TABLE technical_plan_new (
    id INTEGER PRIMARY KEY,
    cik TEXT,
    strategy_id TEXT NOT NULL DEFAULT '',
    ticker TEXT,
    analysis_id INTEGER REFERENCES analysis(id),
    cutoff TEXT,
    config_version TEXT,
    price REAL,
    max_acceptable_price REAL,
    plan_status TEXT,
    regime TEXT,
    extension TEXT,
    technical_reliability TEXT,
    allow_average_down INTEGER,
    allow_pyramiding INTEGER,
    thesis_state TEXT,
    alert_level INTEGER,
    macro_review_watchlist INTEGER,
    profile_json TEXT,
    plan_json TEXT,
    explain_json TEXT,
    created_at TEXT,
    UNIQUE (cik, strategy_id, cutoff)
);
INSERT INTO technical_plan_new (
    id, cik, strategy_id, ticker, analysis_id, cutoff, config_version, price, max_acceptable_price,
    plan_status, regime, extension, technical_reliability, allow_average_down, allow_pyramiding,
    thesis_state, alert_level, macro_review_watchlist, profile_json, plan_json, explain_json, created_at
)
SELECT
    tp.id, tp.cik, COALESCE(f.strategy_id, ''), tp.ticker, tp.analysis_id, tp.cutoff, tp.config_version,
    tp.price, tp.max_acceptable_price, tp.plan_status, tp.regime, tp.extension, tp.technical_reliability,
    tp.allow_average_down, tp.allow_pyramiding, tp.thesis_state, tp.alert_level, tp.macro_review_watchlist,
    tp.profile_json, tp.plan_json, tp.explain_json, tp.created_at
FROM technical_plan tp
LEFT JOIN analysis a ON a.id = tp.analysis_id
LEFT JOIN fast_run f ON f.id = a.fast_run_id;
DROP TABLE technical_plan;
ALTER TABLE technical_plan_new RENAME TO technical_plan;

CREATE TABLE IF NOT EXISTS deep_manual_request (
    id INTEGER PRIMARY KEY,
    run_dir TEXT NOT NULL,
    strategy_id TEXT NOT NULL,
    cik TEXT NOT NULL,
    ticker TEXT NOT NULL,
    combined REAL,
    ten_k_status TEXT,
    source TEXT NOT NULL DEFAULT 'manual',
    requested_at TEXT NOT NULL,
    UNIQUE (run_dir, cik)
);

CREATE TABLE IF NOT EXISTS watchlist_item (
    id INTEGER PRIMARY KEY,
    cik TEXT NOT NULL,
    ticker TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    strategy_id TEXT NOT NULL,
    sic TEXT NOT NULL DEFAULT '',
    industry_ff12 TEXT NOT NULL DEFAULT '',
    industry_ff48 TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    target_price REAL,
    notes TEXT NOT NULL DEFAULT '',
    added_at TEXT NOT NULL,
    archived_at TEXT,
    archive_reason TEXT NOT NULL DEFAULT '',
    UNIQUE (cik, strategy_id)
);

CREATE TABLE IF NOT EXISTS portfolio_position (
    id INTEGER PRIMARY KEY,
    cik TEXT NOT NULL,
    ticker TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    strategy_id TEXT NOT NULL,
    sic TEXT NOT NULL DEFAULT '',
    industry_ff12 TEXT NOT NULL DEFAULT '',
    industry_ff48 TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    close_reason TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_portfolio_position_cik_status ON portfolio_position (cik, status);

CREATE TABLE IF NOT EXISTS portfolio_trade (
    id INTEGER PRIMARY KEY,
    position_id INTEGER NOT NULL REFERENCES portfolio_position(id),
    cik TEXT NOT NULL,
    ticker TEXT NOT NULL,
    trade_type TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    shares REAL NOT NULL,
    price_usd REAL NOT NULL,
    fx_eurusd REAL NOT NULL,
    commission_usd REAL NOT NULL DEFAULT 0.0,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    voided_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_portfolio_trade_pos ON portfolio_trade (position_id, trade_date);

CREATE TABLE IF NOT EXISTS corporate_split (
    id INTEGER PRIMARY KEY,
    cik TEXT NOT NULL,
    ticker TEXT NOT NULL,
    split_date TEXT NOT NULL,
    ratio REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'yahoo',
    created_at TEXT NOT NULL,
    UNIQUE (cik, split_date)
);

CREATE TABLE IF NOT EXISTS portfolio_dividend (
    id INTEGER PRIMARY KEY,
    position_id INTEGER NOT NULL REFERENCES portfolio_position(id),
    cik TEXT NOT NULL,
    ticker TEXT NOT NULL,
    ex_date TEXT NOT NULL,
    pay_date TEXT,
    shares_at_ex REAL NOT NULL,
    amount_per_share_usd REAL NOT NULL,
    gross_usd REAL NOT NULL,
    withholding_rate REAL NOT NULL DEFAULT 0.15,
    withholding_usd REAL NOT NULL DEFAULT 0.0,
    net_usd REAL NOT NULL,
    fx_eurusd REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'proposed',
    source TEXT NOT NULL DEFAULT 'yahoo',
    created_at TEXT NOT NULL,
    decided_at TEXT,
    UNIQUE (position_id, ex_date, source)
);
CREATE INDEX IF NOT EXISTS idx_portfolio_div_pos ON portfolio_dividend (position_id, status);

CREATE TABLE IF NOT EXISTS tracking_snapshot (
    as_of TEXT NOT NULL,
    cik TEXT NOT NULL,
    strategy_id TEXT NOT NULL,
    context TEXT NOT NULL,
    ticker TEXT NOT NULL,
    price_usd REAL,
    fx_eurusd REAL,
    expected_return REAL,
    max_acceptable_price REAL,
    thesis_state TEXT,
    alert_level INTEGER,
    alert_label TEXT,
    tech_status TEXT,
    PRIMARY KEY (as_of, cik, strategy_id, context)
);

CREATE TABLE IF NOT EXISTS portfolio_snapshot (
    as_of TEXT PRIMARY KEY,
    total_value_usd REAL,
    total_value_eur REAL,
    cost_basis_usd REAL,
    cost_basis_eur REAL,
    dividends_net_usd REAL,
    dividends_net_eur REAL,
    twr_usd REAL,
    twr_eur REAL,
    spy_twr_usd REAL,
    spy_twr_eur REAL,
    mwr_usd REAL,
    mwr_eur REAL,
    weighted_expected_return REAL,
    deep_coverage_weight REAL,
    weighted_beta REAL,
    fx_eurusd REAL,
    positions_count INTEGER
);
"""

SCHEMA_9 = """
-- 9: Phase 4 — incremental SEC/Insiders/News sync watermarks, objective monitoring triggers &
--    context events, Finnhub context news, unified calendar and blind DEEP reconciliation diffs.
CREATE TABLE IF NOT EXISTS company_sync_state (
    cik TEXT PRIMARY KEY,
    ticker TEXT NOT NULL DEFAULT '',
    last_sec_filed_at TEXT,
    last_form4_filed_at TEXT,
    last_news_date TEXT,
    last_calendar_sync TEXT,
    last_updated_at TEXT
);

CREATE TABLE IF NOT EXISTS monitoring_event (
    id INTEGER PRIMARY KEY,
    cik TEXT NOT NULL,
    strategy_id TEXT NOT NULL DEFAULT '',
    ticker TEXT NOT NULL,
    event_type TEXT NOT NULL,
    severity TEXT NOT NULL,              -- trigger | context | positive
    source TEXT NOT NULL,                -- sec | insiders | deep_check | market | freshness
    event_date TEXT NOT NULL,
    detected_at TEXT NOT NULL,
    dedup_key TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    url TEXT NOT NULL DEFAULT '',
    recommends_deep INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'unread',  -- unread | read | resolved | dismissed
    resolved_by_analysis_id INTEGER REFERENCES analysis(id),
    decided_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_monitoring_event_status ON monitoring_event (status, recommends_deep, event_date);
CREATE INDEX IF NOT EXISTS idx_monitoring_event_cik ON monitoring_event (cik, strategy_id, event_date);

CREATE TABLE IF NOT EXISTS company_news (
    id INTEGER PRIMARY KEY,
    cik TEXT NOT NULL,
    ticker TEXT NOT NULL,
    published_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    headline TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    dedup_key TEXT NOT NULL UNIQUE,
    fetched_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_company_news_cik_date ON company_news (cik, published_at DESC);

CREATE TABLE IF NOT EXISTS calendar_event (
    id INTEGER PRIMARY KEY,
    cik TEXT NOT NULL,
    ticker TEXT NOT NULL,
    strategy_id TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL,            -- earnings | ex_dividend | dividend_pay | milestone
    event_date TEXT NOT NULL,
    time_hint TEXT NOT NULL DEFAULT '',  -- bmo | amc | dmh | ''
    status TEXT NOT NULL DEFAULT 'estimated',  -- confirmed | estimated
    source TEXT NOT NULL DEFAULT '',     -- finnhub | yahoo | sec_cadence | deep_rule | sec_datum
    title TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    dedup_key TEXT NOT NULL UNIQUE,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_calendar_event_date ON calendar_event (event_date, cik);

CREATE TABLE IF NOT EXISTS analysis_reconciliation (
    id INTEGER PRIMARY KEY,
    cik TEXT NOT NULL,
    strategy_id TEXT NOT NULL DEFAULT '',
    prev_analysis_id INTEGER NOT NULL REFERENCES analysis(id),
    new_analysis_id INTEGER NOT NULL REFERENCES analysis(id),
    cutoff TEXT NOT NULL,
    diff_json TEXT NOT NULL,
    llm_key TEXT,
    summary_json TEXT,
    status TEXT NOT NULL DEFAULT 'python_only',  -- python_only | waiting | done | invalid
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (prev_analysis_id, new_analysis_id)
);
CREATE INDEX IF NOT EXISTS idx_reconciliation_new ON analysis_reconciliation (new_analysis_id);

CREATE TABLE IF NOT EXISTS monitoring_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

SCHEMA_10 = """
-- 10: Phase 5 — automatic investment journal (frozen purchase snapshots, structured exit reasons,
--     dated personal notes) and optional user-defined target position weights per company.
ALTER TABLE portfolio_position ADD COLUMN target_weight REAL;
ALTER TABLE watchlist_item ADD COLUMN target_weight REAL;
ALTER TABLE portfolio_trade ADD COLUMN exit_reason TEXT NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS journal_trade_snapshot (
    id INTEGER PRIMARY KEY,
    trade_id INTEGER NOT NULL UNIQUE REFERENCES portfolio_trade(id),
    position_id INTEGER NOT NULL REFERENCES portfolio_position(id),
    cik TEXT NOT NULL,
    ticker TEXT NOT NULL,
    strategy_id TEXT NOT NULL DEFAULT '',
    trade_date TEXT NOT NULL,
    entry_price_usd REAL NOT NULL,
    fx_eurusd REAL NOT NULL,
    has_deep INTEGER NOT NULL DEFAULT 0,
    analysis_id INTEGER REFERENCES analysis(id),
    deep_cutoff TEXT,
    deep_config_version TEXT,
    strategy_version TEXT,
    thesis_headline TEXT NOT NULL DEFAULT '',
    weighted_value_usd REAL,
    bear_mid_usd REAL,
    base_low_usd REAL,
    base_mid_usd REAL,
    base_high_usd REAL,
    bull_mid_usd REAL,
    max_acceptable_price_usd REAL,
    expected_return_at_entry REAL,
    margin_of_safety_at_entry REAL,
    discount_rate REAL,
    risk_level TEXT NOT NULL DEFAULT '',
    strengths_summary TEXT NOT NULL DEFAULT '',
    thesis_state_at_entry TEXT NOT NULL DEFAULT '',
    alert_level_at_entry INTEGER,
    alert_label_at_entry TEXT NOT NULL DEFAULT '',
    milestones_json TEXT NOT NULL DEFAULT '[]',
    macro_context_line TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_journal_snap_cik ON journal_trade_snapshot (cik, strategy_id, trade_date);
CREATE INDEX IF NOT EXISTS idx_journal_snap_pos ON journal_trade_snapshot (position_id, trade_date);

CREATE TABLE IF NOT EXISTS journal_note (
    id INTEGER PRIMARY KEY,
    cik TEXT NOT NULL,
    ticker TEXT NOT NULL,
    strategy_id TEXT NOT NULL DEFAULT '',
    position_id INTEGER REFERENCES portfolio_position(id),
    note_date TEXT NOT NULL,
    tag TEXT NOT NULL DEFAULT 'reflexion',
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    archived_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_journal_note_cik ON journal_note (cik, note_date DESC);
"""

SCHEMA_11 = """
-- The calendar keeps results, dividends and DEEP milestones: dates quoted in filings (regulatory
-- deadlines and the like) are no longer shown.
DELETE FROM calendar_event WHERE event_type = 'sec_date';

-- The user's own choices from Ajustes (src/settings.py). config/ keeps the defaults; a key here
-- overrides one default for this installation only (outside git, so `git pull` never clashes).
-- The Macro alert has three levels (Vigilancia, Tensión, Pánico) instead of a yes/no flag.
ALTER TABLE technical_plan RENAME COLUMN macro_review_watchlist TO macro_alert_level;

CREATE TABLE user_setting (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,      -- JSON
    updated_at TEXT NOT NULL
);
"""

SCHEMA_12 = """
-- 12: Block D — explicit execution mode ('llm' | 'mechanical') on analysis, review and
--     technical_plan, direct strategy_id and facts_as_of on analysis for deterministic
--     prevalence (newer financial results always win; on the same results, LLM wins).
ALTER TABLE analysis ADD COLUMN mode TEXT NOT NULL DEFAULT 'llm' CHECK (mode IN ('llm', 'mechanical'));
ALTER TABLE analysis ADD COLUMN strategy_id TEXT NOT NULL DEFAULT '';
ALTER TABLE analysis ADD COLUMN facts_as_of TEXT;

UPDATE analysis SET mode = 'mechanical', stage = 'done' WHERE stage = 'basic';
UPDATE analysis
   SET strategy_id = COALESCE((SELECT f.strategy_id FROM fast_run f WHERE f.id = analysis.fast_run_id), '')
 WHERE strategy_id = '';
UPDATE analysis
   SET facts_as_of = COALESCE(
       (SELECT s.as_of FROM signal s WHERE s.analysis_id = analysis.id AND s.name = 'revenue_ttm' AND s.as_of IS NOT NULL AND s.as_of != ''),
       (SELECT MAX(d.period_end) FROM document d WHERE d.cik = analysis.cik AND d.form IN ('10-K', '10-Q') AND d.filed_at <= analysis.cutoff AND d.period_end IS NOT NULL AND d.period_end != ''),
       analysis.cutoff
   )
 WHERE facts_as_of IS NULL;

CREATE INDEX IF NOT EXISTS idx_analysis_current
    ON analysis (cik, strategy_id, stage, facts_as_of DESC, mode, cutoff DESC, id DESC);

ALTER TABLE review ADD COLUMN mode TEXT NOT NULL DEFAULT 'llm' CHECK (mode IN ('llm', 'mechanical'));
ALTER TABLE review ADD COLUMN needs_llm_review INTEGER NOT NULL DEFAULT 0 CHECK (needs_llm_review IN (0, 1));
UPDATE review
   SET mode = CASE
       WHEN llm_key IS NOT NULL THEN 'llm'
       WHEN text LIKE 'Revisión sin LLM:%' THEN 'mechanical'
       ELSE 'llm'
   END;

ALTER TABLE technical_plan ADD COLUMN analysis_mode TEXT NOT NULL DEFAULT 'llm' CHECK (analysis_mode IN ('llm', 'mechanical'));
UPDATE technical_plan
   SET analysis_mode = COALESCE((SELECT a.mode FROM analysis a WHERE a.id = technical_plan.analysis_id), 'llm');
"""

SCHEMA_13 = """
-- 13: Phase 6.5 Block C — database as single source of truth:
--     * Hard constraints: foreign keys, closed CHECK lists, one open portfolio position per CIK,
--       stage-order triggers (FAST -> DEEP -> Technical, DEEP -> Watchlist) and one running task
--       per scope_key.
--     * Central state table `company_strategy_state` keyed by (cik, strategy_id).
--     * DB tables for FAST runs/results (`fast_company_result`), Macro (`macro_snapshot`),
--       background tasks (`background_task`) and review run scope (`review_run`, `review_run_item`).

-- 1. Ensure `company` has `is_external` and contains every CIK referenced in existing tables.
ALTER TABLE company ADD COLUMN is_external INTEGER NOT NULL DEFAULT 0 CHECK (is_external IN (0, 1));

INSERT OR IGNORE INTO company (cik, ticker, name, sic, industry, is_external)
SELECT cik, COALESCE(NULLIF(ticker, ''), cik), COALESCE(NULLIF(name, ''), ticker, cik),
       COALESCE(sic, ''), COALESCE(industry_ff48, industry_ff12, ''),
       CASE WHEN UPPER(COALESCE(strategy_id, '')) IN ('EXTERNAL', 'UNASSIGNED', '') THEN 1 ELSE 0 END
FROM portfolio_position WHERE cik IS NOT NULL AND cik != '';

INSERT OR IGNORE INTO company (cik, ticker, name, sic, industry, is_external)
SELECT cik, COALESCE(NULLIF(ticker, ''), cik), COALESCE(NULLIF(name, ''), ticker, cik),
       COALESCE(sic, ''), COALESCE(industry_ff48, industry_ff12, ''), 0
FROM watchlist_item WHERE cik IS NOT NULL AND cik != '';

INSERT OR IGNORE INTO company (cik, ticker, name, sic, industry, is_external)
SELECT DISTINCT cik, cik, cik, '', '', 0 FROM analysis WHERE cik IS NOT NULL AND cik != '';

INSERT OR IGNORE INTO company (cik, ticker, name, sic, industry, is_external)
SELECT DISTINCT cik, COALESCE(NULLIF(ticker, ''), cik), COALESCE(NULLIF(ticker, ''), cik), '', '', 0
FROM technical_plan WHERE cik IS NOT NULL AND cik != '';

INSERT OR IGNORE INTO company (cik, ticker, name, sic, industry, is_external)
SELECT DISTINCT cik, COALESCE(NULLIF(ticker, ''), cik), COALESCE(NULLIF(ticker, ''), cik), '', '', 0
FROM monitoring_event WHERE cik IS NOT NULL AND cik != '';

INSERT OR IGNORE INTO company (cik, ticker, name, sic, industry, is_external)
SELECT DISTINCT cik, cik, cik, '', '', 0
FROM analysis_reconciliation WHERE cik IS NOT NULL AND cik != '';

INSERT OR IGNORE INTO company (cik, ticker, name, sic, industry, is_external)
SELECT DISTINCT cik, COALESCE(NULLIF(ticker, ''), cik), COALESCE(NULLIF(ticker, ''), cik), '', '', 0
FROM portfolio_trade WHERE cik IS NOT NULL AND cik != '';

INSERT OR IGNORE INTO company (cik, ticker, name, sic, industry, is_external)
SELECT DISTINCT cik, COALESCE(NULLIF(ticker, ''), cik), COALESCE(NULLIF(ticker, ''), cik), '', '', 0
FROM portfolio_dividend WHERE cik IS NOT NULL AND cik != '';

-- 1b. Ensure every fast_run_id referenced by legacy `analysis` exists in `fast_run`.
INSERT OR IGNORE INTO fast_run (id, run_dir, strategy_id, strategy_version, data_cutoff, code_commit, companyfacts_modified, imported_at)
SELECT DISTINCT a.fast_run_id, 'migrated_run_' || a.fast_run_id,
       COALESCE(NULLIF(a.strategy_id, ''), 'VALUE_INVESTING'), '', COALESCE(a.cutoff, ''), '', '', ''
FROM analysis a
WHERE a.fast_run_id IS NOT NULL AND a.fast_run_id NOT IN (SELECT id FROM fast_run);

-- 2. Extend `fast_run` and add `fast_company_result` so FAST runs live in SQLite.
ALTER TABLE fast_run ADD COLUMN run_name TEXT NOT NULL DEFAULT '';
ALTER TABLE fast_run ADD COLUMN strategy_key TEXT NOT NULL DEFAULT '';
ALTER TABLE fast_run ADD COLUMN summary_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE fast_run ADD COLUMN bias_html TEXT NOT NULL DEFAULT '';
ALTER TABLE fast_run ADD COLUMN is_latest INTEGER NOT NULL DEFAULT 0 CHECK (is_latest IN (0, 1));
ALTER TABLE fast_run ADD COLUMN is_control INTEGER NOT NULL DEFAULT 0 CHECK (is_control IN (0, 1));

UPDATE fast_run
   SET strategy_id = CASE UPPER(REPLACE(COALESCE(strategy_id, ''), '-', '_'))
       WHEN 'VALUE' THEN 'VALUE_INVESTING'
       WHEN 'VALUE_INVESTING' THEN 'VALUE_INVESTING'
       WHEN 'MID_LARGE' THEN 'MID_LARGE_COMPOUNDER'
       WHEN 'MID_LARGE_COMPOUNDER' THEN 'MID_LARGE_COMPOUNDER'
       WHEN 'SMALL' THEN 'SMALL_CAP_ASYMMETRY'
       WHEN 'SMALL_CAP' THEN 'SMALL_CAP_ASYMMETRY'
       WHEN 'SMALL_CAP_ASYMMETRY' THEN 'SMALL_CAP_ASYMMETRY'
       ELSE COALESCE(NULLIF(strategy_id, ''), 'VALUE_INVESTING')
   END,
   is_control = CASE WHEN instr(COALESCE(run_dir, ''), 'control_') > 0 THEN 1 ELSE 0 END;

CREATE TABLE IF NOT EXISTS fast_company_result (
    fast_run_id INTEGER NOT NULL REFERENCES fast_run(id) ON DELETE CASCADE,
    cik TEXT NOT NULL REFERENCES company(cik),
    ticker TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    rank INTEGER,
    passed_filter INTEGER NOT NULL DEFAULT 1 CHECK (passed_filter IN (0, 1)),
    failure_type TEXT NOT NULL DEFAULT '',
    failure_reasons TEXT NOT NULL DEFAULT '',
    gate TEXT NOT NULL DEFAULT 'blocked' CHECK (gate IN ('auto', 'manual', 'blocked')),
    selected INTEGER NOT NULL DEFAULT 0 CHECK (selected IN (0, 1)),
    covered INTEGER NOT NULL DEFAULT 1 CHECK (covered IN (0, 1)),
    quality REAL,
    quality_before_penalties REAL,
    penalty_factor REAL,
    valuation REAL,
    vprof REAL,
    combined REAL,
    ten_k_check TEXT NOT NULL DEFAULT '',
    industry TEXT NOT NULL DEFAULT '',
    business_model TEXT NOT NULL DEFAULT '',
    life_cycle TEXT NOT NULL DEFAULT '',
    penalties TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    pillars_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (fast_run_id, cik)
);
CREATE INDEX IF NOT EXISTS idx_fast_result_cik ON fast_company_result (cik, fast_run_id);
CREATE INDEX IF NOT EXISTS idx_fast_result_gate ON fast_company_result (fast_run_id, gate, rank);

-- 3. Rebuild `analysis` with FKs and closed CHECK lists.
CREATE TABLE analysis_new (
    id INTEGER PRIMARY KEY,
    cik TEXT NOT NULL REFERENCES company(cik),
    fast_run_id INTEGER NOT NULL REFERENCES fast_run(id),
    strategy_id TEXT NOT NULL DEFAULT 'VALUE_INVESTING' CHECK (
        TRIM(strategy_id) != '' AND UPPER(strategy_id) NOT IN ('EXTERNAL', 'UNASSIGNED')
    ),
    cutoff TEXT NOT NULL,
    facts_as_of TEXT,
    stage TEXT NOT NULL CHECK (stage IN (
        'collect', 'reading', 'news', 'growth_bottom_up', 'growth_top_down',
        'thesis', 'antithesis', 'smell_test', 'write', 'done'
    )),
    mode TEXT NOT NULL DEFAULT 'llm' CHECK (mode IN ('llm', 'mechanical')),
    deep_config_version TEXT,
    inputs_key TEXT,
    code_commit TEXT,
    price REAL,
    created_at TEXT,
    updated_at TEXT,
    UNIQUE (cik, fast_run_id, inputs_key)
);
INSERT INTO analysis_new (
    id, cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode,
    deep_config_version, inputs_key, code_commit, price, created_at, updated_at
)
SELECT
    a.id,
    a.cik,
    a.fast_run_id,
    CASE UPPER(REPLACE(COALESCE(NULLIF(a.strategy_id, ''), f.strategy_id, 'VALUE_INVESTING'), '-', '_'))
        WHEN 'VALUE' THEN 'VALUE_INVESTING'
        WHEN 'VALUE_INVESTING' THEN 'VALUE_INVESTING'
        WHEN 'MID_LARGE' THEN 'MID_LARGE_COMPOUNDER'
        WHEN 'MID_LARGE_COMPOUNDER' THEN 'MID_LARGE_COMPOUNDER'
        WHEN 'SMALL' THEN 'SMALL_CAP_ASYMMETRY'
        WHEN 'SMALL_CAP' THEN 'SMALL_CAP_ASYMMETRY'
        WHEN 'SMALL_CAP_ASYMMETRY' THEN 'SMALL_CAP_ASYMMETRY'
        ELSE COALESCE(NULLIF(a.strategy_id, ''), NULLIF(f.strategy_id, ''), 'VALUE_INVESTING')
    END,
    a.cutoff,
    COALESCE(NULLIF(a.facts_as_of, ''), a.cutoff),
    CASE WHEN a.stage IN ('collect', 'reading', 'news', 'growth_bottom_up', 'growth_top_down',
                          'thesis', 'antithesis', 'smell_test', 'write', 'done')
         THEN a.stage ELSE 'collect' END,
    CASE WHEN a.mode IN ('llm', 'mechanical') THEN a.mode ELSE 'llm' END,
    a.deep_config_version,
    a.inputs_key,
    a.code_commit,
    a.price,
    a.created_at,
    a.updated_at
FROM analysis a
LEFT JOIN fast_run f ON f.id = a.fast_run_id
WHERE a.fast_run_id IS NOT NULL;
DROP TABLE analysis;
ALTER TABLE analysis_new RENAME TO analysis;
CREATE INDEX IF NOT EXISTS idx_analysis_current
    ON analysis (cik, strategy_id, stage, facts_as_of DESC, mode, cutoff DESC, id DESC);

-- 4. Rebuild `technical_plan` with NOT NULL analysis_id, FKs and closed CHECK lists.
CREATE TABLE technical_plan_new (
    id INTEGER PRIMARY KEY,
    cik TEXT NOT NULL REFERENCES company(cik),
    strategy_id TEXT NOT NULL CHECK (TRIM(strategy_id) != '' AND UPPER(strategy_id) NOT IN ('EXTERNAL', 'UNASSIGNED')),
    ticker TEXT NOT NULL,
    analysis_id INTEGER NOT NULL REFERENCES analysis(id),
    analysis_mode TEXT NOT NULL DEFAULT 'llm' CHECK (analysis_mode IN ('llm', 'mechanical')),
    cutoff TEXT NOT NULL,
    config_version TEXT,
    price REAL,
    max_acceptable_price REAL,
    plan_status TEXT NOT NULL CHECK (plan_status IN (
        'ENTER_INITIAL', 'ENTER_PARTIAL', 'WAIT_FOR_PULLBACK', 'WAIT_FOR_BREAKOUT',
        'MONITOR_ONLY', 'PAUSE_FOR_EVENT', 'NO_VALID_ENTRY', 'REQUIRE_FUNDAMENTAL_REVIEW'
    )),
    regime TEXT,
    extension TEXT,
    technical_reliability TEXT,
    allow_average_down INTEGER NOT NULL DEFAULT 0 CHECK (allow_average_down IN (0, 1)),
    allow_pyramiding INTEGER NOT NULL DEFAULT 0 CHECK (allow_pyramiding IN (0, 1)),
    thesis_state TEXT,
    alert_level INTEGER,
    macro_alert_level INTEGER,
    profile_json TEXT,
    plan_json TEXT,
    explain_json TEXT,
    created_at TEXT,
    UNIQUE (cik, strategy_id, cutoff)
);
INSERT INTO technical_plan_new (
    id, cik, strategy_id, ticker, analysis_id, analysis_mode, cutoff, config_version,
    price, max_acceptable_price, plan_status, regime, extension, technical_reliability,
    allow_average_down, allow_pyramiding, thesis_state, alert_level, macro_alert_level,
    profile_json, plan_json, explain_json, created_at
)
SELECT
    tp.id,
    tp.cik,
    CASE UPPER(REPLACE(COALESCE(NULLIF(tp.strategy_id, ''), a.strategy_id, 'VALUE_INVESTING'), '-', '_'))
        WHEN 'VALUE' THEN 'VALUE_INVESTING'
        WHEN 'VALUE_INVESTING' THEN 'VALUE_INVESTING'
        WHEN 'MID_LARGE' THEN 'MID_LARGE_COMPOUNDER'
        WHEN 'MID_LARGE_COMPOUNDER' THEN 'MID_LARGE_COMPOUNDER'
        WHEN 'SMALL' THEN 'SMALL_CAP_ASYMMETRY'
        WHEN 'SMALL_CAP' THEN 'SMALL_CAP_ASYMMETRY'
        WHEN 'SMALL_CAP_ASYMMETRY' THEN 'SMALL_CAP_ASYMMETRY'
        ELSE 'VALUE_INVESTING'
    END,
    tp.ticker,
    tp.analysis_id,
    CASE WHEN tp.analysis_mode IN ('llm', 'mechanical') THEN tp.analysis_mode ELSE COALESCE(a.mode, 'llm') END,
    tp.cutoff,
    tp.config_version,
    tp.price,
    tp.max_acceptable_price,
    CASE WHEN tp.plan_status IN (
        'ENTER_INITIAL', 'ENTER_PARTIAL', 'WAIT_FOR_PULLBACK', 'WAIT_FOR_BREAKOUT',
        'MONITOR_ONLY', 'PAUSE_FOR_EVENT', 'NO_VALID_ENTRY', 'REQUIRE_FUNDAMENTAL_REVIEW'
    ) THEN tp.plan_status ELSE 'MONITOR_ONLY' END,
    tp.regime,
    tp.extension,
    tp.technical_reliability,
    CASE WHEN COALESCE(tp.allow_average_down, 0) != 0 THEN 1 ELSE 0 END,
    CASE WHEN COALESCE(tp.allow_pyramiding, 0) != 0 THEN 1 ELSE 0 END,
    tp.thesis_state,
    tp.alert_level,
    tp.macro_alert_level,
    tp.profile_json,
    tp.plan_json,
    tp.explain_json,
    tp.created_at
FROM technical_plan tp
JOIN analysis a ON a.id = tp.analysis_id;
DROP TABLE technical_plan;
ALTER TABLE technical_plan_new RENAME TO technical_plan;
CREATE INDEX IF NOT EXISTS idx_technical_plan_pair ON technical_plan (cik, strategy_id, cutoff DESC, id DESC);

-- 5. Rebuild `watchlist_item` with FKs and closed CHECK lists.
CREATE TABLE watchlist_item_new (
    id INTEGER PRIMARY KEY,
    cik TEXT NOT NULL REFERENCES company(cik),
    ticker TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    strategy_id TEXT NOT NULL CHECK (TRIM(strategy_id) != '' AND UPPER(strategy_id) NOT IN ('EXTERNAL', 'UNASSIGNED')),
    sic TEXT NOT NULL DEFAULT '',
    industry_ff12 TEXT NOT NULL DEFAULT '',
    industry_ff48 TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    target_price REAL,
    target_weight REAL,
    notes TEXT NOT NULL DEFAULT '',
    added_at TEXT NOT NULL,
    archived_at TEXT,
    archive_reason TEXT NOT NULL DEFAULT '',
    UNIQUE (cik, strategy_id)
);
INSERT INTO watchlist_item_new (
    id, cik, ticker, name, strategy_id, sic, industry_ff12, industry_ff48,
    status, target_price, target_weight, notes, added_at, archived_at, archive_reason
)
SELECT
    id, cik, ticker, name,
    CASE UPPER(REPLACE(COALESCE(strategy_id, 'VALUE_INVESTING'), '-', '_'))
        WHEN 'VALUE' THEN 'VALUE_INVESTING'
        WHEN 'VALUE_INVESTING' THEN 'VALUE_INVESTING'
        WHEN 'MID_LARGE' THEN 'MID_LARGE_COMPOUNDER'
        WHEN 'MID_LARGE_COMPOUNDER' THEN 'MID_LARGE_COMPOUNDER'
        WHEN 'SMALL' THEN 'SMALL_CAP_ASYMMETRY'
        WHEN 'SMALL_CAP' THEN 'SMALL_CAP_ASYMMETRY'
        WHEN 'SMALL_CAP_ASYMMETRY' THEN 'SMALL_CAP_ASYMMETRY'
        ELSE 'VALUE_INVESTING'
    END,
    sic, industry_ff12, industry_ff48,
    CASE WHEN status IN ('active', 'archived') THEN status ELSE 'archived' END,
    target_price, target_weight, notes, added_at, archived_at, archive_reason
FROM watchlist_item;
DROP TABLE watchlist_item;
ALTER TABLE watchlist_item_new RENAME TO watchlist_item;

-- 6. Rebuild `portfolio_position` with FKs, closed CHECKs and ONE open position per CIK.
CREATE TABLE portfolio_position_new (
    id INTEGER PRIMARY KEY,
    cik TEXT NOT NULL REFERENCES company(cik),
    ticker TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    strategy_id TEXT NOT NULL CHECK (TRIM(strategy_id) != '' AND UPPER(strategy_id) != 'UNASSIGNED'),
    sic TEXT NOT NULL DEFAULT '',
    industry_ff12 TEXT NOT NULL DEFAULT '',
    industry_ff48 TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    target_weight REAL,
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    close_reason TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT ''
);
INSERT INTO portfolio_position_new (
    id, cik, ticker, name, strategy_id, sic, industry_ff12, industry_ff48,
    status, target_weight, opened_at, closed_at, close_reason, notes
)
SELECT
    id, cik, ticker, name,
    CASE UPPER(REPLACE(COALESCE(strategy_id, ''), '-', '_'))
        WHEN 'VALUE' THEN 'VALUE_INVESTING'
        WHEN 'VALUE_INVESTING' THEN 'VALUE_INVESTING'
        WHEN 'MID_LARGE' THEN 'MID_LARGE_COMPOUNDER'
        WHEN 'MID_LARGE_COMPOUNDER' THEN 'MID_LARGE_COMPOUNDER'
        WHEN 'SMALL' THEN 'SMALL_CAP_ASYMMETRY'
        WHEN 'SMALL_CAP' THEN 'SMALL_CAP_ASYMMETRY'
        WHEN 'SMALL_CAP_ASYMMETRY' THEN 'SMALL_CAP_ASYMMETRY'
        ELSE 'EXTERNAL'
    END,
    sic, industry_ff12, industry_ff48,
    CASE WHEN status IN ('open', 'closed') THEN status ELSE 'closed' END,
    target_weight, opened_at, closed_at, close_reason, notes
FROM portfolio_position;
DROP TABLE portfolio_position;
ALTER TABLE portfolio_position_new RENAME TO portfolio_position;
CREATE INDEX IF NOT EXISTS idx_portfolio_position_cik_status ON portfolio_position (cik, status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_portfolio_one_open_per_cik ON portfolio_position (cik) WHERE status = 'open';

-- 7. Rebuild `portfolio_trade`, `portfolio_dividend`, `monitoring_event`, `analysis_reconciliation` with CHECKs & FKs.
CREATE TABLE portfolio_trade_new (
    id INTEGER PRIMARY KEY,
    position_id INTEGER NOT NULL REFERENCES portfolio_position(id),
    cik TEXT NOT NULL REFERENCES company(cik),
    ticker TEXT NOT NULL,
    trade_type TEXT NOT NULL CHECK (trade_type IN ('BUY', 'SELL')),
    trade_date TEXT NOT NULL,
    shares REAL NOT NULL CHECK (shares > 0),
    price_usd REAL NOT NULL CHECK (price_usd > 0),
    fx_eurusd REAL NOT NULL CHECK (fx_eurusd > 0),
    commission_usd REAL NOT NULL DEFAULT 0.0 CHECK (commission_usd >= 0),
    exit_reason TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    voided_at TEXT
);
INSERT INTO portfolio_trade_new (
    id, position_id, cik, ticker, trade_type, trade_date, shares, price_usd,
    fx_eurusd, commission_usd, exit_reason, notes, created_at, voided_at
)
SELECT
    id, position_id, cik, ticker,
    CASE WHEN UPPER(trade_type) = 'SELL' THEN 'SELL' ELSE 'BUY' END,
    trade_date, shares, price_usd, fx_eurusd, COALESCE(commission_usd, 0.0),
    COALESCE(exit_reason, ''), COALESCE(notes, ''), created_at, voided_at
FROM portfolio_trade;
DROP TABLE portfolio_trade;
ALTER TABLE portfolio_trade_new RENAME TO portfolio_trade;
CREATE INDEX IF NOT EXISTS idx_portfolio_trade_pos ON portfolio_trade (position_id, trade_date);

CREATE TABLE portfolio_dividend_new (
    id INTEGER PRIMARY KEY,
    position_id INTEGER NOT NULL REFERENCES portfolio_position(id),
    cik TEXT NOT NULL REFERENCES company(cik),
    ticker TEXT NOT NULL,
    ex_date TEXT NOT NULL,
    pay_date TEXT,
    shares_at_ex REAL NOT NULL,
    amount_per_share_usd REAL NOT NULL,
    gross_usd REAL NOT NULL,
    withholding_rate REAL NOT NULL DEFAULT 0.15,
    withholding_usd REAL NOT NULL DEFAULT 0.0,
    net_usd REAL NOT NULL,
    fx_eurusd REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed', 'confirmed', 'dismissed')),
    source TEXT NOT NULL DEFAULT 'yahoo',
    created_at TEXT NOT NULL,
    decided_at TEXT,
    UNIQUE (position_id, ex_date, source)
);
INSERT INTO portfolio_dividend_new (
    id, position_id, cik, ticker, ex_date, pay_date, shares_at_ex, amount_per_share_usd,
    gross_usd, withholding_rate, withholding_usd, net_usd, fx_eurusd, status, source, created_at, decided_at
)
SELECT
    id, position_id, cik, ticker, ex_date, pay_date, shares_at_ex, amount_per_share_usd,
    gross_usd, withholding_rate, withholding_usd, net_usd, fx_eurusd,
    CASE WHEN status IN ('proposed', 'confirmed', 'dismissed') THEN status ELSE 'proposed' END,
    source, created_at, decided_at
FROM portfolio_dividend;
DROP TABLE portfolio_dividend;
ALTER TABLE portfolio_dividend_new RENAME TO portfolio_dividend;
CREATE INDEX IF NOT EXISTS idx_portfolio_div_pos ON portfolio_dividend (position_id, status);

CREATE TABLE monitoring_event_new (
    id INTEGER PRIMARY KEY,
    cik TEXT NOT NULL REFERENCES company(cik),
    strategy_id TEXT NOT NULL DEFAULT '',
    ticker TEXT NOT NULL,
    event_type TEXT NOT NULL,
    severity TEXT NOT NULL CHECK (severity IN ('trigger', 'context', 'positive')),
    source TEXT NOT NULL,
    event_date TEXT NOT NULL,
    detected_at TEXT NOT NULL,
    dedup_key TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    url TEXT NOT NULL DEFAULT '',
    recommends_deep INTEGER NOT NULL DEFAULT 0 CHECK (recommends_deep IN (0, 1)),
    status TEXT NOT NULL DEFAULT 'unread' CHECK (status IN ('unread', 'read', 'resolved', 'dismissed')),
    resolved_by_analysis_id INTEGER REFERENCES analysis(id),
    decided_at TEXT
);
INSERT INTO monitoring_event_new (
    id, cik, strategy_id, ticker, event_type, severity, source, event_date, detected_at,
    dedup_key, title, detail, payload_json, url, recommends_deep, status, resolved_by_analysis_id, decided_at
)
SELECT
    id, cik, COALESCE(strategy_id, ''), ticker, event_type,
    CASE WHEN severity IN ('trigger', 'context', 'positive') THEN severity ELSE 'context' END,
    source, event_date, detected_at, dedup_key, title, detail, payload_json, url,
    CASE WHEN recommends_deep != 0 THEN 1 ELSE 0 END,
    CASE WHEN status IN ('unread', 'read', 'resolved', 'dismissed') THEN status ELSE 'unread' END,
    resolved_by_analysis_id, decided_at
FROM monitoring_event;
DROP TABLE monitoring_event;
ALTER TABLE monitoring_event_new RENAME TO monitoring_event;
CREATE INDEX IF NOT EXISTS idx_monitoring_event_status ON monitoring_event (status, recommends_deep, event_date);
CREATE INDEX IF NOT EXISTS idx_monitoring_event_cik ON monitoring_event (cik, strategy_id, event_date);

CREATE TABLE analysis_reconciliation_new (
    id INTEGER PRIMARY KEY,
    cik TEXT NOT NULL REFERENCES company(cik),
    strategy_id TEXT NOT NULL DEFAULT '',
    prev_analysis_id INTEGER NOT NULL REFERENCES analysis(id),
    new_analysis_id INTEGER NOT NULL REFERENCES analysis(id),
    cutoff TEXT NOT NULL,
    diff_json TEXT NOT NULL,
    llm_key TEXT,
    summary_json TEXT,
    status TEXT NOT NULL DEFAULT 'python_only' CHECK (status IN ('python_only', 'waiting', 'done', 'invalid')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (prev_analysis_id, new_analysis_id)
);
INSERT INTO analysis_reconciliation_new (
    id, cik, strategy_id, prev_analysis_id, new_analysis_id, cutoff,
    diff_json, llm_key, summary_json, status, created_at, updated_at
)
SELECT
    id, cik, strategy_id, prev_analysis_id, new_analysis_id, cutoff,
    diff_json, llm_key, summary_json,
    CASE WHEN status IN ('python_only', 'waiting', 'done', 'invalid') THEN status ELSE 'python_only' END,
    created_at, updated_at
FROM analysis_reconciliation;
DROP TABLE analysis_reconciliation;
ALTER TABLE analysis_reconciliation_new RENAME TO analysis_reconciliation;
CREATE INDEX IF NOT EXISTS idx_reconciliation_new ON analysis_reconciliation (new_analysis_id);

-- 8. Stage-order triggers enforced by SQLite itself.
-- 8a. DEEP analysis requires an eligible FAST result (unless reviewing an already analysed/tracked pair,
--     or the fast_run has no fast_company_result rows yet, e.g. lightweight unit fixtures).
CREATE TRIGGER trg_analysis_requires_fast_ins
BEFORE INSERT ON analysis
BEGIN
    SELECT CASE
        WHEN EXISTS (SELECT 1 FROM fast_company_result WHERE fast_run_id = NEW.fast_run_id)
         AND NOT EXISTS (
             SELECT 1 FROM fast_company_result
             WHERE fast_run_id = NEW.fast_run_id AND cik = NEW.cik AND gate IN ('auto', 'manual')
         )
         AND NOT EXISTS (
             SELECT 1 FROM analysis
             WHERE cik = NEW.cik AND strategy_id = NEW.strategy_id AND stage = 'done'
         )
         AND NOT EXISTS (
             SELECT 1 FROM portfolio_position
             WHERE cik = NEW.cik AND strategy_id = NEW.strategy_id AND status = 'open'
         )
         AND NOT EXISTS (
             SELECT 1 FROM watchlist_item
             WHERE cik = NEW.cik AND strategy_id = NEW.strategy_id AND status = 'active'
         )
        THEN RAISE(ABORT, 'DEEP requiere que la empresa sea elegible en el corte FAST de esa estrategia')
    END;
END;

-- 8b. Technical plan requires a finished DEEP analysis of the exact same (cik, strategy_id).
CREATE TRIGGER trg_technical_requires_deep_done_ins
BEFORE INSERT ON technical_plan
BEGIN
    SELECT CASE
        WHEN NOT EXISTS (
            SELECT 1 FROM analysis
            WHERE id = NEW.analysis_id
              AND cik = NEW.cik
              AND strategy_id = NEW.strategy_id
              AND stage = 'done'
        )
        THEN RAISE(ABORT, 'El análisis técnico requiere un análisis DEEP completado para (CIK, estrategia)')
    END;
END;

CREATE TRIGGER trg_technical_requires_deep_done_upd
BEFORE UPDATE ON technical_plan
BEGIN
    SELECT CASE
        WHEN NOT EXISTS (
            SELECT 1 FROM analysis
            WHERE id = NEW.analysis_id
              AND cik = NEW.cik
              AND strategy_id = NEW.strategy_id
              AND stage = 'done'
        )
        THEN RAISE(ABORT, 'El análisis técnico requiere un análisis DEEP completado para (CIK, estrategia)')
    END;
END;

-- 8c. Active Watchlist item requires a finished DEEP analysis of the exact same (cik, strategy_id).
CREATE TRIGGER trg_watchlist_requires_deep_done_ins
BEFORE INSERT ON watchlist_item
WHEN NEW.status = 'active'
BEGIN
    SELECT CASE
        WHEN NOT EXISTS (
            SELECT 1 FROM analysis
            WHERE cik = NEW.cik
              AND strategy_id = NEW.strategy_id
              AND stage = 'done'
        )
        THEN RAISE(ABORT, 'La Watchlist requiere un análisis DEEP completado para (CIK, estrategia)')
    END;
END;

CREATE TRIGGER trg_watchlist_requires_deep_done_upd
BEFORE UPDATE ON watchlist_item
WHEN NEW.status = 'active'
BEGIN
    SELECT CASE
        WHEN NOT EXISTS (
            SELECT 1 FROM analysis
            WHERE cik = NEW.cik
              AND strategy_id = NEW.strategy_id
              AND stage = 'done'
        )
        THEN RAISE(ABORT, 'La Watchlist requiere un análisis DEEP completado para (CIK, estrategia)')
    END;
END;

-- 9. Central state table per (CIK, strategy_id).
CREATE TABLE IF NOT EXISTS company_strategy_state (
    cik TEXT NOT NULL REFERENCES company(cik),
    strategy_id TEXT NOT NULL CHECK (TRIM(strategy_id) != '' AND UPPER(strategy_id) NOT IN ('EXTERNAL', 'UNASSIGNED')),
    stage TEXT NOT NULL CHECK (stage IN (
        'fast_blocked', 'fast_candidate', 'deep_in_progress', 'deep_done',
        'technical_done', 'watchlist', 'portfolio', 'exited'
    )),
    latest_fast_run_id INTEGER REFERENCES fast_run(id) ON DELETE SET NULL,
    fast_cutoff TEXT,
    fast_strategy_version TEXT,
    fast_gate TEXT CHECK (fast_gate IS NULL OR fast_gate IN ('auto', 'manual', 'blocked')),
    fast_combined REAL,
    fast_quality REAL,
    fast_valuation REAL,
    fast_vprof REAL,
    current_analysis_id INTEGER REFERENCES analysis(id) ON DELETE SET NULL,
    in_progress_analysis_id INTEGER REFERENCES analysis(id) ON DELETE SET NULL,
    deep_cutoff TEXT,
    deep_config_version TEXT,
    deep_strategy_version TEXT,
    deep_mode TEXT CHECK (deep_mode IS NULL OR deep_mode IN ('llm', 'mechanical')),
    deep_facts_as_of TEXT,
    current_technical_plan_id INTEGER REFERENCES technical_plan(id) ON DELETE SET NULL,
    technical_cutoff TEXT,
    technical_config_version TEXT,
    technical_plan_status TEXT,
    needs_deep_review INTEGER NOT NULL DEFAULT 0 CHECK (needs_deep_review IN (0, 1)),
    review_kind TEXT NOT NULL DEFAULT 'none' CHECK (review_kind IN ('none', 'price_only', 'deep_required')),
    can_rerun_deep INTEGER NOT NULL DEFAULT 0 CHECK (can_rerun_deep IN (0, 1)),
    is_investable INTEGER NOT NULL DEFAULT 0 CHECK (is_investable IN (0, 1)),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (cik, strategy_id)
);
CREATE INDEX IF NOT EXISTS idx_state_stage ON company_strategy_state (stage, strategy_id);
CREATE INDEX IF NOT EXISTS idx_state_investable ON company_strategy_state (is_investable, strategy_id);

-- 10. Macro snapshots in SQLite (replaces reading data/macro/*.json from the app).
CREATE TABLE IF NOT EXISTS macro_snapshot (
    cutoff TEXT PRIMARY KEY,
    macro_config_version TEXT NOT NULL DEFAULT '',
    alert_level INTEGER NOT NULL DEFAULT 0 CHECK (alert_level IN (0, 1, 2, 3)),
    alert_label TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    technical_contract_json TEXT NOT NULL DEFAULT '{}',
    charts_json TEXT NOT NULL DEFAULT '{}',
    explain_json TEXT,
    created_at TEXT NOT NULL
);

-- 11. Background tasks persisted in SQLite with hard lock per active scope_key.
CREATE TABLE IF NOT EXISTS background_task (
    id TEXT PRIMARY KEY,
    action TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    cik TEXT REFERENCES company(cik),
    strategy_id TEXT,
    ticker TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL,
    command_preview TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'done', 'error', 'cancelled')),
    pid INTEGER,
    return_code INTEGER,
    log_text TEXT NOT NULL DEFAULT '',
    result_url TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_bg_task_active_scope ON background_task (scope_key) WHERE status = 'running';
CREATE INDEX IF NOT EXISTS idx_bg_task_started ON background_task (started_at DESC);

-- 12. Explicit scope of every global/individual review run (point 27).
CREATE TABLE IF NOT EXISTS review_run (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('macro_general', 'deep_check', 'update')),
    cutoff TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    total_targets INTEGER NOT NULL DEFAULT 0,
    price_only_count INTEGER NOT NULL DEFAULT 0,
    deep_required_count INTEGER NOT NULL DEFAULT 0,
    unchanged_count INTEGER NOT NULL DEFAULT 0,
    summary_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS review_run_item (
    review_run_id INTEGER NOT NULL REFERENCES review_run(id) ON DELETE CASCADE,
    cik TEXT NOT NULL REFERENCES company(cik),
    strategy_id TEXT NOT NULL CHECK (TRIM(strategy_id) != '' AND UPPER(strategy_id) != 'UNASSIGNED'),
    ticker TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('unchanged', 'price_only', 'entry_level_hit', 'deep_required', 'error')),
    detail TEXT NOT NULL DEFAULT '',
    price_usd REAL,
    expected_return REAL,
    PRIMARY KEY (review_run_id, cik, strategy_id)
);
"""

SCHEMA_14 = """
-- v14: store DEEP strategy profile version (`config/deep_strategies/*.json`) alongside `deep_config_version`
-- so DEEP version staleness compares against DEEP config + DEEP profile versions rather than FAST versions.
ALTER TABLE analysis ADD COLUMN deep_profile_version TEXT NOT NULL DEFAULT '';
ALTER TABLE company_strategy_state ADD COLUMN deep_profile_version TEXT;
"""

# Paths inside data/ are stored relative to it, so the database keeps working when the project folder moves
# (stored_path / resolve_path). Converts the absolute paths written before.
_PORTABLE_PATHS = (("fast_run", "run_dir"), ("document", "text_path"), ("data_quality_run", "run_dir"),
                   ("data_quality_case", "run_dir"), ("data_quality_proposal", "run_dir"),
                   ("deep_manual_request", "run_dir"))
_TAIL = "substr(replace({c}, '\\', '/'), instr(replace({c}, '\\', '/'), '/data/') + 6)"
SCHEMA_15 = "\n".join(
    f"UPDATE OR IGNORE {t} SET {c} = {_TAIL.format(c=c)} "
    f"WHERE instr(replace({c}, '\\', '/'), '/data/') > 0 "
    f"AND ({_TAIL.format(c=c)} LIKE 'runs/%' OR {_TAIL.format(c=c)} LIKE 'cache/%');"
    for t, c in _PORTABLE_PATHS
) + """
-- A rule's checks go with it: rule ids can be reused (no AUTOINCREMENT) and a new rule must never inherit
-- the status of a deleted one.
DELETE FROM rule_check WHERE rule_id NOT IN (SELECT id FROM rule);
CREATE TRIGGER IF NOT EXISTS trg_rule_delete_checks AFTER DELETE ON rule
BEGIN
    DELETE FROM rule_check WHERE rule_id = OLD.id;
END;
"""

SCHEMA_16 = """
-- v16: store exact liquidity delta (EUR) applied by a trade so voiding restores `cash_eur` accurately.
ALTER TABLE portfolio_trade ADD COLUMN cash_delta_eur REAL NOT NULL DEFAULT 0;
"""

SCHEMA_17 = """
-- v17: dynamic strategy registry synced from config/strategies/*.json (+ config/deep_strategies/*.json)
--      so any new strategy appears automatically across the app and historical records keep display names.
CREATE TABLE IF NOT EXISTS strategy_registry (
    strategy_id TEXT PRIMARY KEY CHECK (TRIM(strategy_id) != '' AND UPPER(strategy_id) NOT IN ('EXTERNAL', 'UNASSIGNED')),
    cli_key TEXT NOT NULL,
    display_name TEXT NOT NULL,
    config_file TEXT NOT NULL DEFAULT '',
    fast_version TEXT NOT NULL DEFAULT '',
    deep_version TEXT NOT NULL DEFAULT '',
    has_deep_profile INTEGER NOT NULL DEFAULT 0 CHECK (has_deep_profile IN (0, 1)),
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    benchmark TEXT NOT NULL DEFAULT 'SPY',
    color TEXT NOT NULL DEFAULT '',
    macro_profile TEXT NOT NULL DEFAULT 'neutral',
    sort_order INTEGER NOT NULL DEFAULT 100,
    synced_at TEXT NOT NULL
);
"""

SCHEMA_18 = """
-- 18: Language-neutral canonical internal codes across persisted SQLite state columns
--     (idempotent migration from legacy Spanish values to canonical English tokens).
UPDATE fact
SET type = CASE lower(trim(type))
    WHEN 'hecho' THEN 'fact'
    WHEN 'declaracion' THEN 'statement'
    WHEN 'declaración' THEN 'statement'
    WHEN 'inferencia' THEN 'inference'
    ELSE type
END
WHERE lower(trim(COALESCE(type, ''))) IN ('hecho', 'declaracion', 'declaración', 'inferencia');

UPDATE fact
SET topic = CASE lower(trim(topic))
    WHEN 'negocio' THEN 'business'
    WHEN 'competencia' THEN 'competition'
    WHEN 'clientes' THEN 'customers'
    WHEN 'riesgo' THEN 'risk'
    WHEN 'resultados' THEN 'results'
    WHEN 'guia' THEN 'guidance'
    WHEN 'guía' THEN 'guidance'
    WHEN 'inversion' THEN 'investment'
    WHEN 'inversión' THEN 'investment'
    WHEN 'evento' THEN 'event'
    WHEN 'otro' THEN 'other'
    ELSE topic
END
WHERE lower(trim(COALESCE(topic, ''))) IN (
    'negocio', 'competencia', 'clientes', 'riesgo', 'resultados',
    'guia', 'guía', 'inversion', 'inversión', 'evento', 'otro'
);

UPDATE review
SET thesis_state = CASE lower(trim(thesis_state))
    WHEN 'intacta' THEN 'intact'
    WHEN 'reforzada' THEN 'strengthened'
    WHEN 'debilitada' THEN 'weakened'
    WHEN 'rota' THEN 'broken'
    ELSE thesis_state
END
WHERE lower(trim(COALESCE(thesis_state, ''))) IN ('intacta', 'reforzada', 'debilitada', 'rota');

UPDATE review
SET alert_cause = CASE lower(trim(alert_cause))
    WHEN 'ninguna' THEN 'none'
    WHEN 'precio' THEN 'price'
    WHEN 'tesis' THEN 'thesis'
    WHEN 'ambos' THEN 'both'
    WHEN 'ambas' THEN 'both'
    ELSE alert_cause
END
WHERE lower(trim(COALESCE(alert_cause, ''))) IN ('ninguna', 'precio', 'tesis', 'ambos', 'ambas');

UPDATE technical_plan
SET thesis_state = CASE lower(trim(thesis_state))
    WHEN 'intacta' THEN 'intact'
    WHEN 'reforzada' THEN 'strengthened'
    WHEN 'debilitada' THEN 'weakened'
    WHEN 'rota' THEN 'broken'
    ELSE thesis_state
END
WHERE lower(trim(COALESCE(thesis_state, ''))) IN ('intacta', 'reforzada', 'debilitada', 'rota');

UPDATE tracking_snapshot
SET thesis_state = CASE lower(trim(thesis_state))
    WHEN 'intacta' THEN 'intact'
    WHEN 'reforzada' THEN 'strengthened'
    WHEN 'debilitada' THEN 'weakened'
    WHEN 'rota' THEN 'broken'
    ELSE thesis_state
END
WHERE lower(trim(COALESCE(thesis_state, ''))) IN ('intacta', 'reforzada', 'debilitada', 'rota');

UPDATE journal_trade_snapshot
SET thesis_state_at_entry = CASE lower(trim(thesis_state_at_entry))
    WHEN 'intacta' THEN 'intact'
    WHEN 'reforzada' THEN 'strengthened'
    WHEN 'debilitada' THEN 'weakened'
    WHEN 'rota' THEN 'broken'
    ELSE thesis_state_at_entry
END
WHERE lower(trim(COALESCE(thesis_state_at_entry, ''))) IN ('intacta', 'reforzada', 'debilitada', 'rota');
"""

SCHEMA_19 = """
-- Membership of each common share class at the date of the SEC snapshot.
CREATE TABLE security_symbol (
    as_of TEXT NOT NULL, cik TEXT NOT NULL, symbol TEXT NOT NULL,
    PRIMARY KEY (as_of, cik, symbol)
) WITHOUT ROWID;
CREATE INDEX symbol_owner ON security_symbol(symbol, as_of, cik);
CREATE INDEX issuer_classes ON security_symbol(cik, as_of, symbol);
"""

SCHEMA_20 = """
-- What each reading attempt received and what survived verification, and the context of every
-- citation (heading and excerpt of its chunk) so it can be shown after the text cache is pruned.
ALTER TABLE reading ADD COLUMN content_key TEXT;      -- key of the first prompt for this chunk
ALTER TABLE reading ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0;
ALTER TABLE reading ADD COLUMN outcome TEXT;          -- facts | empty | confirmed_empty | unsupported
ALTER TABLE reading ADD COLUMN received INTEGER;      -- facts + data in the answer
ALTER TABLE reading ADD COLUMN confirmed INTEGER;     -- facts + data verified against the chunk
ALTER TABLE reading ADD COLUMN empty_reason TEXT;
ALTER TABLE fact ADD COLUMN heading TEXT;
ALTER TABLE fact ADD COLUMN excerpt TEXT;
ALTER TABLE datum ADD COLUMN heading TEXT;
ALTER TABLE datum ADD COLUMN excerpt TEXT;
"""

SCHEMA_21 = """
ALTER TABLE fast_company_result ADD COLUMN publication_json TEXT;
"""

SCHEMA_22 = """
ALTER TABLE fast_run ADD COLUMN exclusions_json TEXT NOT NULL DEFAULT '[]';
"""

SCHEMA_23 = """
-- A Macro reading whose decisive series could not be proven current is stored but marked incomplete:
-- automatic changes keep the last complete one. A confirmed dividend records the cash it added (once).
ALTER TABLE macro_snapshot ADD COLUMN complete INTEGER NOT NULL DEFAULT 1;
ALTER TABLE portfolio_dividend ADD COLUMN cash_delta_eur REAL NOT NULL DEFAULT 0;
"""

SCHEMA_24 = """
-- Nullable for historical trades and non-form callers. A retry of the same form is not a second fill.
ALTER TABLE portfolio_trade ADD COLUMN submission_id TEXT;
CREATE UNIQUE INDEX trade_submission ON portfolio_trade(submission_id) WHERE submission_id IS NOT NULL;
"""

MIGRATIONS = [SCHEMA, SCHEMA_2, SCHEMA_3, SCHEMA_4, SCHEMA_5, SCHEMA_6, SCHEMA_7, SCHEMA_8, SCHEMA_9, SCHEMA_10,
              SCHEMA_11, SCHEMA_12, SCHEMA_13, SCHEMA_14, SCHEMA_15, SCHEMA_16, SCHEMA_17, SCHEMA_18, SCHEMA_19,
              SCHEMA_20, SCHEMA_21, SCHEMA_22, SCHEMA_23, SCHEMA_24]     # applied in order; an applied migration is never edited


def db_path() -> Path:
    return settings.DATA_DIR / "federales.db"


def stored_path(path: Any) -> str:
    """How a path is stored in SQLite: relative to data/ (posix) when inside it, else absolute.
    A relative input that does not exist from the working folder is taken as already relative to data/."""
    p = Path(path)
    if not p.is_absolute() and not p.exists():
        p = settings.DATA_DIR / p
    p = p.resolve()
    try:
        return p.relative_to(settings.DATA_DIR.resolve()).as_posix()
    except ValueError:
        return str(p)


def _looks_absolute(raw: str) -> bool:
    if Path(raw).is_absolute():
        return True
    # Recognize Windows drive / UNC paths even when resolved on Linux or macOS
    return (len(raw) >= 3 and raw[0].isalpha() and raw[1] == ":" and raw[2] in ("\\", "/")) or raw.startswith("\\\\")


def resolve_path(stored: Optional[str]) -> Path:
    """The real path of a value stored with `stored_path`.

    Also rebases legacy absolute paths containing `/data/` (e.g. from an earlier repo folder name)
    onto the active `settings.DATA_DIR` when the original absolute path no longer exists.
    """
    raw = str(stored or "").strip()
    p = Path(raw)
    if not _looks_absolute(raw):
        return settings.DATA_DIR / p
    if p.exists():
        return p
    norm = raw.replace("\\", "/")
    marker = "/data/"
    idx = norm.lower().rfind(marker)
    if idx != -1:
        tail = norm[idx + len(marker):].lstrip("/")
        if tail:
            rebased = settings.DATA_DIR / tail
            if rebased.exists():
                return rebased
    return p


class SchemaError(sqlite3.DatabaseError):
    """The database cannot be brought to this version of the schema (newer file or failed migration)."""


def _pre_migration_copy(conn: sqlite3.Connection, version: int) -> Optional[Path]:
    """Consistent copy of an existing database before its schema changes, next to the file itself."""
    row = conn.execute("PRAGMA database_list").fetchone()
    if not row or not row[2]:
        return None
    src = Path(row[2])
    dest = src.with_name(f"{src.stem}.pre_migration_v{version}.bak")
    if dest.exists():
        return dest
    target = sqlite3.connect(dest)
    try:
        conn.backup(target)
    finally:
        target.close()
    return dest


def migrate(conn: sqlite3.Connection) -> int:
    """Applies the migrations not applied yet (`PRAGMA user_version` counts them); returns the version.

    A database that already holds data is copied first (`<name>.pre_migration_v<N>.bak`). A failed
    migration is rolled back and reported with its number; a file from a newer version is refused."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > len(MIGRATIONS):
        raise SchemaError(
            f"The database uses schema {version}, newer than this version of Honey Money ({len(MIGRATIONS)}). "
            "Update the application before opening it."
        )
    if version < len(MIGRATIONS):
        if version > 0:
            _pre_migration_copy(conn, version)
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            for n, script in enumerate(MIGRATIONS[version:], start=version + 1):
                try:
                    conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {n};\nCOMMIT;")
                except sqlite3.Error as exc:
                    if conn.in_transaction:
                        conn.rollback()
                    raise SchemaError(f"Migration {n} failed and was rolled back (schema stays at {n - 1}): {exc}") from exc
        finally:
            conn.execute("PRAGMA foreign_keys = ON")
        fk_errors = conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_errors:
            raise sqlite3.IntegrityError(f"Foreign key violations after migration: {[tuple(r) for r in fk_errors[:5]]}")
        try:
            from src.strategy_registry import sync_strategy_registry
            sync_strategy_registry(conn, commit=True)
        except Exception:
            pass
    return len(MIGRATIONS)


_MIGRATED_DBS: Dict[str, tuple] = {}


def reset_migration_cache() -> None:
    """Clear the per-process migration cache (e.g. after restoring a SQLite backup)."""
    _MIGRATED_DBS.clear()


def _db_identity(p: Path) -> Optional[tuple]:
    try:
        st = p.stat()
        return (st.st_ino, st.st_ctime_ns, st.st_size > 0)
    except OSError:
        return None


def connect(path: Optional[Path] = None) -> sqlite3.Connection:
    p = Path(path or db_path())
    p.parent.mkdir(parents=True, exist_ok=True)
    key = str(p.resolve())
    ident = _db_identity(p)
    already_migrated = bool(ident and ident[2] and _MIGRATED_DBS.get(key) == ident)

    conn = sqlite3.connect(p, timeout=120)      # another honey_money process may be writing
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if not already_migrated:
        try:
            # A second process can open a fresh database between two migration scripts.
            # Serialize the complete sequence, including the first switch to WAL.
            from src.paths import exclusive_access
            with exclusive_access(p.with_name(p.name + ".migration.lock")):
                conn.execute("PRAGMA journal_mode = WAL")
                migrate(conn)
        except BaseException:
            conn.close()
            raise
        new_ident = _db_identity(p)
        if new_ident and new_ident[2]:
            _MIGRATED_DBS[key] = new_ident
    return conn


def backup_bytes() -> bytes:
    """A consistent copy of data/federales.db (SQLite online backup, safe while other processes write)."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        dest_path = Path(tmp) / "federales.db"
        src, dest = connect(), sqlite3.connect(dest_path)
        try:
            src.backup(dest)
        finally:
            dest.close()
            src.close()
        return dest_path.read_bytes()


def upsert(conn: sqlite3.Connection, table: str, row: Dict[str, Any], keys: Iterable[str]) -> None:
    """Insert or replace one row (keys: the columns that identify it)."""
    row = {k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v) for k, v in row.items()}
    cols = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    updates = ", ".join(f"{c}=excluded.{c}" for c in row if c not in set(keys)) or f"{next(iter(keys))}=excluded.{next(iter(keys))}"
    conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks}) ON CONFLICT({', '.join(keys)}) DO UPDATE SET {updates}",
                 tuple(row.values()))
