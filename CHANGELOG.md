# Changelog

## 2026-12-21 — Daily database backups, restore check and staleness alert

There was no backup of any kind. The track record needs about 24 months of data and the audit trail can't be recreated, and both lived in one Postgres volume.

- **Compose service `backup`** (`postgres:16-alpine`, so `pg_dump` matches the server): runs `db/backup/backup.sh` daily at 07:15 IST.
  - Writes a custom-format dump to `./backups`, reads it back with `pg_restore --list` before it counts, and writes a `job_runs` row.
  - Keeps 14 dailies and 24 monthlies.
- **`make backup`**, **`make restore-check FILE=...`** and **`make restore FILE=... CONFIRM=yes`**:
  - `restore-check` restores into a throwaway database, compares row counts with the live one, and drops it.
  - `restore` stops the services, recreates the database, runs migrate to re-apply grants, and restarts them. It refuses without `CONFIRM=yes`.
- **"Backups stopped" alert:** the worker checks at 09:05 IST and alerts when no backup has succeeded for 36 hours, with the last failure's reason.
- **Checked for real:**
  - The cron entrypoint ran in the actual `postgres:16-alpine` image and wrote a verified dump.
  - pytest runs all three scripts against Postgres. A restore brings rows back with the audit tables still append-only; rotation, failure handling and the alert are covered.
- **Client tools must match the server's major version.** CI's first run caught it: `pg_dump` 17 writes a `transaction_timeout` setting that Postgres 16 rejects on restore. The scripts run in the matching image via `make`, and their tests skip where the host's tools differ, as on CI runners.
- **Flag:** `./backups` is on the same disk as the database. Copy it off the machine.

## 2026-12-16 — Money-path fixes from an independent review

An independent review of the code that spends money (budget caps, holds, the batch gateway, the agent loop, the queue) found five bugs. Each let real spend escape the caps or block re-runs. None had cost anything: there have been no live runs.

1. **Unpriced served model** (`costs.priced_model`): a billed call answered by a model with no configured price raised KeyError. The call went unrecorded, its hold was released at $0, and the agent crashed. The same happened in `reconcile_orphans`. Now a dated snapshot ID is priced as its base model, then the requested model, then the dearest configured one, with a warning logged.
2. **Timeouts** (`agent._send`): a timed-out or dropped standard call was booked at $0, though the API may have run and billed it once per SDK attempt. It is now booked at (1 + `COUNCIL__API_MAX_RETRIES`) × its estimate, in an `llm_usage` row whose purpose ends in `:unconfirmed`, so the caps count it. The council clients take their retry count from the same setting (default 2).
3. **Closing the gateway with batches in flight** (`BatchGateway.close`): their calls were handed back without a batch hold, so whatever they billed afterwards was invisible to the caps until the next night. `close()` now holds each in-flight batch's estimate, as giving up on a batch already did.
4. **Giving up on a batch whose bookkeeping failed** (`BatchGateway._hold_batch`): its hold came from its `council_batches` row, so with no row it held nothing and reconcile never found it. The row is now written from the calls' holds, and the hold placed.
5. **Stuck 'running' re-runs** (`queue.run_queue`): a request whose run could not start, for example with no database connection, stayed 'running'. The one-open-request rule then refused every re-run of that stock until a worker restart three hours later. It is now marked failed at once, and on-demand requests running over 2 hours are cleared every minute; nightly ones are left alone.

**Tests:** 9 new, one per fix plus the pricing and ledger helpers.

## 2026-12-16 — DNS-rebinding guard on the API and the web app

- **The gap:** neither the API nor the web app has a login. Both listen on 127.0.0.1 only, which keeps the network out but not a web page in your own browser. With DNS rebinding, a page re-points its domain at 127.0.0.1 and then calls them as same-origin. Neither checked the Host header, so such a page could queue paid council runs (within the caps), turn off a kill switch set in Settings, and read the audit log.
- **The fix:**
  - The API refuses any Host but `localhost`, `127.0.0.1`, `[::1]` and `api` (its compose name), with 400. This uses Starlette's `TrustedHostMiddleware` and `API_ALLOWED_HOSTS`.
  - The web app refuses any other Host with 403 in `proxy.ts`, before every route, static files and server actions included (`WEB_ALLOWED_HOSTS`).
  - A browser check against a production build: local names 200; `evil.example` 403 for pages, static files and server-action POSTs.
- **Tests:** 5 pytest and 3 vitest. The API test clients now address `http://localhost`.

## 2026-12-16 — Haiku 5.5 token estimates, and a free calibration command

- **Pricing checked:** every configured price matches Anthropic's model notes (Opus 5.5, Sonnet 5.5, Haiku 5.5 short and long context, cache writes at 1.25× and 2×, the 50% batch discount). No change.
- **Haiku 5.5's tokenizer counts about 30% more tokens** than the 3-characters-per-token rule assumed. The pre-call estimates behind the CLAUDE.md 100K Haiku ceiling, budget holds and guidance chunking could therefore under-count. A prompt could reach the 5× long-context rate, or break the 100K rule, while the estimate said it was under.
  - Estimates now use a per-model ratio (`settings.tokens`): 2.3 for Haiku 5.5 (3 ÷ 1.3) and 3 for the rest.
  - Guidance transcripts split into more chunks; none are cut.
  - The data-pack cap is unchanged; each agent's own estimate guards its model.
- **`make council ARGS="count-tokens --isin ..."`** (free) measures characters per token on a real pack and an agent prompt with the API's token counter. It flags any ratio that under-counts and prints the `.env` line to fix it.
- **Tests:** 3 new; a Haiku prompt the old ratio would have sent is now refused before the call.

## 2026-12-15 — Fix: a verdict counted on two evaluation dates; measured run times

- **Bug, forward evaluation:** a verdict made on one month's decision day was still under 31 days old at the next and counted again. It repeated the same C on two dates, which inflated the sample and overstated the IC t-statistics of the primary test. On a full-size run, 840 verdicts made 1,251 observations. Now a verdict counts only if it was issued after the previous evaluation's decision close, so 840 verdicts make 840 observations. There is a regression test, and `make bench` asserts it on every run.
- **Root cause:** the end-to-end test re-ran every stock every month, so the latest verdict was always fresh and the overlap never showed. My Phase 7 note that "a verdict counts on at most one evaluation date" was wrong until this fix.
- **`make bench`** (`scripts/bench_scale.py`): builds a throwaway schema with a full-size synthetic universe (5,470 stocks, 2,600 past the gates, 70 verdicts a month). It times the screen, backtest, track record, analog and dashboard queries, then drops the schema.
  - Measured here: screen 10 s, 12-month backtest 2 minutes (peak 0.75 GB), track record 4.5 s, analog 0.3 s, dashboard queries under 5 ms.
  - The 60-month Saturday backtest should take about 10–20 minutes. This replaces the "runtime unmeasured" flag.

## 2026-12-15 — Dashboard panels and verdict alerts

The last screen the spec lists that wasn't built (section 8). No LLM calls.

- **Markets:**
  - Nifty 50 and Nifty 500 tiles, with 1-day, 1-month and 1-year price-index moves.
  - A sector heatmap of the 12 sector indices' day move, best first. It uses a diverging blue/red pair with a gray midpoint, three steps each way, computed by mixing the reference dark-mode blue and red with the neutral. Lightness rises step by step on each arm, the label ink clears 4.5:1 on every fill, and each tile prints its move and 1-month change.
- **Today's verdicts:** the latest night's verdicts by conviction (a same-day re-run replaces the earlier one), with K, Q, a watchlist mark and the disclaimer.
- **Watchlist changes:** each watchlist stock's latest verdict beside its previous one, with the change in C, and flips marked.
- **Alerts:** `rating_flip` (bullish against bearish) and `no_consensus`, raised after every nightly and on-demand run (`services/dashboard.verdict_alerts`). They close when the latest night has none. A failure here never fails the run.
- **API:** `GET /dashboard`.
- **Tests:** 8 pytest and 4 vitest. A browser check against a seeded database showed no console errors and no horizontal scroll at phone width.

## 2026-12-15 — Phase 7: track record and calibration

Built and tested on the synthetic market with seeded verdicts. Phase 7 makes no LLM call. Until real verdicts exist and finish their first month, `/track-record` will show 0 of 24 dates.

- **Forward evaluation** (`services/backtest/forward.py`, `make track-record`, worker daily at 07:30 IST):
  - One observation per (ISIN, evaluation date): the latest valid verdict as of the previous close (at most 31 days old, written before the 09:15 open), with S from the screen of the same close.
  - Entry at the next open; 1-month (primary) and 3-month (secondary) net total returns and excess over the Nifty 500 TRI.
  - Reports, per date and pooled:
    - Spearman IC of C and of S on the same names, with the paired t (Newey-West, lag 2, at 3 months);
    - equal-weight BUY + ACCUMULATE, top-50 factor and TRI baskets;
    - hit rate and excess by action band;
    - the Brier score of Q against a base-rate forecast;
    - pooled logistic calibration of analyst confidence (per analyst after 300 outcomes, reported only);
    - ablations: council off, drop each analyst, advocates voting, Round 1 only;
    - the date count against the 24-date bar, with the 12-date stop rule.
- **Factor backtest** (`services/backtest/factor.py`, `make backtest`, worker Saturdays at 08:00 IST):
  - Monthly screens recomputed as of each previous close, with status and surveillance as they were then (`compute_screen(point_in_time_status=True)`).
  - Deciles of S held 1, 3 and 6 months, net of brokerage, STT and 0.2% slippage per side, against the TRI.
  - Rolling 12-month top-versus-bottom windows against the 60% bar.
  - Every run carries a survivorship label (D5).
- **Historical analog** on the Stock Council verdict card: the stock's decile, and the 6-month median and IQR of excess return for that decile, with the 3-month median and the backtest's caveats.
- **Maths** (`services/backtest/stats.py`, `returns.py`):
  - rank IC with average ties, the paired t, Newey-West, logistic IRLS, Brier and reliability bins;
  - the cost model, the evaluation calendar and total returns entered at the open.
  - `aggregate.ablation_conviction` computes C over any member set for the ablations; it never sets an action, and `aggregate.py` stays at 100% branch coverage.
- **Storage** (migration 0016): `backtest_runs` and `backtest_observations`, `track_record_runs` and `track_record_observations`. These are derived tables, not audit, and old runs are pruned.
- **API:** `GET /track-record`, `/track-record/observations` (filters and paging), `/backtest`, `/backtest/analog/{isin}`.
- **Web:** `/track-record`, which shows the date bar, the primary test, per-date ICs and baskets, bands, calibration, ablations, every verdict with what happened next, and the factor backtest. The disclaimer is shown.
- `services/factors/profiles.screen_profile` is shared by the nightly list, the backtest and the forward evaluation.
- **Config:** `TRACK_RECORD__*` (costs, minimum names, verdict age, date bar, schedule, backtest months).
- **Tests:**
  - 465 pytest pass, 48 of them new: 17 maths, 9 backtest, 13 forward evaluation, 3 API, 4 ablation, 2 worker. The new integration tests also pass as `nivesh_app`.
  - 38 vitest pass, 8 new.
  - A browser check against a seeded database found 74px of horizontal scroll at phone width, which is now fixed, and no console errors.
- **Flags:**
  - Survivorship bias, because there is no delisted history.
  - Industry, sector and lender type are today's values, not point in time.
  - Backtest runtime on the real universe is unmeasured.
  - Brokerage defaults to Zerodha's nil delivery rate.

## 2026-12-15 — Phase 6: nightly pipeline, cost caps, audit

Built and tested against a fake Claude API and a fake Batches API. No live call has been made, because no API key is set here.

- **Nightly pipeline** (`services/worker/nightly.py`, `make nightly`, worker on weekdays at 23:15 IST):
  - Steps: token check → prices → news → screen → council list → admission → council on the Batches API, each recorded in `nightly_runs`.
  - Skipped with a `nightly_skipped` alert when Kite (or the Upstox token) isn't valid or the day's prices failed. Paused quietly from Settings.
  - Council list: the watchlist, then stocks with a material filing in the last 30 hours, then the top 50 of the screen. Stocks with a verdict today are dropped; capped at 80.
  - Admission: as many stocks as 90% of the day's and month's remaining room covers, at $0.60 a stock until 10 batch runs give a measured mean. The rest are deferred with a `cost_cap_hit` alert.
  - `--dry-run` lists and admits for free; `--standard` skips batching.
- **Batch gateway** (`services/council/batch.py`):
  - Every stock's agent loop shares one stream of Message Batches. Calls gather into a batch, and each result goes back to the thread that asked, so Round 1, the verifier, Rounds 2 and 3 and the Chair all batch.
  - The pack cache uses the 1-hour lifetime.
  - At 06:00 IST, unsubmitted calls go to the standard API and batches in flight are cancelled; handed-back calls are resent after a fresh budget check.
  - `invalid_request_error` fails the agent like a 400; expired or errored results are resent.
  - A batch whose results can't be read, or whose API is unreachable after the deadline, is given up on, with a hold for its full estimate. `reconcile_orphans` later records what it billed (skipping results already used) and releases the hold. The same path settles a crashed run's batches.
- **Budget** (`services/llm/costs.py`, migration 0015):
  - Every call reserves its worst case in `llm_holds` under an advisory lock, so concurrent runs and processes see each other's spend in flight.
  - Caps in `.env` are ceilings; Settings can only lower them. The kill switch is on if `.env` or Settings says so.
  - The first refusal aborts the run with no verdict. How each run ended goes to `council_run_outcomes` (append-only).
  - 1-hour cache writes are priced at 2×.
- **Append-only at the database level:**
  - Migrations create `nivesh_app` and revoke UPDATE, DELETE and TRUNCATE on every audit table, plus writes on `schema_migrations`.
  - The api and worker now run as the login role `nivesh_svc`, and migrations run as the owner (`MIGRATION_DATABASE_URL`).
  - `make test-role` runs the suite as the restricted role.
- **Queue** (`services/worker/queue.py`): on-demand re-runs from the UI or CLI, one open request per stock, run every minute on the standard API. The kill switch leaves them queued, and stale work is marked failed at startup.
- **API:**
  - `/runs/queue` (list; POST to re-run), `/runs/nightly` and `/runs/nightly/{id}`, `/runs/{id}/calls`.
  - `/audit/runs`, `/audit/runs/{id}` and `/audit/runs/{id}/export`, all read only.
  - `/settings`, with PUT `kill-switch`, `caps` and `nightly`, every change logged to `settings_events`.
  - `/watchlist` (GET, PUT, DELETE).
  - `/health` reports the effective kill switch.
- **Web:**
  - `/runs`: queue, nightly runs, per-round and per-call detail, re-run form.
  - `/audit`: completeness check, hashes, models, raw outputs, labels, calc calls, JSON export.
  - `/settings`: kill switch, caps, nightly capacity and pause, schedules, Connect Kite, keys set or not, change log.
  - Dashboard: alerts, Connect Kite banner, last nightly run.
  - The Stock Council page's Re-run and Watchlist buttons now work.
- **Fixes found while testing:**
  - The council list filtered `status = 'active'` against an upper-case column.
  - A failed batch bookkeeping insert could strand the calls of a second chunk.
  - Unreadable batch results were retried until the deadline with no cap.
- **Tests:**
  - 417 pytest pass, 50 of them new: 16 batch gateway, 14 nightly and queue, 11 Phase 6 API, 7 budget, 2 database role.
  - The whole suite also passes as `nivesh_app` (`make test-role`).
  - 30 vitest pass, 9 new.
  - `aggregate.py` stays at 100% branch coverage.
  - Ruff, mypy strict, eslint, tsc and `next build` are clean.
  - A Playwright check against a seeded database, with the API running as `nivesh_svc`, drove the kill switch, caps (lowering and the over-ceiling refusal), re-run and duplicate refusal, the watchlist toggle and the audit export, with no console errors and no overflow at phone width.
- **Flag:** at the default $25-a-day cap, about 37 stocks fit a night at the $0.60 estimate; 70 need about $47 a day. See SPEC Phase 6, as built.

## 2026-12-08 — Phase 5: verifier, debate, Chair, verdict and the Stock Council page

Built and tested against a fake Claude API. No live call has been made, because no API key is set here.

- **Verifier** (`verifier.py`):
  - Labels each key point and rebuttal verified, unverified or false.
  - Code resolves the evidence first: pack values, calc and DCF records, and page text near the claim's numbers.
  - Code labels without the model where it can: no evidence gives unverified; an unchanged point keeps its label; a failed or still-malformed reply gives unverified.
  - Up to 30 claims per call. Runs after every round.
- **Round 2** (`debate.py`): cross-examination with peers labelled A–F.
  - The labels are shuffled per viewer and stored.
  - Each rebuttal names a peer's Round 1 point by number.
  - Forced advocate dissent against the analysts' majority, on its two strongest claims. A reply that skips them is sent back once.
- **Round 3:** runs when D over the analysts is above 35 after Round 2. It covers only the three most-rebutted analyst claims, and rebutting anything else is sent back.
- **Both debate rounds:** fetch but no search; Round 1 calc and DCF ids stay citable; a score change needs a number-checked reason.
- **Chair** (`chair.py`): the summary must name the computed action, and every number must be in the verdict or in the number-checked parts of the agents' outputs (not `would_change_my_mind` or `risks`). It is sent back once; after that the verdict is stored without a summary. The Chair no longer writes the disclaimer; the page shows it.
- **Orchestrator** (`orchestrator.py`):
  - Order of a run: Round 1 → verifier → Round 2 → verifier → interim verdict → Round 3 if D > 35 → verifier → final verdict → Chair → one verdict row.
  - An agent whose Round 2 reply fails keeps its Round 1 output.
  - Weights come from presets.yaml or a saved profile.
- **`aggregate.flip_points`:** the band edges C would have to cross, for "what would flip it". Display only; the action still comes from `action_for`.
- **Audit** (migration 0014): `council_verdicts`, `council_claim_labels` and `council_peer_labels`, all append-only with triggers. The verdict row stores D and C after Round 2 and the contested claims.
- **API:** `GET /council/{isin}/latest` and `GET /council/runs/{run_id}` (`view.py`). Read only. Every number comes from a stored row, and rebuttals are resolved to the claims they attack.
- **Stock Council page** (`/stock/[isin]`), per the wireframe:
  - header with price, 1D and 1Y moves, and the composite;
  - verdict card with the Chair summary;
  - analysts and advocates in separate lists, each with its R1→R2→R3 moves and expandable detail;
  - six tabs: Debate timeline (each rebuttal, its verifier label and the score change), Evidence, Peers, Management, News, Financials;
  - top 3 bull and bear points, what would flip it, the Chair's dissent note, the disclaimer, the audit ID, and models and prompt hashes;
  - Re-run and Watchlist disabled until Phase 6;
  - the Screener links each stock to its page.
- **CLI:** `make council ISIN=...` now runs the full council (`--max-round`, `--profile`); the old Round 1-only command is `round1`.
- **Tidy-ups:**
  - The disclaimer has one Python constant (`schemas.DISCLAIMER`), and a test checks the web copy word for word.
  - Synthetic test ISINs now carry valid check digits.
- **Tests:**
  - 367 pytest pass, 42 of them new: 20 debate, Chair and full-run, 10 verifier, 8 flip-point, 4 API.
  - 21 vitest pass, 11 new.
  - `aggregate.py` stays at 100% branch coverage.
  - Ruff, mypy strict, eslint, tsc and `next build` are clean.
  - A Playwright check against a seeded database and the real API found:
    - all six tabs render their content, with no console errors;
    - every coloured score carries ▲ or ▼;
    - on a phone, the agent strip scrolls sideways with no page overflow;
    - earlier runs, invalid ISINs and stocks with no verdict are handled.

## 2026-12-08 — Phase 4: all seven agents, Round 1 in parallel, valuation tools, eval

Built and tested against a fake Claude API. No live call has been made, because no API key is set here; the measured numbers for SPEC section 12 come from the owner's first `eval` run.

- **Prompts** (`services/council/agents/`): Risk-On Advocate, Capital Preserver, Deep Reasoner, News & Catalyst, Company & Peers, Industry & Macro, plus `verifier.md` and `chair.md` for Phase 5. Management & Governance is rewritten to its lens only. The evidence, units and output rules all seven share now live once in `_rules.md`, appended to each council prompt; the logged prompt hash covers the composed text.
- **Data pack v2** (`context.py`, `periods.py`, `datapack.py`):
  - peers: up to 5 from the same industry (the sector when the industry has fewer than 3), nearest in market cap, with growth, margins, returns and valuation;
  - industry aggregates: medians, breadth, and 8 quarters of aggregate EBITDA margin and same-company revenue growth;
  - base rates: how many screened companies reached each 3-year growth level;
  - index returns, and a calendar of corporate actions and the next results due date (SEBI LODR: 45 days, 60 for the year-end quarter);
  - free cash flow per year, and P/E on TTM and the latest fiscal year.
  All of it is point in time and checked in tests against independent SQL.
- **Valuation tools** (`tools/dcf.py`): reverse DCF, bull/base/bear scenarios and reverse P/B, exposed with calc to the Deep Reasoner only. Facts come only from pack fields; assumptions are bounded and recorded as assumptions. Scenario probabilities must sum to 1. Results get `dcf_N` ids.
- **Validator:** the Deep Reasoner must cite a `dcf_N` result whenever the pack allows a DCF. Scenario theses are number-checked.
- **Runner** (`agent.py`): Round 1 runs all seven agents at once (`COUNCIL__PARALLEL_AGENTS`, default 7), blind, with results in the order asked for. Each call reserves its worst-case cost under a lock, so concurrent calls can't jointly pass a budget cap. The Deep Reasoner gets 32K `max_tokens` (thinking included); the rest keep 16K. Thinking tokens, call latency and agent time are recorded.
- **Audit** (migration 0013): `thinking_tokens` and `latency_ms` on `council_calls`; `tool` and `outputs` on `council_calc_calls`; `elapsed_ms` on `agent_outputs`. The append-only triggers still apply.
- **Eval** (`eval.py`, `eval_stocks.yaml`): `make council ARGS="eval --yes"` runs 10 fixed NSE symbols through Round 1. It writes a report with per-agent scores, invalid rate, input, cache-read, output and thinking tokens, searches, fetches, cost, time and served model, plus a seeded, agent-balanced sample of 20 outputs for the lens check. Without `--yes` it stops before spending. It stops early if an agent hits a budget cap.
- **CLI:** `run` now defaults to all seven agents (`--agent` picks), and prints tokens, thinking, searches and time per agent.
- **Tests:** 325 pytest (53 new: 28 valuation and rule 5, 8 data pack, 10 runner, 7 eval) and 10 vitest pass. The new runner tests prove all seven calls are in flight at once (a 7-party barrier), and that a cap covering any one call but not seven at once stops some agents. A test also checks that every pack path the prompts name exists in a built pack. Ruff, mypy strict, eslint and tsc are clean. The shared fake Claude API moved to `tests/fake_claude.py`.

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
