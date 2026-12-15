-- A proposed fix waits here for a person's decision. The paused investigation itself is saved in
-- LangGraph's own tables (checkpoints and the like), which `db.migrate` creates after this.

CREATE TABLE approvals (
    investigation_id bigint PRIMARY KEY REFERENCES investigations (id),
    proposal     jsonb NOT NULL,
    requested_at timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL,
    -- expired: nobody decided in time. cancelled: the alert cleared before anyone decided.
    decision     text CHECK (decision IN ('approved', 'rejected', 'expired', 'cancelled')),
    decided_by   text,  -- the person, for approved and rejected
    decided_at   timestamptz,
    reason       text,
    resumed_at   timestamptz,  -- when the investigation carried on with the decision
    CHECK ((decision IS NULL) = (decided_at IS NULL)),
    CHECK (decision NOT IN ('approved', 'rejected') OR decided_by IS NOT NULL)
);

CREATE INDEX undecided_approvals ON approvals (expires_at) WHERE decision IS NULL;
CREATE INDEX decisions_to_carry_out ON approvals (decided_at) WHERE decision IS NOT NULL AND resumed_at IS NULL;

ALTER TABLE investigations
    DROP CONSTRAINT investigations_status_check,
    ADD CONSTRAINT investigations_status_check
        CHECK (status IN (
            'queued', 'running', 'diagnosed', 'inconclusive', 'failed', 'skipped',
            'awaiting_approval', 'approved', 'rejected', 'expired', 'cancelled'
        ));
