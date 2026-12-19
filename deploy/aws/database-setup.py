"""Bring the database on RDS up to date, then set out who may do what in it. Run by deploy/aws/deploy.sh
as a one-off job on the cluster, from the agent's image, before the agent starts.

It signs in as the administrator, whose address and password the job gets from a short-lived Kubernetes
Secret (SRE_DATABASE_URL). The administrator owns the tables, so the migrations run as it; then
database-users.sql gives the agent its rights. Both steps are safe to run again. The fixer has no
database user from step 10 of Phase 4 (docs/scale.md)."""

from pathlib import Path

from sre_agent import db
from sre_agent.settings import Settings

settings = Settings()
applied = db.migrate(settings)
print("Migrations applied: " + (", ".join(applied) if applied else "none, already up to date"))

with db.connect(settings) as connection:
    connection.execute(Path(__file__).with_name("database-users.sql").read_text())
    connection.commit()
    print("Database users and their rights are set")
    for user, tables in connection.execute(
        "SELECT grantee, count(DISTINCT table_name) FROM information_schema.role_table_grants"
        " WHERE grantee = 'sre_agent' GROUP BY grantee ORDER BY grantee"
    ):
        print(f"  {user}: rights on {tables} tables")
