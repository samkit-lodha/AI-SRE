-- One investigation per broken service (docs/scale.md, step 7). With grouping by service on, an
-- incident's key is its namespace and service, so its alerts can be of several kinds. Each investigation
-- reads every alert of its incident that is firing when it starts: these are their ids, so the record
-- shows what it was given. Empty for investigations from before.
ALTER TABLE investigations ADD COLUMN alerts_read bigint[];
