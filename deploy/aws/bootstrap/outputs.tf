output "state_bucket" {
  description = "Where the other stacks keep their Terraform state."
  value       = aws_s3_bucket.state.bucket
}
