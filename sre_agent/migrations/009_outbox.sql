-- On AWS, every queued investigation is announced with a message on SQS (sre_agent/outbox.py).
-- sent_at is when its message went out, so it is sent once, however many copies of the service run.
ALTER TABLE investigations ADD COLUMN sent_at timestamptz;

CREATE INDEX unsent_investigations ON investigations (id) WHERE status = 'queued' AND sent_at IS NULL;
