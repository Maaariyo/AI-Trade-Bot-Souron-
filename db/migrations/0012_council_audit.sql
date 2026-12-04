-- Phase 3: council audit trail (CLAUDE.md rule 6, SPEC section 11).
-- Every table here is append-only: triggers refuse UPDATE, DELETE and TRUNCATE,
-- whoever the database user is. Phase 6 also revokes the privileges.

CREATE FUNCTION forbid_audit_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'append-only audit table %: % refused', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

-- The owner sets this; it joins the agent search allowlist (SPEC section 4).
ALTER TABLE securities ADD COLUMN ir_domain text
    CHECK (ir_domain ~ '^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$');

-- Searches cost $0.01 each on top of tokens.
ALTER TABLE llm_usage ADD COLUMN web_search_requests integer NOT NULL DEFAULT 0;
ALTER TABLE llm_usage ADD COLUMN web_fetch_requests integer NOT NULL DEFAULT 0;

-- Data packs by content hash.
CREATE TABLE council_packs (
    sha256         text PRIMARY KEY,
    isin           text        NOT NULL REFERENCES securities (isin),
    as_of          date        NOT NULL,
    pack           jsonb       NOT NULL,
    token_estimate integer     NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now()
);

-- One row per council run, written when the run starts.
CREATE TABLE council_runs (
    id          bigserial PRIMARY KEY,
    isin        text        NOT NULL REFERENCES securities (isin),
    as_of       date        NOT NULL,
    pack_sha256 text        NOT NULL REFERENCES council_packs (sha256),
    setup       text        NOT NULL,
    agents      text[]      NOT NULL,
    batch       boolean     NOT NULL,
    started_at  timestamptz NOT NULL
);

CREATE INDEX council_runs_isin_idx ON council_runs (isin, as_of DESC);

-- Every API call: what was sent (the pack by hash), what came back, and what it cost.
CREATE TABLE council_calls (
    id               bigserial PRIMARY KEY,
    run_id           bigint      NOT NULL REFERENCES council_runs (id),
    agent_id         text        NOT NULL,
    round            integer     NOT NULL,
    attempt          integer     NOT NULL,
    seq              integer     NOT NULL,
    prompt_sha256    text        NOT NULL,
    schema_sha256    text        NOT NULL,
    model_requested  text        NOT NULL,
    model_served     text,
    effort           text        NOT NULL,
    tools            jsonb       NOT NULL,
    request_messages jsonb       NOT NULL,
    response         jsonb,
    stop_reason      text,
    error            text,
    input_tokens       integer   NOT NULL DEFAULT 0,
    output_tokens      integer   NOT NULL DEFAULT 0,
    cache_read_tokens  integer   NOT NULL DEFAULT 0,
    cache_write_tokens integer   NOT NULL DEFAULT 0,
    web_search_requests integer  NOT NULL DEFAULT 0,
    web_fetch_requests  integer  NOT NULL DEFAULT 0,
    cost_usd         numeric(12, 6) NOT NULL DEFAULT 0,
    at               timestamptz NOT NULL,
    UNIQUE (run_id, agent_id, round, seq)
);

-- Every calc tool call, failed ones included.
CREATE TABLE council_calc_calls (
    id         bigserial PRIMARY KEY,
    run_id     bigint      NOT NULL REFERENCES council_runs (id),
    agent_id   text        NOT NULL,
    round      integer     NOT NULL,
    calc_id    text,
    expression text        NOT NULL,
    inputs     jsonb       NOT NULL,
    value      double precision,
    error      text,
    at         timestamptz NOT NULL
);

-- The final result per agent and round: the opinion and the validator's verdict.
CREATE TABLE agent_outputs (
    id                bigserial PRIMARY KEY,
    run_id            bigint      NOT NULL REFERENCES council_runs (id),
    agent_id          text        NOT NULL,
    round             integer     NOT NULL,
    status            text        NOT NULL
                      CHECK (status IN ('VALID', 'INVALID', 'REFUSED', 'FAILED', 'BUDGET')),
    opinion           jsonb,
    raw_output        text,
    validation_errors text[]      NOT NULL DEFAULT '{}',
    attempts          integer     NOT NULL,
    prompt_sha256     text        NOT NULL,
    model_requested   text        NOT NULL,
    models_served     text[]      NOT NULL DEFAULT '{}',
    cost_usd          numeric(12, 6) NOT NULL,
    at                timestamptz NOT NULL,
    UNIQUE (run_id, agent_id, round)
);

CREATE TRIGGER council_packs_append_only BEFORE UPDATE OR DELETE ON council_packs
    FOR EACH ROW EXECUTE FUNCTION forbid_audit_change();
CREATE TRIGGER council_runs_append_only BEFORE UPDATE OR DELETE ON council_runs
    FOR EACH ROW EXECUTE FUNCTION forbid_audit_change();
CREATE TRIGGER council_calls_append_only BEFORE UPDATE OR DELETE ON council_calls
    FOR EACH ROW EXECUTE FUNCTION forbid_audit_change();
CREATE TRIGGER council_calc_calls_append_only BEFORE UPDATE OR DELETE ON council_calc_calls
    FOR EACH ROW EXECUTE FUNCTION forbid_audit_change();
CREATE TRIGGER agent_outputs_append_only BEFORE UPDATE OR DELETE ON agent_outputs
    FOR EACH ROW EXECUTE FUNCTION forbid_audit_change();
CREATE TRIGGER llm_usage_append_only BEFORE UPDATE OR DELETE ON llm_usage
    FOR EACH ROW EXECUTE FUNCTION forbid_audit_change();

CREATE TRIGGER council_packs_no_truncate BEFORE TRUNCATE ON council_packs
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_audit_change();
CREATE TRIGGER council_runs_no_truncate BEFORE TRUNCATE ON council_runs
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_audit_change();
CREATE TRIGGER council_calls_no_truncate BEFORE TRUNCATE ON council_calls
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_audit_change();
CREATE TRIGGER council_calc_calls_no_truncate BEFORE TRUNCATE ON council_calc_calls
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_audit_change();
CREATE TRIGGER agent_outputs_no_truncate BEFORE TRUNCATE ON agent_outputs
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_audit_change();
CREATE TRIGGER llm_usage_no_truncate BEFORE TRUNCATE ON llm_usage
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_audit_change();
