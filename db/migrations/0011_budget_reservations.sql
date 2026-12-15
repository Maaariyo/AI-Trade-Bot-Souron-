-- Budget caps must see spend that is committed but not yet billed: each submitted
-- extraction keeps its worst-case estimate here until its batch is collected.
ALTER TABLE extraction_runs
    ADD COLUMN estimate_usd numeric(12, 6) NOT NULL DEFAULT 0 CHECK (estimate_usd >= 0);
