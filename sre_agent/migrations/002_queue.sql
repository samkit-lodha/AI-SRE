-- Investigations started by an alert wait in this table until the worker takes them.
ALTER TABLE investigations
    DROP CONSTRAINT investigations_status_check,
    ADD CONSTRAINT investigations_status_check
        CHECK (status IN ('queued', 'running', 'diagnosed', 'inconclusive', 'failed')),
    ALTER COLUMN status SET DEFAULT 'queued',
    ALTER COLUMN started_at DROP DEFAULT,
    ALTER COLUMN started_at DROP NOT NULL,
    ADD COLUMN created_at timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN triggered_by text NOT NULL DEFAULT 'manual' CHECK (triggered_by IN ('alert', 'manual')),
    ADD COLUMN error text;

CREATE INDEX queued_investigations ON investigations (id) WHERE status = 'queued';
