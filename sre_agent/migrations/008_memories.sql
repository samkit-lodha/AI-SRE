-- Incident memory. Once the outcome of an incident is known, it is remembered with its symptom, the cause
-- the agent found and the fix, so that later investigations of similar incidents are shown it as a hint.
-- Only outcomes that were judged are remembered: a fix that was verified, a fix that didn't help, or a fix
-- that a person rejected. An unchecked guess is never remembered, so the agent can't learn its own mistakes.

CREATE EXTENSION IF NOT EXISTS vector;

-- How each investigation described its incident to find similar ones, and what it was shown.
ALTER TABLE investigations
    ADD COLUMN symptom          text,
    ADD COLUMN embedding        vector(1024),  -- the symptom as numbers, from the embedding model
    ADD COLUMN embedding_tokens integer NOT NULL DEFAULT 0,
    ADD COLUMN recalled         jsonb NOT NULL DEFAULT '[]';  -- memories shown, most similar first

CREATE TABLE memories (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    investigation_id bigint NOT NULL UNIQUE REFERENCES investigations (id),
    alert            text NOT NULL,
    service          text NOT NULL,
    symptom          text NOT NULL,
    root_cause       text NOT NULL,  -- what the agent found
    fix              text NOT NULL,  -- the change, as the person deciding saw it
    outcome          text NOT NULL CHECK (outcome IN ('resolved', 'unresolved', 'rejected')),
    detail           text NOT NULL,  -- how the outcome was judged, in words
    embedding        vector(1024) NOT NULL,
    happened_at      timestamptz NOT NULL,  -- when the alert started
    remembered_at    timestamptz NOT NULL DEFAULT now(),
    -- A person can make the agent forget a memory that is wrong. It is kept for the record.
    forgotten_by     text,
    forgotten_at     timestamptz,
    CHECK ((forgotten_by IS NULL) = (forgotten_at IS NULL))
);

-- No vector index: with hundreds of memories, comparing with every one is fast, and exact. An HNSW index
-- would be worth adding at tens of thousands.
