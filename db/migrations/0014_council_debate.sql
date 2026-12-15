-- Phase 5: debate labels, verifier labels and the computed verdict (SPEC section 7).
-- Append-only like the rest of the council audit trail (CLAUDE.md rule 6).

-- Which agent each viewer saw behind the labels A to F in Rounds 2 and 3. The mapping
-- is shuffled per viewer, so a label never identifies an agent across viewers.
CREATE TABLE council_peer_labels (
    run_id   bigint NOT NULL REFERENCES council_runs (id),
    viewer   text   NOT NULL,
    label    text   NOT NULL CHECK (label IN ('A', 'B', 'C', 'D', 'E', 'F')),
    agent_id text   NOT NULL,
    PRIMARY KEY (run_id, viewer, label),
    UNIQUE (run_id, viewer, agent_id),
    CHECK (viewer <> agent_id)
);

-- One label per claim: every key point and rebuttal of every valid output. `labelled_by`
-- says who decided: the verifier model, code (no evidence cited), a carried label (the
-- same point, unchanged, was labelled in an earlier round), or the fallback when the
-- verifier failed (unverified, so no penalty is invented).
CREATE TABLE council_claim_labels (
    id          bigserial PRIMARY KEY,
    run_id      bigint      NOT NULL REFERENCES council_runs (id),
    agent_id    text        NOT NULL,
    round       integer     NOT NULL CHECK (round BETWEEN 1 AND 3),
    kind        text        NOT NULL CHECK (kind IN ('key_point', 'rebuttal')),
    idx         integer     NOT NULL CHECK (idx >= 1),
    claim       text        NOT NULL,
    label       text        NOT NULL CHECK (label IN ('verified', 'unverified', 'false')),
    reason      text        NOT NULL,
    labelled_by text        NOT NULL
                CHECK (labelled_by IN ('verifier', 'code', 'carried', 'fallback')),
    at          timestamptz NOT NULL,
    UNIQUE (run_id, agent_id, round, kind, idx)
);

-- The verdict, computed by aggregate.py, with everything that went into it.
CREATE TABLE council_verdicts (
    id                bigserial PRIMARY KEY,
    run_id            bigint      NOT NULL UNIQUE REFERENCES council_runs (id),
    isin              text        NOT NULL REFERENCES securities (isin),
    as_of             date        NOT NULL,
    action            text        NOT NULL CHECK (action IN ('BUY', 'ACCUMULATE', 'HOLD',
                      'REDUCE', 'AVOID', 'NO CONSENSUS', 'INSUFFICIENT EVIDENCE')),
    conviction        double precision,
    dispersion        double precision,
    consensus         double precision,
    confidence        double precision,
    allocation_pct    double precision NOT NULL,
    advocate_gap      double precision,
    analysts_counted  integer     NOT NULL,
    weights           jsonb       NOT NULL,  -- w, the owner's weight per analyst
    weights_used      jsonb       NOT NULL,  -- v per analyst
    inputs            jsonb       NOT NULL,  -- per analyst: round used, s, c, f, valid
    advocates         jsonb       NOT NULL,  -- per advocate: round used, score
    rounds            integer     NOT NULL CHECK (rounds BETWEEN 1 AND 3),
    round2_dispersion double precision,      -- D after Round 2, which decides Round 3
    round2_conviction double precision,      -- C after Round 2, which breaks contested ties
    contested         jsonb       NOT NULL DEFAULT '[]',  -- Round 3 claims: [[agent, point]]
    weight_profile    text,                  -- NULL: presets.yaml defaults
    sigma_stock       double precision,
    mode              text        NOT NULL CHECK (mode IN ('personal', 'publish')),
    chair_status      text        NOT NULL
                      CHECK (chair_status IN ('VALID', 'INVALID', 'REFUSED', 'FAILED', 'BUDGET')),
    chair_summary     text,
    chair_dissent     text,
    cost_usd          numeric(12, 6) NOT NULL,  -- the whole run
    at                timestamptz NOT NULL
);

CREATE INDEX council_verdicts_isin_idx ON council_verdicts (isin, as_of DESC, id DESC);

CREATE TRIGGER council_peer_labels_append_only BEFORE UPDATE OR DELETE ON council_peer_labels
    FOR EACH ROW EXECUTE FUNCTION forbid_audit_change();
CREATE TRIGGER council_claim_labels_append_only BEFORE UPDATE OR DELETE ON council_claim_labels
    FOR EACH ROW EXECUTE FUNCTION forbid_audit_change();
CREATE TRIGGER council_verdicts_append_only BEFORE UPDATE OR DELETE ON council_verdicts
    FOR EACH ROW EXECUTE FUNCTION forbid_audit_change();

CREATE TRIGGER council_peer_labels_no_truncate BEFORE TRUNCATE ON council_peer_labels
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_audit_change();
CREATE TRIGGER council_claim_labels_no_truncate BEFORE TRUNCATE ON council_claim_labels
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_audit_change();
CREATE TRIGGER council_verdicts_no_truncate BEFORE TRUNCATE ON council_verdicts
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_audit_change();
