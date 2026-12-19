-- The agent's database user on RDS, and what it may do. Run by the administrator
-- (sre_admin) after the migrations, every time the platform is deployed (deploy/aws/database-setup.py).
-- Safe to run again.
--
-- It has no password. It signs in with a 15-minute token made from its own AWS identity (IAM database
-- authentication), which the rds_iam role turns on. The AWS roles that may make those tokens are in
-- deploy/aws/platform/identities.tf.
--
-- The administrator owns every table. The agent can't create, change or drop a table, so it can't run
-- migrations; the administrator does, before the programs start.
--
-- From step 10 of Phase 4 the fixer has no database user: each cluster's fixer works from its own
-- cluster, and keeps its record of each fix there (docs/scale.md). One left from before is removed.

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'sre_agent') THEN
        CREATE ROLE sre_agent LOGIN;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'sre_fixer') THEN
        REVOKE ALL ON ALL TABLES IN SCHEMA public FROM sre_fixer;
        REVOKE USAGE ON SCHEMA public FROM sre_fixer;
        REVOKE CONNECT ON DATABASE sre FROM sre_fixer;
        DROP ROLE sre_fixer;
    END IF;
END
$$;

GRANT rds_iam TO sre_agent;

-- Only the agent and the administrator may connect at all.
REVOKE CONNECT ON DATABASE sre FROM PUBLIC;
GRANT CONNECT ON DATABASE sre TO sre_agent;

-- Nobody but the administrator may create anything in the schema. PostgreSQL 15 and later already
-- withhold this from everyone else; saying it keeps it true whatever the default.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO sre_agent;

-- The agent keeps every record: incidents, alerts, investigations, approvals, verifications, memories,
-- the clusters it works for, and LangGraph's saved state. It reads, adds and updates rows, and deletes
-- only in LangGraph's own tables, whose library decides when. It adds each fix to `fixes` once, as the
-- cluster's fixer recorded it, and can't change it afterwards. It adds each person's decision to
-- `decisions` once, and can't change one afterwards.
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO sre_agent;
REVOKE INSERT, UPDATE ON schema_migrations FROM sre_agent;
REVOKE UPDATE ON fixes, decisions FROM sre_agent;
GRANT DELETE ON checkpoints, checkpoint_blobs, checkpoint_writes TO sre_agent;
-- New rows take their ids from sequences.
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO sre_agent;

