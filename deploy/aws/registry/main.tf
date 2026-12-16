resource "aws_ecr_repository" "image" {
  for_each = toset(var.repositories)
  name     = each.value

  # A tag, once pushed, always means the same image. The agent's image is tagged with the git commit
  # it was built from, and the shop's with its release number, so what runs can always be traced.
  image_tag_mutability = "IMMUTABLE"

  # Every image is checked for known vulnerabilities when it's pushed (basic scanning, no charge).
  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "AES256"
  }
}

resource "aws_ecr_lifecycle_policy" "image" {
  for_each   = aws_ecr_repository.image
  repository = each.value.name
  policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Delete images without a tag a day after they were pushed"
        selection = {
          tagStatus   = "untagged"
          countType   = "sinceImagePushed"
          countUnit   = "days"
          countNumber = 1
        }
        action = { type = "expire" }
      },
      {
        rulePriority = 2
        description  = "Keep the 10 newest images"
        selection = {
          tagStatus   = "any"
          countType   = "imageCountMoreThan"
          countNumber = 10
        }
        action = { type = "expire" }
      },
    ]
  })
}
