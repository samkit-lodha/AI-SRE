-- After the fixer applies a fix, the agent watches the symptom for up to 5 minutes. It is resolved once
-- the symptom has stayed gone for a minute. Otherwise a person takes over, with a way to undo the fix.
-- No second fix is tried.

CREATE TABLE verifications (
    investigation_id bigint PRIMARY KEY REFERENCES fixes (investigation_id),
    status      text NOT NULL DEFAULT 'watching'
                CHECK (status IN ('watching', 'resolved', 'unresolved')),
    started_at  timestamptz NOT NULL DEFAULT now(),
    deadline    timestamptz NOT NULL,
    checked_at  timestamptz,  -- the latest check
    clear_since timestamptz,  -- the first of the checks in a row that found the symptom gone
    checks      jsonb NOT NULL DEFAULT '[]',  -- every check: when, whether it was clear, and what it saw
    verdict     text,  -- in words, for the person reading it
    undo        text,  -- a command that undoes the fix, for a person to run if they decide to
    finished_at timestamptz,
    CHECK ((status = 'watching') = (finished_at IS NULL))
);

CREATE INDEX watching ON verifications (checked_at) WHERE status = 'watching';

ALTER TABLE investigations
    DROP CONSTRAINT investigations_status_check,
    ADD CONSTRAINT investigations_status_check
        CHECK (status IN (
            'queued', 'running', 'diagnosed', 'inconclusive', 'failed', 'skipped',
            'awaiting_approval', 'approved', 'rejected', 'expired', 'cancelled',
            'fix_applied', 'fix_refused', 'fix_failed', 'resolved', 'unresolved'
        ));
