-- One incident per problem: an alert name on one service. Alerts that Alertmanager reports
-- separately for the same problem, such as one per pod, are grouped under it.

ALTER TABLE incidents
    ADD COLUMN key text,
    ADD COLUMN severity text NOT NULL DEFAULT 'unknown';

-- On alerts about a pod, the service label names the metrics collector, so use the container.
UPDATE incidents SET
    key = alert || '/' || (labels ->> 'namespace') || '/'
        || CASE WHEN labels ? 'pod' THEN labels ->> 'container' ELSE labels ->> 'service' END,
    severity = coalesce(labels ->> 'severity', 'unknown');

ALTER TABLE incidents ALTER COLUMN key SET NOT NULL;
COMMENT ON COLUMN incidents.fingerprint IS 'The first alert''s fingerprint. All of them are in alerts.';

CREATE TABLE alerts (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    incident_id bigint NOT NULL REFERENCES incidents (id),
    fingerprint text NOT NULL,  -- Alertmanager's ID for one alert and its labels
    labels      jsonb NOT NULL,
    annotations jsonb NOT NULL DEFAULT '{}',
    started_at  timestamptz NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz
);

INSERT INTO alerts (incident_id, fingerprint, labels, annotations, started_at, received_at, resolved_at)
SELECT id, fingerprint, labels, annotations, started_at, received_at, resolved_at FROM incidents;

-- Before this, the same problem could have several open incidents. Keep the newest.
UPDATE incidents i SET resolved_at = now()
WHERE resolved_at IS NULL
  AND EXISTS (SELECT 1 FROM incidents j WHERE j.key = i.key AND j.resolved_at IS NULL AND j.id > i.id);
UPDATE alerts a SET resolved_at = i.resolved_at
FROM incidents i
WHERE a.incident_id = i.id AND a.resolved_at IS NULL AND i.resolved_at IS NOT NULL;

DROP INDEX one_open_incident_per_alert;
CREATE UNIQUE INDEX one_open_incident_per_problem ON incidents (key) WHERE resolved_at IS NULL;
-- Alertmanager repeats itself, so one alert can be open only once.
CREATE UNIQUE INDEX one_open_alert ON alerts (fingerprint) WHERE resolved_at IS NULL;
CREATE INDEX alerts_by_incident ON alerts (incident_id);

-- An investigation is skipped if its alerts cleared while it was still waiting in the queue.
ALTER TABLE investigations
    DROP CONSTRAINT investigations_status_check,
    ADD CONSTRAINT investigations_status_check
        CHECK (status IN ('queued', 'running', 'diagnosed', 'inconclusive', 'failed', 'skipped'));
