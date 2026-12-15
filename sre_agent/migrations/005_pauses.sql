-- A stop switch for every fix. While a pause is open, no fix can be approved, and the fixer applies
-- nothing, not even fixes approved before the pause. Closed pauses are kept as a record.

CREATE TABLE pauses (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    paused_by   text NOT NULL,
    paused_at   timestamptz NOT NULL DEFAULT now(),
    reason      text NOT NULL,
    unpaused_by text,
    unpaused_at timestamptz,
    CHECK ((unpaused_by IS NULL) = (unpaused_at IS NULL))
);

-- At most one open pause.
CREATE UNIQUE INDEX one_open_pause ON pauses ((true)) WHERE unpaused_at IS NULL;
