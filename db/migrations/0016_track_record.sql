-- Phase 7: factor backtest and forward evaluation (SPEC "Success test", section 13).
-- Both are computed from rows already stored (prices, screens and the council audit
-- trail) and can be recomputed at any time, so they are not audit tables. Old runs are
-- pruned; the audit rows they were computed from are never touched.

-- One factor backtest: monthly evaluation dates, point-in-time screens, net total
-- returns against the Nifty 500 TRI. Returns and excess returns are fractions.
CREATE TABLE backtest_runs (
    id                    bigserial PRIMARY KEY,
    started_at            timestamptz NOT NULL,
    finished_at           timestamptz,
    status                text        NOT NULL CHECK (status IN ('running', 'done', 'failed')),
    error                 text,
    first_date            date,
    last_date             date,
    dates                 integer     NOT NULL DEFAULT 0,
    observations          integer     NOT NULL DEFAULT 0,
    definitions_sha       text        NOT NULL,
    profile               text,
    family_weights        jsonb       NOT NULL,
    gates                 jsonb       NOT NULL,
    costs                 jsonb       NOT NULL,
    benchmark             text        NOT NULL,
    benchmark_approximate boolean,
    survivorship_bias     boolean     NOT NULL,
    delisted_ranked       integer     NOT NULL DEFAULT 0,
    status_history_from   date,       -- before this, gates assume ACTIVE with no surveillance
    summary               jsonb
);

CREATE INDEX backtest_runs_done_idx ON backtest_runs (finished_at DESC) WHERE status = 'done';

CREATE TABLE backtest_observations (
    run_id    bigint  NOT NULL REFERENCES backtest_runs (id) ON DELETE CASCADE,
    eval_date date    NOT NULL,
    isin      text    NOT NULL,
    composite double precision NOT NULL,
    rank      integer NOT NULL CHECK (rank >= 1),
    ranked    integer NOT NULL CHECK (ranked >= rank),
    decile    smallint NOT NULL CHECK (decile BETWEEN 1 AND 10),
    ret_1m    double precision,
    excess_1m double precision,
    ret_3m    double precision,
    excess_3m double precision,
    ret_6m    double precision,
    excess_6m double precision,
    PRIMARY KEY (run_id, eval_date, isin)
);

-- One forward evaluation of the council against the factor screen. The report holds
-- everything /track-record shows except the observation rows.
CREATE TABLE track_record_runs (
    id          bigserial PRIMARY KEY,
    started_at  timestamptz NOT NULL,
    finished_at timestamptz,
    status      text        NOT NULL CHECK (status IN ('running', 'done', 'failed')),
    error       text,
    as_of       date,       -- the last trading day in the data
    params      jsonb       NOT NULL,
    report      jsonb
);

CREATE INDEX track_record_runs_done_idx ON track_record_runs (finished_at DESC)
    WHERE status = 'done';

-- One observation per (ISIN, evaluation date): the latest valid verdict as of the
-- previous close, the factor composite S that day, and what happened next (net of costs).
-- variants holds the ablation scores (drop one analyst, advocates voting, Round 1 only).
CREATE TABLE track_record_observations (
    run_id         bigint  NOT NULL REFERENCES track_record_runs (id) ON DELETE CASCADE,
    eval_date      date    NOT NULL,
    isin           text    NOT NULL,
    verdict_id     bigint  NOT NULL,
    council_run_id bigint  NOT NULL,
    verdict_as_of  date    NOT NULL,
    action         text    NOT NULL,
    conviction     double precision NOT NULL,
    confidence     double precision,
    composite      double precision,
    variants       jsonb   NOT NULL DEFAULT '{}',
    ret_1m         double precision,
    excess_1m      double precision,
    exit_1m        date,
    ret_3m         double precision,
    excess_3m      double precision,
    exit_3m        date,
    PRIMARY KEY (run_id, eval_date, isin)
);
