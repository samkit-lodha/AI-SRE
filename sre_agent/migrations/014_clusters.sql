-- Many clusters (docs/scale.md, step 10). One central service investigates alerts from several
-- clusters, each run by a team. Every record names the cluster it belongs to.
--
-- The cluster an alert came from is known from the token its Alertmanager sent, never from the alert's
-- own labels: each cluster has a token of its own, and only its SHA-256 is kept here.
CREATE TABLE clusters (
    name         text PRIMARY KEY,
    team         text NOT NULL,
    -- Investigations an hour for this cluster's alerts, inside the overall cap (SRE_MAX_INVESTIGATIONS_PER_HOUR).
    max_per_hour integer NOT NULL CHECK (max_per_hour > 0),
    token_sha256 text NOT NULL UNIQUE CHECK (token_sha256 ~ '^[0-9a-f]{64}$'),
    added_at     timestamptz NOT NULL DEFAULT now()
);

-- Everything before this step came from the one cluster there was, ai-sre (on the Mac and on EKS alike).
-- The default also lets the release before this one keep writing while a new release rolls out.
ALTER TABLE incidents ADD COLUMN cluster text NOT NULL DEFAULT 'ai-sre';
ALTER TABLE alerts ADD COLUMN cluster text NOT NULL DEFAULT 'ai-sre';
-- A pause stops the fixes of the cluster it was made in.
ALTER TABLE pauses ADD COLUMN cluster text NOT NULL DEFAULT 'ai-sre';
-- The cluster the Decision object was made in, so with rights in that cluster.
ALTER TABLE decisions ADD COLUMN cluster text NOT NULL DEFAULT 'ai-sre';
-- Memories are searched only within the team that runs the cluster they came from.
ALTER TABLE memories ADD COLUMN cluster text NOT NULL DEFAULT 'ai-sre';

-- The same service, and so the same alert, can be broken in two clusters at once.
DROP INDEX one_open_incident_per_problem;
CREATE UNIQUE INDEX one_open_incident_per_problem ON incidents (cluster, key) WHERE resolved_at IS NULL;
DROP INDEX one_open_alert;
CREATE UNIQUE INDEX one_open_alert ON alerts (cluster, fingerprint) WHERE resolved_at IS NULL;
DROP INDEX one_open_pause;
CREATE UNIQUE INDEX one_open_pause ON pauses (cluster) WHERE unpaused_at IS NULL;

CREATE INDEX recent_investigations ON investigations (started_at) WHERE triggered_by = 'alert';
