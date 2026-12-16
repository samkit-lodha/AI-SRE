-- The agent's and the fixer's database users on RDS. Run by the administrator (sre_admin) on each new
-- database, before the agent starts. Safe to run again.
--
-- Neither user has a password. Each signs in with a 15-minute token made from its own AWS identity
-- (IAM database authentication), which the rds_iam role turns on. The AWS roles that may make those
-- tokens are in deploy/aws/platform/identities.tf. Which tables each user may use is set when the
-- platform is deployed (Phase 3, step 6).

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
