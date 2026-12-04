# Changelog

## 2026-12-04 — Phase 3: one council agent end to end; Phase 5 verdict maths

**Council, Phase 3** (`services/council/`). Built and tested against a fake Claude API. No live call has been made, because no API key is set here.
- **Schemas** (`schemas.py`): the model writes only its judgement fields, through structured outputs. Code adds the agent, ISIN, date and round, and derives `rating_0_10`. Score, confidence and horizon ranges, and the 120-word thesis limit, are checked after parsing.
- **Data pack** (`datapack.py`): one canonical JSON per stock and date, hashed with SHA-256, stored once in `council_packs`, and kept under 60K tokens. When it is too big, news is trimmed first, then filings, then digests; if it still doesn't fit, the run is refused. It is point in time (strict cutoff at the end of the as-of day in IST). It holds:
  - 5 annual years and 8 quarters, in ₹ crore;
  - shareholding;
  - factor percentiles from the latest screen;
  - filings, documents, news, digests and governance events, each with its URL;
  - the management scorecard: targets come only from QUOTE_VERIFIED or HUMAN_REVIEWED rows stated on or before the as-of date, and code computes every actual and MET or MISSED outcome. A target restated in a later call is listed but counted once.
- **calc tool** (`tools/calc.py`): an AST whitelist over pack fields (+ − × ÷, pct_change, ratio, cagr, mean, median). It never calls `eval()`. Literals may only be powers of ten, or the years in cagr, so a calc can't launder an invented number. Every evaluation is logged with its id.
- **Validator** (`validator.py`): rules 1–5 at 0.5% tolerance, with Indian number formats (₹, Rs, INR, lakh, crore, bn, mn and Indian grouping). It exempts fiscal labels, dates, years and durations. A number from the web counts only if a page fetched in the same run contains it; search results are encrypted, so they can't back a number. Tested on 30 valid claims (30 pass) and 30 planted fakes (30 rejected).
- **Runner** (`agent.py`):
  - **Request:** model and effort come from config; JSON uses `output_config.format`; there is no forced tool choice and no temperature.
  - **Web tools:** web search and web fetch use the SPEC allowlist, plus the stock's `ir_domain`, with per-agent `max_uses`. Fetch runs without dynamic filtering so fetched text stays checkable.
  - **Caching and fallback:** the data pack has prompt caching. Opus and Sonnet get the server-side fallback; Haiku doesn't.
  - **Stop reasons:** `tool_use`, `pause_turn`, `refusal` and `max_tokens` are all handled.
  - **Validation retry:** a failed output is sent back once with its errors, then marked INVALID.
  - **Split mode:** if the API refuses citations together with structured output, the agent switches to two calls, research then formatting.
  - **Guards before every call:** a per-run, daily and monthly budget check using a worst-case estimate, and a 100K-token ceiling for Haiku.
- **Audit** (migration 0012): `council_packs`, `council_runs`, `council_calls`, `council_calc_calls` and `agent_outputs`. Triggers in the database refuse UPDATE, DELETE and TRUNCATE on all of these and on `llm_usage`. Each call row stores:
  - the prompt and schema hashes;
  - the requested and served models;
  - the raw response;
  - tokens, searches, fetches and cost.
  The pack is stored once and referenced by its hash.
- **Costs:** web searches are billed at $0.01 each. The per-run cap now counts what the run has already spent.
- **Prompt:** `agents/management_governance.md`.
- **CLI:** `make council ISIN=...` runs an agent. `make council ARGS="pack --isin ..."` builds a pack for free. `ir-domain` sets a stock's investor-relations site. `probe-tools` checks which web tool versions each model accepts; it uses free token counting, or tiny real calls with `--live`.

**Verdict maths, Phase 5** (`aggregate.py`), built early because it needs no API:
- Pure functions over the 5 analysts: v, C, D, K, Q, the action bands, allocation A and the advocate gap G.
- It reproduces all three SPEC worked examples to 2 decimals, and covers every SPEC edge case and band boundary.
- Line and branch coverage is 100%, and `make test` and CI now fail below that (`pytest-cov` added as a dev dependency).

**Tests:** 272 pytest (157 new: 79 validator, 19 data pack, 23 runner, 36 aggregate) and 10 vitest pass. Ruff, mypy strict, eslint and tsc are clean.

## 2026-12-04 — Upstox connector, review fixes, hardening

**Upstox connector (decision D1, free).** Verified against Upstox's docs and the live instrument files.
- **Security master** from the public instrument files: 5,545 active equities, live check on 4 Dec 2026, no manual downloads.
- **Daily and index candles** with the Analytics Token (no daily login).
- **Fundamentals:** income statement, balance sheet, cash flow and shareholding. Values are in ₹ crore and converted to paise; `available_from` is estimated and flagged (migration 0010).
- **Dividends and bonuses**, plus industry classification from the company profile.
- **Jobs:**
  - the nightly price job uses Upstox by default (`PRICE_SOURCE`) and refreshes the security master first;
  - a weekly fundamentals job runs on Saturdays at 07:30 IST;
  - new commands: `make ingest ARGS="security-master-upstox"` and `"fundamentals-upstox"`.
- **Not in the free data:** borrowings, capex, pledges and bank asset-quality ratios, so 10 of the 27 factors stay empty (see `docs/VENDORS.md`).

**Fixes from an independent correctness review:**
- **Percentile fallback:** a small industry's stocks are now ranked against their whole sector (or the whole universe), not only against each other.
- **Market cap and P/E:** share counts are scaled by later splits and bonuses, so market cap and P/E survive a bonus. P/E is now market cap ÷ TTM PAT; EPS growth uses adjusted EPS, or PAT growth when no EPS is available.
- **Total returns:** an action whose ex-date falls on a non-trading day is still applied.
- **Revenue YoY:** needs 8 consecutive quarters.
- **Point in time:** the boundary is strict, matching the SQL cutoff.
- **Interest cover:** a debt-free loss-maker scores 0, not 100.
- **Price gate:** a day with both NSE and BSE prices is counted once.
- **Budget caps:** batches still in flight count against the caps, and there is a new per-run cap, `BUDGET__PER_RUN_USD`, default $5 (migration 0011).
- **Quote check:** the stated unit must sit next to each target number, and numbers inside FY, Q or H labels are ignored.
- **URL fetching:** every redirect is re-checked against https, the rule-5 blocklist (including a trailing-dot host) and local or IP hosts; this now applies to news feeds too.
- **Job overlap:** price runs can't overlap (advisory lock), and the 23:30 screen waits for prices to finish.
- **Extraction retries:** only failed parts are resent, and every attempt keeps its own audit row.
- **Momentum:** still uses price returns. Recorded as a deviation in SPEC section 5.

**Security:**
- `autobahn` (a `kiteconnect` dependency) is forced to 26.11.2 to fix 3 known vulnerabilities.
- pip-audit and npm audit now report none.

## 2026-11-25 — Phase 2: factor engine, Screener, Weights Studio

- `services/factors/definitions.yaml`: 27 factors in 7 families, each with a formula, a direction and which stock types it applies to; the canonical fundamentals fields every vendor adapter must map to. `presets.yaml`: the SPEC's Safe, Balanced and Risky weights, default gates and agent weights.
- Scoring engine (`engine.py`, pure functions):
  - Gates run in two steps.
  - Percentiles rank within industry; with fewer than 10 stocks, within sector; then across the whole universe.
  - Values are winsorised at the 1st and 99th percentiles; ties share the average rank; lower-is-better factors are flipped.
  - Governance scores 0 or 100 directly.
  - The composite skips missing factors. Below 70% coverage a stock is marked thin data and left unranked.
  - Ranking is split from weighting, so a slider move costs about 70 ms on 5,500 stocks and a gate change about 400 ms.
- Factor computation (`compute.py`):
  - Prices, the Nifty 500 index and point-in-time fundamentals (`available_from` before the end of the as-of day; historical P/E uses each month-end's public figures).
  - Bank and NBFC ratios, and governance flags (missing until checked).
  - Results stored as screen runs.
- `make screen`; worker job at 23:30 IST; `make ingest ARGS="classification ..."`; securities gain industry, sector and financial type.
- API: `GET /scores`, `POST /scores/preview` (with move against a baseline), `/presets`, `/profiles`, `POST /screen/run`.
- Web:
  - `/screener`: TanStack Table v9 with sorting, search, paging and a passed-gates filter; family heat cells carry ▲ and ▼ as well as colour.
  - `/weights`: preset buttons, sliders, gates, agent weights, live top 20 with moves and timing, saved profiles, and a run-screen button.
- Deviation from SPEC, for review: lenders also skip FCF yield, ROCE and interest cover.
- New dependencies: `numpy`, `pyyaml`, `@tanstack/react-table`.

## 2026-11-25 — Phase 1b: management guidance; D1 and D5 decided (free options)

- Decisions recorded in `docs/VENDORS.md` and SPEC section 0:
  - D1: Upstox for prices, corporate actions and fundamentals (free); Kite kept as the fallback. The Upstox adapter is not built yet.
  - D5: no delisted-history source.
  - Benchmark: the approximate TRI.
  - Transcripts: PDFs the owner downloads.
- Migration 0008: documents, per-page text, `llm_usage` (cost ledger), `extraction_runs` (raw outputs kept) and `mgmt_guidance`.
- `make ingest ARGS="transcript ..."` stores a PDF's text page by page (pypdf). A single owner-supplied URL can be fetched, but never from nseindia.com, bseindia.com, screener.in or moneycontrol.com.
- Extraction: Claude Haiku 5.5 on the Batches API, with structured outputs, effort set from config, and no forced tool use or sampling parameters. It checks `stop_reason` and records the served model. The budget caps and kill switch are checked before anything is sent (`services/llm/costs.py`).
- Quote check: a row is QUOTE_VERIFIED only if its quote is found word for word in the stored text and contains the stated target. Otherwise it stays EXTRACTED with a flag. Tested with planted paraphrases and wrong numbers.
- Review:
  - API: `/guidance` and `/guidance/stats`, plus approve, reject and manual entry.
  - Screen: `/guidance` in the web app.
  - `usable_guidance()` returns only QUOTE_VERIFIED and HUMAN_REVIEWED rows.
  - Free manual path: `make guidance ARGS="pages ..."` then `add`.
- `docs/GUIDANCE.md` runbook. New dependencies: `anthropic`, `pypdf`.

## 2026-11-19 — Phase 1: data layer (code; real data not loaded yet)

- Migrations 0002–0007: securities and status history, watchlist, broker instruments, daily and index prices (integer paise), corporate actions, benchmark, point-in-time fundamentals (a CHECK enforces `available_from` >= period end), filings, news, broker sessions and alerts.
- Security master: imports the NSE main, NSE SME and BSE files the owner downloads, merges them by ISIN, marks delistings without deleting rows, and replaces the ASM/GSM lists with GSM taking precedence.
- Kite Connect: the manual daily login (`/kite/login`, `/kite/callback`, `/kite/status`), tokens kept on the server, rate-limited day candles for stocks and indices, idempotent upserts, and a full re-fetch when Kite re-adjusts past candles.
- Worker: price update at 18:30 IST on weekdays, retried hourly. It raises an alert when there is no Kite session and records the run as skipped at 23:00. `/alerts` lists open alerts.
- Corporate actions and total-return maths (unadjusted or split-adjusted prices), the Nifty 500 TRI import with a labelled approximate fallback, the fundamentals store with point-in-time reads and a call-budget calculator, filings storage, and RSS news (defusedxml, headlines and links only) with daily headline digests.
- Price gates (median traded value >= ₹5 crore over about 3 months, active, not GSM) in `services/factors/gates.py`.
- `make ingest ARGS="..."` CLI; `docs/DATA.md` (steps to load real data); `docs/VENDORS.md` (bake-off and the D1 recommendation).
- New dependencies: `kiteconnect`, `defusedxml`.

## 2026-11-19 — Phase 0: scaffold

- Docker Compose stack with four services: web (Next.js 16, :3000), api (FastAPI, :8000), worker (APScheduler) and db (Postgres 16). Ports bind to localhost only.
- `services/config.py`: settings from `.env`, including model IDs, per-agent effort levels and budget caps ($25/day, $300/month).
- Plain-SQL migrations in `db/migrations/`, applied in order by `services/migrate.py` under an advisory lock. First table: `job_runs`.
- API `GET /health` reports database status, the worker's last heartbeat, the mode and the kill switch. The worker writes a heartbeat every 60 s.
- Web: dark theme, navigation, disclaimer footer, the dashboard's live system status, and placeholders for every SPEC screen. `lib/format.ts` gives Indian digit grouping, lakh/crore labels and IST timestamps; `lib/isin.ts` validates ISIN check digits.
- Makefile: `dev`, `up`, `down`, `test`, `lint`, `fmt` and `migrate`. `ingest`, `screen`, `council` and `nightly` are stubs that exit with an error.
- Tooling: ruff, mypy (strict), pytest with Postgres integration tests in throwaway schemas, ESLint, tsc and vitest. GitHub Actions runs all of them.
- Optional `EXTRA_CA_CERT_FILE` for image builds behind a TLS-intercepting proxy.

## 2026-11-18 — Spec v2

- docs/SPEC.md v2 supersedes v1. Section 0 lists every change and the five open decisions (D1–D5).
- CLAUDE.md added at the repo root. New rules: analysts-only verdict maths, never automate the Kite login, guidance data must be quote-verified, and the Claude API rules.
- No code yet. Phase 0 (scaffold) is next.
