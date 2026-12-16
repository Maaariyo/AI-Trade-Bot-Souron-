# Data vendors: Phase 1 bake-off

19 Nov 2026 · Full notes with every source: [vendor-research-2026-11-19.md](vendor-research-2026-11-19.md)

**How far to trust this:** every finding comes from web-search summaries of the cited pages, not from reading the pages. This build session's network blocked kite.trade and support.zerodha.com. Before paying for anything, open the cited pages yourself and check the rows marked ⚠. Nothing was signed up for or paid for.

## Decision: free options (owner, 25 Nov 2026)

| Job | Choice | Cost | Consequence |
| --- | --- | --- | --- |
| Prices and index candles | **Upstox**, read-only Analytics Token | Free | No daily login. **Built (Dec 2026)**; Kite stays as the fallback (`PRICE_SOURCE=kite`) |
| Corporate actions | **Upstox** corporate-actions API, keyed by ISIN | Free | Same adapter |
| Fundamentals | **Upstox** Company Fundamentals API | Free | It has no filing dates, so `available_from` must be estimated from SEBI's results deadlines: 45 days after quarters 1–3, 60 days after the financial year. These rows are flagged as estimated. A company that files late would leak a few days of look-ahead into backtests |
| Delisted history (D5) | **None** | Free | No free licensed source exists. Every backtest is labelled as carrying survivorship bias |
| Benchmark | **Approximate TRI** (Nifty 500 price index + dividend yield ÷ 12) | Free | Labelled "approx. TRI" everywhere. Email indices@nse.co.in about the licensed series |
| Transcripts for Phase 1b | **PDFs you download yourself** from company or exchange sites | Free | Loaded with `make ingest ARGS="transcript ..."` |
| Guidance extraction (Phase 1b) | **Claude Haiku 5.5 on the Batches API**, plus a free manual path | Under ₹0.25 per transcript; the only paid step | Capped by the budget settings. You can also enter rows by hand at no cost |

## Upstox: verified (4 Dec 2026)

Checked against Upstox's developer documentation and the live instrument files from this build environment.

| What | Verified fact |
| --- | --- |
| Token | The Analytics Token is free, read-only and valid for 1 year, with one per account and no authorization redirect. It covers Historical Data, Market Quote, Fundamentals and more, with no static IP needed |
| Rate limits | Standard APIs allow 50/s, 500/min and 2,000 per 30 min. The app uses 1/s, so a nightly refresh of about 5,500 stocks takes about 90 minutes |
| Daily candles | `GET /v3/historical-candle/{instrument_key}/days/1/{to}/{from}`. History goes back to Jan 2000, up to 10 years per request. Rows are `[timestamp+05:30, open, high, low, close, volume, oi]` |
| Instruments | Public gzip JSON (`NSE.json.gz`, `BSE.json.gz`, `suspended-instrument.json.gz`) with `isin`, `trading_symbol`, `exchange_token`, and `instrument_type`, which is the NSE series or BSE group. Equity key: `NSE_EQ\|<ISIN>`. Indices: `NSE_INDEX\|Nifty 500` and the sector indices |
| Security master | Built from these files: **5,545 active equities** on 4 Dec 2026 (NSE main 2,638, NSE SME 582, BSE 4,831, both 2,506). No manual exchange downloads needed |
| Fundamentals | `/v2/fundamentals/{isin}/income-statement` (quarterly or yearly), `balance-sheet`, `cash-flow`, `share-holdings`, `corporate-actions` and `company-profile`. Values are in ₹ crore, periods are labelled like "Mar 2026", and **there are no filing dates** |

**What the free fundamentals cover.** Filled: revenue, operating profit (used as EBITDA), PAT, net worth (assets minus liabilities), CFO, cash, promoter, FII and DII holdings, dividends, bonuses, and the industry from the company profile. **Not available**, so these factors stay empty: borrowings (debt/equity, EV/EBITDA, ROCE, interest cover), capex (FCF yield), promoter pledges, and bank asset-quality ratios (GNPA, NNPA, CASA, CAR, credit cost). In total, 17 of the 27 factors can be computed from free data.

**Data handling, and why:**
- **Unadjusted EPS:** Upstox EPS history is not adjusted for bonuses (Reliance FY23 ₹98.59, FY25 ₹51.47 after a 1:1 bonus). The app therefore computes P/E as market cap ÷ TTM PAT and scales share counts by later bonuses and splits.
- **No filing dates:** `available_from` is estimated from SEBI's deadlines (results +45 days, or +60 for March; shareholding +21) and flagged `available_from_estimated`.
- **Splits:** the ratio format for splits is undocumented, so splits are skipped rather than guessed. Candles are already split-adjusted.

## Scores against the six SPEC criteria

✓ yes · ◐ partial · ✗ no · ? unknown

| Vendor | 1. Adjusted EOD, all NSE + BSE | 2. Dividends and corporate actions | 3. Delisted history | 4. Runs unattended | 5. Personal-use licence | 6. `available_from` on fundamentals | Price a month |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Zerodha Kite Connect | ◐ splits and bonuses adjusted, no unadjusted series | ✗ | ✗ | ✗ daily manual login | ◐ personal only, no redistribution | ✗ no fundamentals | ₹500 per app |
| Upstox API | ✓ day candles from 2000, adjusted per staff ⚠ | ✓ API keyed by ISIN (since 11 May 2026) | ✗ | ✓ 1-year read-only Analytics Token | ◐ personal OK per staff ⚠ | ✗ no filing dates found | Free |
| Tapetide | ◐ split/bonus factors; not total return | ✓ events endpoint | ◐ per-day status flag only | ✓ static token | ? no terms found ⚠ | ✓ but estimated before about Sep 2024 | ₹1,499 Pro+ ⚠ (vendor's own page) |
| EODHD | ◐ NSE yes, BSE unconfirmed; `adjusted_close` includes dividends | ✓ dividends and splits endpoints | ✓ 940 delisted NSE tickers | ✓ static token | ✓ personal, single user | ✗ no filing dates for India | $19.99 EOD; $79.98 with fundamentals |
| Dhan | ◐ adjusted for splits and bonuses | ✗ (official) | ? | ◐ token via PIN + TOTP | ? | ✗ | ₹499 + GST |
| TrueData | ◐ NSE; BSE unclear | ◐ separate APIs | ? | ◐ password login in code | ✓ personal only | ? | Quote-based |
| IndianAPI.in, Angel One, ICICI Breeze, Global Datafeeds | Mostly unknown or weak; see the full notes | | | | | | |

## Kite facts that change the build

1. **The login really is manual, every day.** The access token expires at 06:00 IST. Zerodha staff say a daily manual login is an exchange requirement and they don't support automating it. The app follows this rule (CLAUDE.md non-negotiable 5).
2. **Kite rewrites past candles.** Day candles are adjusted for splits and bonuses after the fact, and no unadjusted series exists. Stored history would go stale after every split. **The price ingest now handles this:** every fetch overlaps the last stored day, and if that close has moved by more than 0.2%, the stock's whole history is fetched again.
3. **Dividend adjustment is disputed ⚠.** A Sep 2026 forum answer says candles are also adjusted for dividends above 2%; older staff answers say dividends are never adjusted. If the newer answer is right, adding those dividends back for total returns would count them twice. Resolve this before Phase 7.
4. **No ISIN in the instruments dump.** The app maps Kite instruments to ISINs through the security master: NSE by symbol, BSE by scrip code.
5. **The limit is 3 requests a second with no daily cap, and at most 2,000 days per day-candle request.** These match the defaults in `services/config.py`.
6. **SEBI's retail algo framework changes nothing for data-only use.** The static-IP check applies only to order endpoints.

## Benchmark

**No vendor was confirmed to serve the Nifty 500 TRI.** niftyindices.com has a Total Returns Index section, but Nifty 500 TRI couldn't be confirmed there. NSE Indices' disclaimer says use of its index data requires a licence, and no personal-use exception was found. **Action for you:** email indices@nse.co.in asking for Nifty 500 TRI for personal, non-redistributed research, and its cost. Until then, use the labelled approximate fallback (`docs/DATA.md` step 5).

## Recommendation for D1 (your decision)

I recommend splitting by job rather than buying one vendor:

| Job | Recommended | Why | Monthly cost |
| --- | --- | --- | --- |
| Nightly prices and corporate actions | **Upstox**, if its terms check out | No daily login, ISIN in the instruments list, corporate actions by ISIN, free | ₹0 (needs an Upstox account) |
| Delisted history for the backtest (D5) | **EODHD EOD plan** | The only vendor with documented delisted NSE history, plus dividends and splits | $19.99 (about ₹1,700); could be a one-time backfill month |
| Point-in-time fundamentals | **Tapetide** | The only vendor with `available_from` | ₹1,499 (Pro+, unconfirmed) |
| Fallback for prices | **Kite**, already built | Works today if you accept the daily login | ₹500 |

Against Kite-only (₹500 plus Tapetide ₹1,499), this costs roughly ₹1,200 more a month while EODHD runs, and removes the daily login. If you'd rather not open an Upstox account, keep Kite. It works now; the cost is the 2FA login every weekday.

**Check before paying:**
- **Upstox:** the API terms and whether its candles include dividends.
- **Tapetide:**
  - its data licence;
  - whether a bulk endpoint exists. Pro+ allows 2,500 calls a day, and the gated universe times endpoints may exceed that (`make ingest ARGS="gates"` prints the monthly figure);
  - how much of the history before Sep 2024 is estimated.
- **EODHD:** BSE coverage, and how it handles bonuses and rights for Indian stocks.

## What is built against this

- **Kite** adapter for prices and index candles, with the daily-login flow, alerts and the re-adjustment re-fetch.
- **Vendor-neutral CSV imports** for corporate actions, fundamentals and the TRI, so any vendor's export loads today.
- **Upstox, EODHD and Tapetide** adapters come after you decide D1. Each is a new class behind the interfaces in `services/ingest/`; the tables don't change.

## Claude web tools by model (Phase 3)

The Phase 3 done-when asks which web search and web fetch versions Haiku 5.5 accepts.

**What Anthropic's docs say (read 4 Dec 2026):**
- Haiku 5.5 is listed as supported for web search and web fetch.
- The dynamic-filtering versions (`web_search_20260209`, `web_fetch_20260209`) are documented for "Claude 4.6 and later models".
- The newest versions are `web_search_20260318`, which adds `response_inclusion`, and `web_fetch_20260318`.

**What the config uses:** `council.web_tools` puts all three models on `web_search_20260209` and `web_fetch_20260209`. Web fetch is sent with `allowed_callers: ["direct"]`, which turns dynamic filtering off for fetch. That keeps the fetched text in the response, so the validator can check numbers against it.

**Not yet verified live.** There is no API key in the build environment. To check, run this once with your key in `.env`:

```bash
make council ARGS="probe-tools"          # free: count_tokens per model and version
make council ARGS="probe-tools --live"   # optional: one tiny real call per pair, budget-checked
```

Paste the table here. If a model refuses a version, set it in `COUNCIL__WEB_TOOLS` or in `services/config.py`.

| Model | web_search | web_fetch | Checked |
| --- | --- | --- | --- |
| claude-haiku-5-5 | 20260209 (expected) | 20260209 (expected) | pending: owner's probe |
| claude-sonnet-5-5 | 20260209 (expected) | 20260209 (expected) | pending: owner's probe |
| claude-opus-5-5 | 20260209 (expected) | 20260209 (expected) | pending: owner's probe |

**Known API constraints the runner handles:**
- **Citations:** web search always returns citations, and the API refuses citations together with `output_config.format`. When that happens, the runner switches to split mode: research with the tools, then a formatting call with the schema and only `calc`.
- **Server-side fallback:** not offered on Haiku 5.5 or on the Batches API.
- **PDF size:** `max_content_tokens` doesn't cap PDFs. A large fetched PDF could push a Haiku prompt towards 100K tokens. The pre-call estimate guards the request, not the fetched result.
- **Haiku 5.5's tokenizer:** per Anthropic's model notes (read 16 Dec 2026), it counts the same text as about 30% more tokens than Haiku 4.5. Above 100K prompt tokens Haiku costs 5× ($0.50 / $2.50 per million instead of $0.10 / $0.50).
  - The pre-call estimates (the CLAUDE.md 100K ceiling, budget holds, guidance chunking) used 3 characters per token for every model.
  - Haiku now uses 3 ÷ 1.3 ≈ 2.3 (`TOKENS__BY_MODEL`), so its estimates run high again. Long transcripts split into more chunks; none are cut.
  - Replace the guess with a measurement on your first day; it's free:

    ```bash
    make council ARGS="count-tokens --isin INE002A01018"
    ```

    It prints each model's measured ratio and flags any configured ratio that under-counts, with the `.env` line to fix it.
