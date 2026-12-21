# Loading real data (Phase 1)

The Phase 1 code is tested against hand-written sample files only. These steps load real data. Run them in order, with the stack up (`make up`). Every command is `make ingest ARGS="..."`; `make ingest` alone lists them.

Nothing here fetches from nseindia.com or bseindia.com automatically (CLAUDE.md non-negotiable 5). Where a step uses an exchange file, you download it yourself, for personal research use.

## Fast path: Upstox (default, decision D1)

Everything below the fast path is the manual fallback. With Upstox you need one token and no daily login.

1. In Upstox's Developer Apps, generate an **Analytics Token** (free, read-only, valid 1 year). Put it in `.env` as `UPSTOX_ANALYTICS_TOKEN` and keep `PRICE_SOURCE=upstox`. Then run `make up`.
2. Load the data, in this order:

```bash
make ingest ARGS="security-master-upstox"   # about 5,500 NSE and BSE equities, in seconds
make ingest ARGS="prices"                   # first run backfills 5 years: about 90 minutes at 1 request a second
make ingest ARGS="gates"                    # how many pass the price gates; write the count into SPEC section 5
make ingest ARGS="fundamentals-upstox"      # stocks past the gates: 7 calls each, about 3 hours the first time
make screen
```

3. After that the worker runs everything itself:
   - prices, with a security-master refresh, at 18:30 IST on weekdays;
   - fundamentals on Saturdays at 07:30 IST;
   - the screen at 23:30 IST.

   If the token expires or is revoked, the dashboard shows an alert.

What the free data can't fill, and why some factors stay empty, is in `docs/VENDORS.md`.

## 1. Security master (weekly, manual fallback)

Download three files by hand:

| File | Where | Notes |
| --- | --- | --- |
| NSE main-board equity list | NSE website, "Securities available for trading" (`EQUITY_L.csv`) | Every row is an active listing |
| NSE SME equity list | NSE website, Emerge (SME) securities list | Same layout family as the main list |
| BSE list of scrips | BSE website, "List of Scrips", segment Equity, status All | Keeps Suspended and Delisted rows |

```bash
make ingest ARGS="security-master --nse ~/Downloads/EQUITY_L.csv --nse-sme ~/Downloads/SME_EQUITY_L.csv --bse ~/Downloads/List_of_Scrips.csv"
```

- The import is a full snapshot: an ISIN missing from all three files is marked DELISTED. Its row and price history are kept.
- If a file's header row doesn't match, the command stops and prints the headers it found. Add the new spelling to the aliases in `services/ingest/security_master.py`.
- BSE SME stocks are detected by group code, defaulting to `M,MT,MS`. Check that against the real file and override it with `--bse-sme-groups` if needed.
- Expect about 5,470 active equities. The command prints the counts.

## 1b. Classification (once, then when it changes)

Factor percentiles rank each stock within its industry; small industries fall back to the broader sector. The bank/NBFC factor set needs `financial_type`. The BSE list fills industry and sector when it has those columns. To set or correct them yourself:

```bash
make ingest ARGS="classification --file classification.csv"   # isin,industry,sector[,financial_type]
```

`financial_type` (BANK, NBFC or NONE) is derived from the industry text when left blank. An owner classification is never overwritten by a later security-master import.

## 2. Surveillance lists (weekly)

Download the current GSM and ASM lists from the exchanges, then:

```bash
make ingest ARGS="surveillance --gsm ~/Downloads/gsm.csv --asm ~/Downloads/asm.csv"
```

Each file replaces the previous list of that kind. GSM is applied first, so a stock on both lists stays GSM.

## 3. Prices from Kite Connect (fallback: `PRICE_SOURCE=kite`)

1. Create a Kite Connect app (₹500 a month). Set its redirect URL to `http://localhost:8000/kite/callback`.
2. Put `KITE_API_KEY` and `KITE_API_SECRET` in `.env`, then run `make up` again.
3. **Each day**, open http://localhost:8000/kite/login and sign in on Zerodha's page with 2FA. The session lasts until 06:00 IST the next morning. Never script this login.
4. The worker runs the price update at 18:30 IST on weekdays. It retries hourly, and records the run as skipped at 23:00 if you haven't logged in. To run it now:

```bash
make ingest ARGS="prices"
```

The first run backfills 5 years: one request per stock at 3 requests a second, about 30 minutes for the full universe. Later runs fetch only the new days. Index candles (Nifty 50, Nifty 500 and sector indices) come in the same run; any index symbol Kite doesn't recognise is listed in the job's detail.

Kite day candles carry no traded value, so traded value is estimated as typical price × volume and flagged `value_is_estimate`.

Kite adjusts past candles for splits and bonuses after the fact. Each run therefore re-reads the last stored day; if its close has moved by more than 0.2%, that stock's full history is fetched again and overwritten (the run's detail counts these as `rebased`). Because Kite prices are already split-adjusted, total returns use `prices_split_adjusted=True`. Whether Kite also adjusts for dividends above 2% is disputed (see `docs/VENDORS.md`); settle it before Phase 7.

## 4. Measure the price gates

```bash
make ingest ARGS="gates"
```

This prints how many stocks pass the price gates and the fundamentals vendor calls a month that number implies. **Write the pass count into SPEC section 5.** It is a Phase 1 done-when item, and it sizes the fundamentals plan.

## 4b. Factor screen

```bash
make screen                       # today's factors, then the Balanced top 10
make screen ARGS="--as-of 2026-11-18"
```

The worker also runs it at 23:30 IST on weekdays. View the result at http://localhost:3000/screener and tune weights at http://localhost:3000/weights. Factors that need fundamentals stay empty until a fundamentals source is loaded (step 6).

## 5. Benchmark

If you have a licensed Nifty 500 TRI file (for example from NSE Indices):

```bash
make ingest ARGS="benchmark --file ~/Downloads/nifty500_tri.csv --source nse-indices"
```

Otherwise, build the labelled fallback from the Nifty 500 price index (loaded in step 3) and a CSV of published monthly dividend yields (`year,month,dividend_yield_pct`):

```bash
make ingest ARGS="benchmark-approx --yields ~/Downloads/nifty500_yields.csv"
```

A licensed value is never overwritten by an approximate one.

## 6. Corporate actions and fundamentals

These need the vendor decision (D1 in `docs/VENDORS.md`). Until an adapter exists, any vendor export can be converted to the project's CSV layouts:

```text
corporate actions: isin,action_type,ex_date,cash_per_share,shares_before,shares_after,record_date,available_from,description
fundamentals:      isin,period_end,period_type,statement,field,value,unit,available_from
```

```bash
make ingest ARGS="actions --file actions.csv --source <vendor>"
make ingest ARGS="fundamentals --file fundamentals.csv --source <vendor>"
```

- `available_from` is required and needs a time zone, for example `2026-07-18T16:00:00+05:30`. It is when the figure became public; backtests never see a row before then.
- Money in the fundamentals file is in rupees (`unit` = `rupees`) and is stored as paise.

## 7. Watchlist and news

Add watchlist stocks with the Watchlist button on `/stock/<ISIN>`, or with SQL:

```bash
docker compose exec db psql -U nivesh -d nivesh -c "INSERT INTO watchlist (isin) VALUES ('INE002A01018')"
```

Put publisher RSS URLs in `NEWS_FEEDS` in `.env` (a JSON list), checking each publisher's terms first, then:

```bash
make ingest ARGS="news"
```

Only headlines and links are stored.

## 8. Council (Phases 3–5)

The council reads only what is in the database. Load prices, fundamentals and guidance first, and run `make screen` for the as-of date: peers, industry aggregates and base rates in the pack all come from the screen.

```bash
make council ARGS="pack --isin INE002A01018"                  # free: pack hash, size, scorecard summary
make council ARGS="pack --isin INE002A01018 --json"           # the whole pack
make council ARGS="ir-domain --isin INE002A01018 --domain ir.example.com"   # add the IR site to the allowlist
make council ARGS="probe-tools"                               # once: which web tool versions each model accepts
make council ARGS="count-tokens --isin INE002A01018"          # once, free: check the token estimates per model
make council ISIN=INE002A01018                                # one paid full council: Rounds 1-3, verifier, verdict, Chair
make council ARGS="run --isin INE002A01018 --max-round 1"     # Round 1, verifier and verdict only (cheaper)
make council ARGS="run --isin INE002A01018 --profile mine"    # analyst weights from a saved Weights Studio profile
make council ARGS="round1 --isin INE002A01018 --agent deep_reasoner"   # Round 1 for chosen agents, no verdict
make council ARGS="eval"                                      # says what the eval runs and stops: no spend
make council ARGS="eval --yes"                                # Phase 4 eval: 10 fixed stocks x 7 agents (paid)
```

A full run stores one verdict row and prints each agent's score move, the verifier's counts, D after Round 2, the verdict, the Chair's summary and the cost. Open `/stock/<ISIN>` in the web app to see it; `?run=<id>` shows an earlier run. The full-run cost is not measured yet. Rounds 2 and 3 reuse the cached pack and add every peer's output to the prompt, and the verifier and the Chair add small Haiku and Sonnet calls; the first live run sets the real figure.

The eval stocks are in `services/council/eval_stocks.yaml`, by NSE symbol. A symbol with no single ACTIVE security is reported, not guessed. The report goes to `docs/eval/round1-<as_of>.md`. It has per-agent tokens (thinking included), searches, cost, time and served model, a score matrix, and 20 sampled outputs to tick for the lens check. The eval stops after the first stock on which an agent hits a budget cap. On the Standard setup the v1 assumptions put Round 1 at about $0.30 a stock (roughly $0.14 for the Deep Reasoner, $0.14 of searches, a few cents of Haiku tokens), so about $3 for the 10 stocks. Heavy Deep Reasoner thinking could double that; the eval measures the real figure.

Budget caps (`BUDGET__*`) are checked before every call. `KILL_SWITCH=true` stops every LLM call. `COUNCIL__SETUP` sets the model mix: `premium`, `standard` (the default, with Management on Haiku) or `lean`.

## 9. Nightly pipeline and queue (Phase 6)

The worker runs the nightly pipeline on weekdays at 23:15 IST: token check, prices, news, screen, council list, then the council on the Batches API. Batches not back by 06:00 IST finish on the standard API. To run it by hand:

```bash
make nightly ARGS="--dry-run"     # free: token check, ingest, screen, the list and admission; no LLM calls
make nightly                      # the paid run, on the Batches API
make nightly ARGS="--standard"    # the same on the standard API (about twice the price, no batch wait)
```

The list is the watchlist, then stocks with a material filing in the last 30 hours, then the top 50 of the screen. Admission takes as many stocks as 90% of the day's and the month's remaining budget covers. The rest are deferred, and the dashboard shows a cost-cap alert. `/settings` shows tonight's capacity. With the default $25 a day at the $0.60 a stock pre-launch estimate, that is about 37 stocks; set `BUDGET__PER_DAY_USD=47` or more for 70.

Re-runs: the Re-run button on `/stock/<ISIN>` or the form on `/runs` queues one stock; the worker runs it within a minute on the standard API. `/settings` turns the kill switch on (and off, unless `.env` has it on), lowers caps, and pauses the nightly run; every change is logged.

Database roles. Compose migrates as the Postgres owner and runs the api and worker as `nivesh_svc` (`APP_DB_USER`, `APP_DB_PASSWORD`), a member of `nivesh_app`, which can't UPDATE, DELETE or TRUNCATE audit rows. Change `APP_DB_PASSWORD` on any machine but your laptop. Tools you run on the host use `DATABASE_URL` from `.env` (the owner) and run `make migrate` first.

Kite as the price source (`PRICE_SOURCE=kite`): log in from `/settings` each trading day before 23:00 IST, or the night is skipped with an alert. Set `PUBLIC_API_URL` for the web container if the API isn't at http://localhost:8000 in your browser. The API and the web app answer only to `localhost`, `127.0.0.1` and `[::1]` (and the API to `api`, its compose name). That stops a web page you visit from reaching them by DNS rebinding. If you open them by another name, add it to `API_ALLOWED_HOSTS` and `WEB_ALLOWED_HOSTS`; any other host gets 400 or 403.

## 10. Track record and factor backtest (Phase 7)

Both need the Nifty 500 TRI (step 5) covering the dates you want; the TRI's dates are the trading calendar. The worker refreshes the track record every day at 07:30 IST and reruns the backtest on Saturdays at 08:00. To run them by hand:

```bash
make backtest ARGS="--months 24"   # point-in-time monthly screens, decile returns net of costs, the analog
make track-record                  # council C against factor S on the same names and dates
```

Neither calls an LLM. `/track-record` shows both. The Stock Council page's Analog row shows how the stock's composite decile did over the next 3 and 6 months in the latest backtest.

- **Costs** per side: `TRACK_RECORD__COSTS__BROKERAGE_PCT` (default 0, Zerodha's delivery rate; set yours), `..._STT_PCT` (0.1) and `..._SLIPPAGE_PCT` (0.2).
- **Survivorship:** with no licensed delisted price history (D5), every backtest is labelled as carrying survivorship bias.
- **Status history:** the backtest's gates use `security_status_history`, so keep the weekly security master import and surveillance lists running.
- **Run time:** the backtest computes one full screen per month, about 10 s each on a full-size synthetic universe. 12 months take about 2 minutes and the default 60 about 10–20. `make bench` times it on your own server in a throwaway schema.

## 11. Backups and restore

The track record needs about 24 months of verdicts and outcomes, and the audit trail can't be recreated. Both live in one Postgres volume, so back it up.

- **Daily:** the compose service `backup` runs `db/backup/backup.sh` at 07:15 IST (`BACKUP_CRON`, in UTC: `45 1 * * *`), after the nightly run. It writes `pg_dump` custom-format files to `./backups` (`BACKUP_DIR`).
- **Verified:** each dump is read back with `pg_restore --list` before it counts. A file still being written ends in `.part` and is never kept.
- **Kept:** dailies for 14 days (`BACKUP_KEEP_DAYS`), and the one taken on the 1st of each month for 24 months (`BACKUP_KEEP_MONTHS`). Set 60 if you need the 5-year retention SPEC section 14 asks for once anyone else sees a verdict.
- **Watched:** every run writes a `job_runs` row. The worker checks at 09:05 IST and raises a "Backups stopped" alert on the dashboard when none has succeeded for 36 hours (`BACKUP_STALE_HOURS`), saying why the last attempt failed.
- **Off this machine:** `./backups` is on the same disk as the database, which protects against a bad command or corruption, not a dead disk. Copy the folder somewhere else on a schedule (another disk, or a cloud drive with `rclone` or its sync app).

```bash
make backup                                            # one backup now
make restore-check FILE=backups/nivesh-20261221T014500Z.dump   # restores it into a throwaway database, compares row counts, drops it
make restore FILE=backups/nivesh-20261221T014500Z.dump CONFIRM=yes   # replaces the live database: everything since is lost
```

Run these through `make`, which uses the backup service's `postgres:16-alpine` image. Client tools of another major version can write dumps this server won't restore: `pg_dump` 17, for one, emits a `transaction_timeout` setting that Postgres 16 rejects. A backup you've never restored isn't a backup: run `make restore-check` on the newest file once a month. `make restore` stops the api, worker and web, recreates the database from the file, runs migrate (which re-applies the roles' grants), and starts them again.

## Phase 1 done-when: status

| Item | Status |
| --- | --- |
| `docs/VENDORS.md` with the bake-off and the D1 decision | Bake-off written, with a recommendation; D1 is your call |
| About 5,470 active ISINs in the security master | Needs step 1 |
| 5 years of daily prices, corporate actions and dividends | Prices need step 3; actions need D1 |
| Benchmark loaded and labelled | Needs step 5 |
| Price-gate pass count in SPEC section 5 | Needs steps 1 and 3, then step 4 |
| `available_from` on every fundamental row | Enforced by the code and a database CHECK |
