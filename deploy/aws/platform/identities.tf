# Each program on the cluster gets its own AWS identity, with only the rights it needs, through EKS
# Pod Identity. A pod running as one of these Kubernetes service accounts gets temporary credentials
# for its role from the node's Pod Identity agent. No keys are stored anywhere.
#
#   agent (service account sre/investigator)   call the 2 Bedrock models; sign in to the database as sre_agent;
#                                              send to and receive from the investigations queue
#   fixer (service account sre/fixer)          sign in to the database as sre_fixer; nothing else
#
# Every other pod gets no AWS credentials at all: the nodes' metadata service doesn't answer pods
# (cluster.tf), and there are no other associations.

locals {
  workload_namespace = "sre"
  workloads = {
    agent = { service_account = "investigator", database_user = "sre_agent" }
    fixer = { service_account = "fixer", database_user = "sre_fixer" }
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

# The agent's language and embedding models, and nothing else on Bedrock. InvokeModel also covers the
# Converse API, which the agent uses for the language model.
data "aws_iam_policy_document" "agent_models" {
  statement {
    actions   = ["bedrock:InvokeModel"]
    resources = [for id in var.agent_model_ids : "arn:aws:bedrock:${var.region}::foundation-model/${id}"]
  }
}

resource "aws_iam_role_policy" "agent_models" {
  name   = "invoke-agent-models"
  role   = aws_iam_role.workload["agent"].id
  policy = data.aws_iam_policy_document.agent_models.json
}

# The agent's service both sends to the queue (its relay announces queued investigations) and receives
# from it (its worker). Nothing else: it can't purge the queue, change it or read the dead letters.
data "aws_iam_policy_document" "agent_queue" {
  statement {
    actions   = ["sqs:SendMessage", "sqs:ReceiveMessage", "sqs:DeleteMessage"]
    resources = [aws_sqs_queue.investigations.arn]
  }
}

resource "aws_iam_role_policy" "agent_queue" {
  name   = "investigations-queue"
  role   = aws_iam_role.workload["agent"].id
  policy = data.aws_iam_policy_document.agent_queue.json
}

resource "aws_eks_pod_identity_association" "workload" {
  for_each        = local.workloads
  cluster_name    = aws_eks_cluster.main.name
  namespace       = local.workload_namespace
  service_account = each.value.service_account
  role_arn        = aws_iam_role.workload[each.key].arn
}
