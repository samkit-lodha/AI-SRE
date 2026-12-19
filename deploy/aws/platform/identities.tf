# Each program on the cluster gets its own AWS identity, with only the rights it needs, through EKS
# Pod Identity. A pod running as one of these Kubernetes service accounts gets temporary credentials
# for its role from the node's Pod Identity agent. No keys are stored anywhere.
#
#   agent (service account sre/investigator)   sign in to the database as sre_agent; send to the
#                                              investigations queue
#   worker (service account sre/worker)        sign in to the database as sre_agent; receive from and
#                                              delete from the investigations queue; call the 2 Bedrock models
#
# The fixer (service account sre/fixer) has no AWS identity at all. Since step 10 of Phase 4 it works from
# its own cluster alone, through Kubernetes objects, and never signs in to the database (decision 45).
#
# Every other pod gets no AWS credentials at all: the nodes' metadata service doesn't answer pods
# (cluster.tf), and there are no other associations.

locals {
  workload_namespace = "sre"
  workloads = {
    agent  = { service_account = "investigator", database_user = "sre_agent" }
    worker = { service_account = "worker", database_user = "sre_agent" }
  }
}

# Only EKS Pod Identity may hand out these roles, and only to the one service account in this cluster
# that each role is for. EKS tags every session with the pod's cluster, namespace and service account,
# so a wrong association elsewhere still can't use the role.
data "aws_iam_policy_document" "workload_assume" {
  for_each = local.workloads
  statement {
    sid     = "AllowEksAuthToAssumeRoleForPodIdentity"
    actions = ["sts:AssumeRole", "sts:TagSession"]
    principals {
      type        = "Service"
      identifiers = ["pods.eks.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/eks-cluster-name"
      values   = [aws_eks_cluster.main.name]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/kubernetes-namespace"
      values   = [local.workload_namespace]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/kubernetes-service-account"
      values   = [each.value.service_account]
    }
  }
}

resource "aws_iam_role" "workload" {
  for_each           = local.workloads
  name               = "${var.name}-${each.key}"
  description        = "The ${each.key} on EKS, through Pod Identity"
  assume_role_policy = data.aws_iam_policy_document.workload_assume[each.key].json
}

# Signing in to the database as the program's own user, with a 15-minute token instead of a password.
# The users are made by deploy/aws/database-users.sql.
data "aws_iam_policy_document" "database" {
  for_each = local.workloads
  statement {
    actions = ["rds-db:connect"]
    resources = [
      "arn:aws:rds-db:${var.region}:${data.aws_caller_identity.current.account_id}:dbuser:${aws_db_instance.main.resource_id}/${each.value.database_user}"
    ]
  }
}

resource "aws_iam_role_policy" "database" {
  for_each = local.workloads
  name     = "database-sign-in"
  role     = aws_iam_role.workload[each.key].id
  policy   = data.aws_iam_policy_document.database[each.key].json
}

# The language and embedding models, and nothing else on Bedrock, for the workers alone: only they
# investigate. InvokeModel also covers the Converse API, which they use for the language model.
data "aws_iam_policy_document" "worker_models" {
  statement {
    actions   = ["bedrock:InvokeModel"]
    resources = [for id in var.agent_model_ids : "arn:aws:bedrock:${var.region}::foundation-model/${id}"]
  }
}

resource "aws_iam_role_policy" "worker_models" {
  name   = "invoke-agent-models"
  role   = aws_iam_role.workload["worker"].id
  policy = data.aws_iam_policy_document.worker_models.json
}

# The agent only sends to the queue: its relay announces queued investigations. The workers only
# receive and delete: each message wakes one of them. Neither can purge the queue, change it or read the
# dead letters.
data "aws_iam_policy_document" "agent_queue" {
  statement {
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.investigations.arn]
  }
}

resource "aws_iam_role_policy" "agent_queue" {
  name   = "investigations-queue"
  role   = aws_iam_role.workload["agent"].id
  policy = data.aws_iam_policy_document.agent_queue.json
}

data "aws_iam_policy_document" "worker_queue" {
  statement {
    actions   = ["sqs:ReceiveMessage", "sqs:DeleteMessage"]
    resources = [aws_sqs_queue.investigations.arn]
  }
}

resource "aws_iam_role_policy" "worker_queue" {
  name   = "investigations-queue"
  role   = aws_iam_role.workload["worker"].id
  policy = data.aws_iam_policy_document.worker_queue.json
}

resource "aws_eks_pod_identity_association" "workload" {
  for_each        = local.workloads
  cluster_name    = aws_eks_cluster.main.name
  namespace       = local.workload_namespace
  service_account = each.value.service_account
  role_arn        = aws_iam_role.workload[each.key].arn
}
