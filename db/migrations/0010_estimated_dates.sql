-- Upstox fundamentals carry no filing dates; available_from is estimated from
-- SEBI's deadlines. This flag keeps estimated rows distinguishable from real
-- filing timestamps (see services/ingest/upstox.py).
ALTER TABLE fundamentals
    ADD COLUMN available_from_estimated boolean NOT NULL DEFAULT false;
