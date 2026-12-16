-- The agent's and the fixer's database users on RDS, and what each may do. Run by the administrator
-- (sre_admin) after the migrations, every time the platform is deployed (deploy/aws/database-setup.py).
-- Safe to run again.
--
-- Neither user has a password. Each signs in with a 15-minute token made from its own AWS identity
-- (IAM database authentication), which the rds_iam role turns on. The AWS roles that may make those
-- tokens are in deploy/aws/platform/identities.tf.
--
-- The administrator owns every table. Neither user can create, change or drop a table, so neither can
-- run migrations; the administrator does, before the programs start.

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'sre_agent') THEN
        CREATE ROLE sre_agent LOGIN;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'sre_fixer') THEN
        CREATE ROLE sre_fixer LOGIN;
    END IF;
END
$$;

GRANT rds_iam TO sre_agent, sre_fixer;

-- Only these two and the administrator may connect at all.
REVOKE CONNECT ON DATABASE sre FROM PUBLIC;
GRANT CONNECT ON DATABASE sre TO sre_agent, sre_fixer;

-- Nobody but the administrator may create anything in the schema. PostgreSQL 15 and later already
-- withhold this from everyone else; saying it keeps it true whatever the default.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO sre_agent, sre_fixer;

-- The agent keeps every record: incidents, alerts, investigations, approvals, verifications, memories
-- and LangGraph's saved state. It reads, adds and updates rows, and deletes only in LangGraph's own
-- tables, whose library decides when. It may only read the fixer's audit record, `fixes`, so it can't
-- write or change the account of what was done to the cluster. It adds each person's decision to
-- `decisions` once, and can't change one afterwards.
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO sre_agent;
REVOKE INSERT, UPDATE ON fixes, schema_migrations FROM sre_agent;
REVOKE UPDATE ON decisions FROM sre_agent;
GRANT DELETE ON checkpoints, checkpoint_blobs, checkpoint_writes TO sre_agent;
-- New rows take their ids from sequences.
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO sre_agent;

-- The fixer reads the approved proposal, its investigation, its incident and any pause, and writes
-- its own audit record. The one other thing it changes is an investigation's status.
GRANT SELECT ON approvals, investigations, incidents, pauses, fixes TO sre_fixer;
GRANT INSERT, UPDATE ON fixes TO sre_fixer;
GRANT UPDATE (status) ON investigations TO sre_fixer;
