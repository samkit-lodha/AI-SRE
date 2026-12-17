-- Many workers (docs/scale.md, step 2).
-- throttled: Bedrock turned the investigation's requests away for being over the account's limit, even
-- after retries. It goes back in the queue as a new investigation without using up an attempt.
ALTER TABLE investigations
    DROP CONSTRAINT investigations_status_check,
    ADD CONSTRAINT investigations_status_check
        CHECK (status IN (
            'queued', 'running', 'diagnosed', 'inconclusive', 'failed', 'skipped', 'throttled',
            'awaiting_approval', 'approved', 'rejected', 'expired', 'cancelled',
            'fix_applied', 'fix_refused', 'fix_failed', 'resolved', 'unresolved'
        ));

-- Which worker took the investigation: its pod's name. Empty for work from before Phase 4, and for
-- investigations started from the command line.
ALTER TABLE investigations ADD COLUMN worker text;
