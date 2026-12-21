# NiveshCouncil

A personal research app for Indian equities. A factor screen ranks every NSE/BSE stock using your weights. A 7-agent Claude council (5 analysts who vote, 2 advocates who only debate) reviews the top 50 plus your watchlist, and code computes one verdict per stock.

**Personal research output. Not investment advice. Not from a SEBI-registered Research Analyst or Investment Adviser.** The app places no orders.

- Spec: [docs/SPEC.md](docs/SPEC.md). Read section 0 first: changes from v1 and the open decisions.
- Rules for Claude Code: [CLAUDE.md](CLAUDE.md)
- Build status: Phases 0–7 are built, plus the Upstox connector (free, no daily login). Real data loads with one token; see [docs/DATA.md](docs/DATA.md). The council has been tested against a fake API only; the first live run needs your `ANTHROPIC_API_KEY`. Phase 8 (order placement) is gated: it needs 24 monthly dates with a positive incremental IC, and only the owner can change CLAUDE.md rule 1.
- Vendors: [docs/VENDORS.md](docs/VENDORS.md) (decided: free options)
- Management guidance (Phase 1b): [docs/GUIDANCE.md](docs/GUIDANCE.md)

## Requirements

- Docker with Compose v2
- [uv](https://docs.astral.sh/uv/) and Node.js 22, for tests and linting on the host

## Quick start

```bash
make dev
```

This creates `.env` from `.env.example` if it is missing, then starts four services:

| Service | Address | What it is |
| --- | --- | --- |
| web | http://localhost:3000 | Next.js UI. The dashboard shows alerts, Nifty 50 and 500, the sector heatmap, today's verdicts, watchlist changes and system status |
| api | http://localhost:8000/health | FastAPI |
| worker | — | APScheduler: heartbeat, prices, the 23:15 IST nightly council, the re-run queue, the 07:30 IST track record, the Saturday backtest, the 09:05 IST backup check |
| db | localhost:5432 | Postgres 16 |
| backup | — | Daily verified `pg_dump` at 07:15 IST into `./backups` (14 dailies, 24 monthlies). Copy that folder off this machine too |

Other commands (`make help` lists them all):

```bash
make test    # pytest against Postgres in Docker, plus vitest
make test-role  # pytest again as the restricted runtime role (no UPDATE/DELETE on audit rows)
make lint    # ruff, mypy, eslint, tsc
make up      # the stack in the background, waiting until healthy
make down    # stop the stack; the database volume is kept
```

`make ingest ARGS="<command> ..."` loads data; [docs/DATA.md](docs/DATA.md) lists the steps. `make screen` ranks the universe. `make council ISIN=...` runs the full council (Round 1, the verifier, Rounds 2 and 3 when needed, the verdict and the Chair) and stores a verdict the Stock Council page at `/stock/<ISIN>` shows; it needs `ANTHROPIC_API_KEY` and is budget-capped. `make council ARGS="eval --yes"` runs the Phase 4 eval on 10 fixed stocks. `make council ARGS="pack --isin ..."` builds a stock's data pack for free, and `make council ARGS="count-tokens --isin ..."` checks the token estimates per model, also free. `make nightly` runs the nightly pipeline by hand (`ARGS=--dry-run` for a free look at the list); the worker runs it on weekdays at 23:15 IST. `make backtest` runs the factor backtest and `make track-record` the forward evaluation of the council against the factor screen; neither calls an LLM. `make bench` times them on a full-size synthetic universe in a throwaway schema. `make backup` backs the database up now, `make restore-check FILE=...` proves a backup restores into a throwaway database, and `make restore FILE=... CONFIRM=yes` replaces the live database with one. `/runs`, `/audit`, `/track-record` and `/settings` (kill switch, caps, Connect Kite) are in the web app.

## Behind a TLS-intercepting proxy

If image builds fail with certificate errors, set `EXTRA_CA_CERT_FILE` in `.env` to your proxy's CA certificate. Both Dockerfiles add it to the system trust store during the build; when it is unset they use an empty placeholder and change nothing.

## Layout

```
apps/web/           Next.js UI (8 screens plus the Stock Council page)
services/api/       FastAPI
services/worker/    APScheduler jobs
services/ingest/    data clients (Phase 1)
services/mgmt_guidance/  guidance extraction (Phase 1b)
services/factors/   factor engine (Phase 2)
services/council/   agent council (Phases 3–5)
services/backtest/  factor backtest, forward evaluation (track record), their statistics
db/migrations/      plain SQL, applied in order by services/migrate.py
tests/              pytest
```
