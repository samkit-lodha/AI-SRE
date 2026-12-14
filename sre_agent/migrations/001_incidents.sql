CREATE TABLE incidents (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    fingerprint text NOT NULL,  -- Alertmanager's ID for one alert and its labels
    alert       text NOT NULL,
    labels      jsonb NOT NULL,
    annotations jsonb NOT NULL DEFAULT '{}',
    started_at  timestamptz NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz
);

-- Alertmanager repeats itself, so one alert can have only one open incident.
CREATE UNIQUE INDEX one_open_incident_per_alert ON incidents (fingerprint) WHERE resolved_at IS NULL;

CREATE TABLE investigations (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    incident_id   bigint NOT NULL REFERENCES incidents (id),
    model         text NOT NULL,
    status        text NOT NULL DEFAULT 'running'
                  CHECK (status IN ('running', 'diagnosed', 'inconclusive', 'failed')),
    diagnosis     jsonb,
    input_tokens  integer NOT NULL DEFAULT 0,
    output_tokens integer NOT NULL DEFAULT 0,
    started_at    timestamptz NOT NULL DEFAULT now(),
    finished_at   timestamptz
);

-- Every tool call is kept, so a diagnosis can be audited and replayed.
CREATE TABLE tool_calls (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    investigation_id bigint NOT NULL REFERENCES investigations (id),
    position         integer NOT NULL,
    tool             text NOT NULL,
    arguments        jsonb NOT NULL,
    result           text NOT NULL,
    is_error         boolean NOT NULL DEFAULT false,
    duration_ms      integer NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (investigation_id, position)
);
