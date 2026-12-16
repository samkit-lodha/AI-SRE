output "repository_urls" {
  description = "Where each image is pushed and pulled from."
  value       = { for name, repo in aws_ecr_repository.image : name => repo.repository_url }
}
