-- Phase 4: Round 1 for all seven agents. Adds what the eval measures (thinking tokens,
-- latency) and the Deep Reasoner's valuation-tool results to the audit tables.
-- ADD COLUMN with a constant default rewrites no rows, so the append-only triggers
-- (0012) are not involved, and they still refuse every UPDATE and DELETE.

ALTER TABLE council_calls
    ADD COLUMN thinking_tokens integer NOT NULL DEFAULT 0,
    ADD COLUMN latency_ms      integer;

ALTER TABLE council_calc_calls
    ADD COLUMN tool    text NOT NULL DEFAULT 'calc',
    ADD COLUMN outputs jsonb;

ALTER TABLE agent_outputs
    ADD COLUMN elapsed_ms integer;
