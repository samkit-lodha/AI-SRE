# The agent's database: PostgreSQL 17 on RDS, the same major version as the local database, with
# pgvector for incident memory (RDS includes it; the agent's migrations turn it on).
#
# - Private: it lives in the private subnets, has no public address, and its security group lets in
#   only the cluster's nodes and pods, on PostgreSQL's port.
# - Encrypted at rest with RDS's AWS-managed key, and in transit: RDS refuses connections without TLS
#   (rds.force_ssl is on by default for PostgreSQL 15 and later).
# - No password in Terraform or the repository. RDS makes the administrator's password itself, keeps
#   it in Secrets Manager and changes it every 7 days. IAM sign-in is on as well, so the agent and
#   its workers sign in with their AWS identities instead of any password. The fixer never signs in.
# - Made and deleted with the rest of the platform, like the cluster. Nothing is kept between
#   sessions: no backups, no final snapshot. The local database keeps the history of Phases 1 and 2.

resource "aws_db_subnet_group" "main" {
  name       = var.name
  subnet_ids = aws_subnet.private[*].id
  tags       = { Name = var.name }
}

resource "aws_security_group" "database" {
  name        = "${var.name}-database"
  description = "PostgreSQL, reachable only from the cluster"
  vpc_id      = aws_vpc.main.id
  tags        = { Name = "${var.name}-database" }
}

# Pods on EKS nodes use the nodes' security group, which is the cluster's.
resource "aws_vpc_security_group_ingress_rule" "database_from_cluster" {
  security_group_id            = aws_security_group.database.id
  referenced_security_group_id = aws_eks_cluster.main.vpc_config[0].cluster_security_group_id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  description                  = "PostgreSQL from the cluster nodes and pods" # AWS allows no apostrophes here
}

resource "aws_db_instance" "main" {
  identifier     = var.name
  engine         = "postgres"
  engine_version = var.postgres_version # RDS picks the minor version and keeps it patched
  instance_class = var.database_instance_class

  allocated_storage = 20 # the smallest gp3 volume
  storage_type      = "gp3"
  storage_encrypted = true

  db_name                             = "sre"
  username                            = "sre_admin"
  manage_master_user_password         = true
  iam_database_authentication_enabled = true

  db_subnet_group_name   = aws_db_subnet_group.main.name
  vpc_security_group_ids = [aws_security_group.database.id]
  publicly_accessible    = false
  multi_az               = false

  auto_minor_version_upgrade = true
  apply_immediately          = true

  backup_retention_period  = 0
  skip_final_snapshot      = true
  delete_automated_backups = true
  deletion_protection      = false
}
