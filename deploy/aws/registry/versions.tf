# The image registry: one ECR repository per image the platform runs. Unlike the platform stack, it
# stays when `make aws-down` deletes everything else, so images are uploaded once rather than every
# session. Storing them costs 2 to 3 cents a month. Created with `make aws-registry`.

terraform {
  required_version = ">= 1.15"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.75"
    }
  }

  # Kept in the state bucket, like the platform's record. `make aws-init` adds the bucket and profile.
  backend "s3" {
    key          = "registry/terraform.tfstate"
    region       = "ap-southeast-2"
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region  = var.region
  profile = var.profile
  default_tags {
    tags = var.tags
  }
}
