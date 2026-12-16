# The platform on AWS: network and Kubernetes cluster (step 2), then data, images, queue and
# identities (steps 3 to 5). `make aws-up` creates it and `make aws-down` deletes it, so it only
# costs money while it's in use. Sign in first with `aws login --profile ai-sre`.

terraform {
  required_version = ">= 1.15"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.75"
    }
  }

  # The record of what exists lives in the bucket the bootstrap stack made. `make aws-init` adds
  # the bucket's name and the profile, because the name contains the account ID, which stays out
  # of the repository. use_lockfile stops two applies from running at once.
  backend "s3" {
    key          = "platform/terraform.tfstate"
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

data "aws_caller_identity" "current" {}
