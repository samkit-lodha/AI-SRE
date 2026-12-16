output "cluster_name" {
  description = "The EKS cluster's name."
  value       = aws_eks_cluster.main.name
}

output "kubernetes_version" {
  description = "The version the cluster runs."
  value       = aws_eks_cluster.main.version
}

output "vpc_id" {
  description = "The network everything runs in."
  value       = aws_vpc.main.id
}

output "private_subnet_ids" {
  description = "Where the nodes and, from step 3, the database run."
  value       = aws_subnet.private[*].id
}

output "database_address" {
  description = "The database's private DNS name. It resolves only to an address inside the VPC."
  value       = aws_db_instance.main.address
}

output "database_admin_secret_arn" {
  description = "The Secrets Manager secret where RDS keeps the administrator's user name and password."
  value       = aws_db_instance.main.master_user_secret[0].secret_arn
}

output "cluster_security_group_id" {
  description = "The security group EKS made for the cluster and its nodes."
  value       = aws_eks_cluster.main.vpc_config[0].cluster_security_group_id
}
