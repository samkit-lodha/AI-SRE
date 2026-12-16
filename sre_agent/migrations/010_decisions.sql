-- Every decision a person made through the cluster (a Decision object), as the agent carried it out:
-- approving or rejecting a fix, pausing or unpausing fixes, or forgetting a memory. Written once, in the
-- same transaction as the change it made, so a decision is never carried out twice.

CREATE TABLE decisions (
    uid              text PRIMARY KEY,  -- the Decision object's uid in Kubernetes
    name             text NOT NULL,
    action           text NOT NULL CHECK (action IN ('approve', 'reject', 'pause', 'unpause', 'forget')),
    investigation_id bigint,
    memory_id        bigint,
    made_by          text NOT NULL,  -- as Kubernetes knows the person; its admission policy checked it
    reason           text,
    made_at          timestamptz NOT NULL,  -- when Kubernetes accepted the decision
    outcome          text NOT NULL CHECK (outcome IN ('recorded', 'refused')),
    message          text NOT NULL,  -- the answer the person was given
    recorded_at      timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX decisions_by_investigation ON decisions (investigation_id) WHERE investigation_id IS NOT NULL;
