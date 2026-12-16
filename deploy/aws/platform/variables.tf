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

variable "name" {
  description = "Name of the cluster, and the start of every other resource's name."
  type        = string
  default     = "ai-sre"
}

variable "vpc_cidr" {
  description = "The private address range of the network. Any range that doesn't clash with yours."
  type        = string
  default     = "10.20.0.0/16"
}

variable "kubernetes_version" {
  description = "Kubernetes version. 1.37 is in standard support until December 2027."
  type        = string
  default     = "1.37"
}

variable "node_instance_type" {
  description = "Server type for the nodes. t4g is ARM (Graviton), like the Mac the images are built on."
  type        = string
  default     = "t4g.large" # 2 vCPUs, 8 GiB
}

variable "node_count" {
  description = "How many nodes to run. A new account may run 8 vCPUs, so at most 3 of this type."
  type        = number
  default     = 2
}

variable "postgres_version" {
  description = "PostgreSQL major version, the same as the local database's."
  type        = string
  default     = "17"
}

variable "database_instance_class" {
  description = "Database server size. db.t4g.micro is ARM with 2 vCPUs and 1 GiB, enough for the agent's few connections."
  type        = string
  default     = "db.t4g.micro"
}

variable "agent_model_ids" {
  description = "The Bedrock models the agent may call: its language model and its embedding model. Keep in step with SRE_MODEL_ID and SRE_EMBEDDING_MODEL_ID."
  type        = list(string)
  default     = ["openai.gpt-oss-120b-1:0", "amazon.titan-embed-text-v2:0"]
}

variable "api_allowed_cidrs" {
  description = "Addresses allowed to reach the cluster's API from the internet. `make aws-up` sets this machine's address."
  type        = list(string)

  validation {
    condition = (
      length(var.api_allowed_cidrs) > 0
      && alltrue([for cidr in var.api_allowed_cidrs : can(cidrhost(cidr, 0))])
      && !contains(var.api_allowed_cidrs, "0.0.0.0/0")
    )
    error_message = "Give at least one valid address range, such as 203.0.113.7/32, and not the whole internet (0.0.0.0/0)."
  }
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

variable "approvers" {
  description = "ARNs of IAM users who may approve or reject fixes, besides the administrator, who already may. Each gets only the group ai-sre-approvers in Kubernetes. Prefer users to roles: whoever assumes a role picks its session name, which is part of the name Kubernetes gives them."
  type        = list(string)
  default     = []
}
