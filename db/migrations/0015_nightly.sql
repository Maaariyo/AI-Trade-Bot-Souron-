-- Phase 6: nightly pipeline, cost caps, audit (SPEC section 11).

-- Owner settings changed from /settings. The .env values stay the ceiling: a cap set here
-- can only be lower than the .env cap, and the kill switch is on if either says so.
CREATE TABLE app_settings (
    id              boolean PRIMARY KEY DEFAULT true CHECK (id),
    kill_switch     boolean     NOT NULL DEFAULT false,
    per_run_usd     numeric(10, 2) CHECK (per_run_usd > 0),
    per_day_usd     numeric(10, 2) CHECK (per_day_usd > 0),
    per_month_usd   numeric(10, 2) CHECK (per_month_usd > 0),
    nightly_enabled boolean     NOT NULL DEFAULT true,
    updated_at      timestamptz NOT NULL DEFAULT now()
);
INSERT INTO app_settings DEFAULT VALUES;

-- Every change made from /settings, append-only.
CREATE TABLE settings_events (
    id      bigserial PRIMARY KEY,
    at      timestamptz NOT NULL DEFAULT now(),
    field   text        NOT NULL,
    old     text,
    new     text,
    reason  text
);

-- Worst-case estimates of LLM calls in flight, so concurrent runs (threads or processes)
-- see each other's spend before it is billed. A hold is deleted when its call is billed.
-- A crashed process leaves holds behind: they stop counting at expires_at.
CREATE TABLE llm_holds (
    id           bigserial PRIMARY KEY,
    ref          text           NOT NULL,
    estimate_usd numeric(12, 6) NOT NULL CHECK (estimate_usd >= 0),
    batch_id     text,
    created_at   timestamptz    NOT NULL DEFAULT now(),
    expires_at   timestamptz    NOT NULL
);
CREATE INDEX llm_holds_expires_idx ON llm_holds (expires_at);

-- How each council run ended. Append-only: one row per run, written once.
CREATE TABLE council_run_outcomes (
    run_id      bigint PRIMARY KEY REFERENCES council_runs (id),
    status      text           NOT NULL CHECK (status IN ('completed', 'aborted', 'failed')),
    reason      text,
    cost_usd    numeric(12, 6) NOT NULL,
    finished_at timestamptz    NOT NULL
);

-- Which Message Batch carried each call (NULL on the standard API).
ALTER TABLE council_calls
    ADD COLUMN batch_id        text,
    ADD COLUMN batch_custom_id text;

-- Message Batches submitted by the nightly run. Bookkeeping, not audit: every call in a
-- batch is audited in council_calls. owner_seen_at is refreshed while the submitting
-- process polls; a submitted batch nobody has seen for 15 minutes is an orphan.
CREATE TABLE council_batches (
    id            text PRIMARY KEY,
    nightly_id    bigint,
    submitted_at  timestamptz    NOT NULL,
    requests      integer        NOT NULL,
    estimate_usd  numeric(12, 6) NOT NULL,
    status        text           NOT NULL
                  CHECK (status IN ('submitted', 'canceling', 'collected', 'orphaned')),
    owner_seen_at timestamptz    NOT NULL,
    ended_at      timestamptz,
    counts        jsonb
);

-- One row per nightly pipeline run.
CREATE TABLE nightly_runs (
    id           bigserial PRIMARY KEY,
    ist_date     date        NOT NULL,
    started_at   timestamptz NOT NULL,
    finished_at  timestamptz,
    status       text        NOT NULL
                 CHECK (status IN ('running', 'succeeded', 'partial', 'skipped', 'failed')),
    steps        jsonb       NOT NULL DEFAULT '[]',
    selected     jsonb       NOT NULL DEFAULT '[]',
    deferred     jsonb       NOT NULL DEFAULT '[]',
    cost_usd     numeric(12, 6) NOT NULL DEFAULT 0,
    deadline_hit boolean     NOT NULL DEFAULT false,
    detail       text
);
CREATE INDEX nightly_runs_started_idx ON nightly_runs (started_at DESC);

-- The council queue: nightly stocks, and re-runs asked for from the UI or the CLI.
CREATE TABLE council_requests (
    id           bigserial PRIMARY KEY,
    isin         text        NOT NULL REFERENCES securities (isin),
    source       text        NOT NULL CHECK (source IN ('nightly', 'ui', 'cli')),
    reason       text,
    nightly_id   bigint REFERENCES nightly_runs (id),
    requested_at timestamptz NOT NULL DEFAULT now(),
    status       text        NOT NULL DEFAULT 'queued'
                 CHECK (status IN ('queued', 'running', 'done', 'aborted', 'failed', 'skipped')),
    run_id       bigint REFERENCES council_runs (id),
    started_at   timestamptz,
    finished_at  timestamptz,
    detail       text
);
CREATE INDEX council_requests_status_idx ON council_requests (status, requested_at);
CREATE INDEX council_requests_requested_idx ON council_requests (requested_at DESC);
-- At most one on-demand request per stock waiting or running.
CREATE UNIQUE INDEX council_requests_one_open_per_stock ON council_requests (isin)
    WHERE status IN ('queued', 'running') AND source <> 'nightly';

CREATE TRIGGER council_run_outcomes_append_only BEFORE UPDATE OR DELETE ON council_run_outcomes
    FOR EACH ROW EXECUTE FUNCTION forbid_audit_change();
CREATE TRIGGER council_run_outcomes_no_truncate BEFORE TRUNCATE ON council_run_outcomes
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_audit_change();
CREATE TRIGGER settings_events_append_only BEFORE UPDATE OR DELETE ON settings_events
    FOR EACH ROW EXECUTE FUNCTION forbid_audit_change();
CREATE TRIGGER settings_events_no_truncate BEFORE TRUNCATE ON settings_events
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_audit_change();

-- The role the services run as (CLAUDE.md rule 6). services/migrate.py grants it
-- SELECT/INSERT/UPDATE/DELETE on every table, then revokes UPDATE, DELETE and TRUNCATE
-- on each table guarded by forbid_audit_change, after every migration run.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nivesh_app') THEN
        CREATE ROLE nivesh_app NOLOGIN;
    END IF;
EXCEPTION WHEN duplicate_object OR unique_violation THEN
    NULL;  -- another session created it first
END;
$$;
