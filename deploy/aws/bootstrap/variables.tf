variable "region" {
  description = "The AWS region for everything in this project. Bedrock already runs here."
  type        = string
  default     = "ap-southeast-2"
}

variable "profile" {
  description = "The AWS CLI profile to sign in with, set up by `aws login --profile ai-sre`."
  type        = string
  default     = "ai-sre"
}

variable "tags" {
  description = "Put on every resource, so the project's resources and costs can be found."
  type        = map(string)
  default = {
    Project    = "ai-sre"
    ManagedBy  = "terraform"
    Repository = "AI-SRE"
  }
}
