variable "region" {
  description = "The AWS region for everything in this project."
  type        = string
  default     = "ap-southeast-2"
}

variable "profile" {
  description = "The AWS CLI profile to sign in with, set up by `aws login --profile ai-sre`."
  type        = string
  default     = "ai-sre"
}

variable "repositories" {
  description = "One repository per image. The load generator runs the shop image, and the fixer the agent's."
  type        = list(string)
  default     = ["ai-sre/shop", "ai-sre/sre-agent"]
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
