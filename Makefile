# NiveshCouncil developer commands. `make help` lists them.
SHELL := /bin/bash
COMPOSE ?= docker compose
WEB := apps/web

-include .env
POSTGRES_USER ?= nivesh
POSTGRES_PASSWORD ?= nivesh
POSTGRES_DB ?= nivesh
DATABASE_URL ?= postgresql://$(POSTGRES_USER):$(POSTGRES_PASSWORD)@localhost:5432/$(POSTGRES_DB)
TEST_DATABASE_URL ?= $(DATABASE_URL)

.DEFAULT_GOAL := help
.PHONY: help deps dev up down logs db-up migrate test test-py test-role test-web lint fmt \
        ingest guidance screen council nightly backtest track-record bench backup restore-check restore

help: ## List the targets
	@grep -hE '^[a-zA-Z_-]+:.*## ' $(firstword $(MAKEFILE_LIST)) | awk -F':.*## ' '{printf "  %-10s %s\n", $$1, $$2}'

.env:
	cp .env.example .env

.venv: pyproject.toml uv.lock
	uv sync --frozen
	@touch .venv

$(WEB)/node_modules: $(WEB)/package-lock.json
	npm --prefix $(WEB) ci
	@touch $(WEB)/node_modules

deps: .venv $(WEB)/node_modules ## Install Python and web dependencies on the host

dev: .env ## Start web :3000, api :8000, worker and db (foreground)
	$(COMPOSE) up --build

up: .env ## Start the stack in the background and wait until it is healthy
	$(COMPOSE) up --build --detach --wait

down: ## Stop the stack (the database volume is kept)
	$(COMPOSE) down

logs: ## Follow logs from every service
	$(COMPOSE) logs --follow

db-up: .env
	$(COMPOSE) up --detach --wait db

migrate: db-up .venv ## Apply database migrations from the host
	DATABASE_URL='$(DATABASE_URL)' uv run python -m services.migrate

test: test-py test-web ## Run pytest (with Postgres) and vitest

test-py: db-up .venv
	TEST_DATABASE_URL='$(TEST_DATABASE_URL)' uv run pytest
	uv run pytest tests/test_aggregate.py -q --cov=services.council.aggregate --cov-branch --cov-fail-under=100

test-role: db-up .venv ## Run pytest as the restricted runtime role (no UPDATE/DELETE on audit rows)
	TEST_DATABASE_URL='$(TEST_DATABASE_URL)' TEST_DB_ROLE=nivesh_app uv run pytest -q

test-web: $(WEB)/node_modules
	npm --prefix $(WEB) test

lint: .venv $(WEB)/node_modules ## Run ruff, mypy, eslint and tsc
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy
	npm --prefix $(WEB) run lint
	npm --prefix $(WEB) run typecheck

fmt: .venv ## Auto-fix lint and formatting
	uv run ruff check --fix .
	uv run ruff format .

ingest: .venv ## Load data: make ingest ARGS="security-master --nse ... " (ARGS=--help lists commands)
	uv run python -m services.ingest $(if $(ARGS),$(ARGS),--help)

guidance: .venv ## Guidance extraction and review: make guidance ARGS="extract --dry-run"
	uv run python -m services.mgmt_guidance $(if $(ARGS),$(ARGS),--help)

screen: .venv ## Compute today's factors and print the ranking: make screen ARGS="--as-of 2026-11-18"
	uv run python -m services.factors $(ARGS)

council: .venv ## One council run: make council ISIN=INE000X01010 (or ARGS="pack --isin ...")
	uv run python -m services.council $(if $(ARGS),$(ARGS),$(if $(ISIN),run --isin $(ISIN),--help))

nightly: .venv ## Full nightly pipeline on the Batches API: make nightly ARGS="--dry-run" (or --standard)
	uv run python -m services.worker.nightly $(ARGS)

backtest: .venv ## Factor backtest and the verdict card's analog: make backtest ARGS="--months 24"
	uv run python -m services.backtest backtest $(ARGS)

track-record: .venv ## Forward evaluation of the council against the factor screen
	uv run python -m services.backtest track-record $(ARGS)

backup: db-up ## Back up the database now, into ./backups (the backup service does this daily)
	docker compose run --rm --no-deps --entrypoint sh backup /scripts/backup.sh

restore-check: db-up ## Prove a backup restores into a throwaway database: make restore-check FILE=backups/nivesh-....dump
	docker compose run --rm --no-deps -v "$(abspath $(FILE)):/restore.dump:ro" --entrypoint sh backup /scripts/restore-check.sh /restore.dump

restore: db-up ## Replace the live database with a backup (destructive): make restore FILE=... CONFIRM=yes
	docker compose stop api worker web
	docker compose run --rm --no-deps -e CONFIRM=$(CONFIRM) -v "$(abspath $(FILE)):/restore.dump:ro" --entrypoint sh backup /scripts/restore.sh /restore.dump
	docker compose run --rm api python -m services.migrate
	docker compose start api worker web

bench: db-up .venv ## Time the screen, backtest and track record on a full-size synthetic universe (throwaway schema)
	uv run python scripts/bench_scale.py --url '$(DATABASE_URL)' $(ARGS)
