-- The audit record of every change the fixer made to the cluster, or refused to make. Each approved fix
-- gets at most one row, written before anything is sent, so no fix can be applied twice.

CREATE TABLE fixes (
    investigation_id bigint PRIMARY KEY REFERENCES approvals (investigation_id),
    service     text,  -- as the proposal names them, before any check
    action      text,
    -- refused: a check failed, so nothing was sent for real. failed: the change was sent, but
    -- Kubernetes returned an error or no answer.
    status      text NOT NULL DEFAULT 'applying'
                CHECK (status IN ('applying', 'applied', 'refused', 'failed')),
    reason      text,   -- why it was refused or failed
    patch       jsonb,  -- exactly what was sent to Kubernetes, once every check had passed
    before      jsonb,  -- the service as the fixer read it before the change
    after       jsonb,  -- and once Kubernetes had taken the change in
    fixer       text NOT NULL,  -- the Kubernetes identity the fixer ran as
    started_at  timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    CHECK ((status = 'applying') = (finished_at IS NULL))
);

-- For the limit of one change per service every 10 minutes.
CREATE INDEX recent_changes ON fixes (service, started_at) WHERE status IN ('applied', 'failed');

ALTER TABLE investigations
    DROP CONSTRAINT investigations_status_check,
    ADD CONSTRAINT investigations_status_check
        CHECK (status IN (
            'queued', 'running', 'diagnosed', 'inconclusive', 'failed', 'skipped',
            'awaiting_approval', 'approved', 'rejected', 'expired', 'cancelled',
            'fix_applied', 'fix_refused', 'fix_failed'
        ));
