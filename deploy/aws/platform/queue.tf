# The queue between alert intake and the agent's worker (sre_agent/outbox.py, decision 29).
#
# The database stays the record of what needs doing. A message only tells the worker that there is
# work, so a message that is lost, repeated or left over does no harm: the worker takes the most urgent
# queued investigation from the database, and checks the database once a minute anyway.
#
# - Encrypted at rest with a key SQS manages (SSE-SQS), which needs no KMS permissions.
# - Reachable only over TLS: the queue policy refuses any request made without it.
# - Only the agent's role may send to it, and only the workers' may receive (identities.tf). The fixer
#   has no AWS identity at all.
# - Free when idle. Requests cost 40 US cents a million after the first million each month.

resource "aws_sqs_queue" "investigations" {
  name                    = "${var.name}-investigations"
  sqs_managed_sse_enabled = true
  # The worker deletes a message within a second of receiving it. If it stops before then, the
  # message is visible again after this long.
  visibility_timeout_seconds = 30
  # A message that waited a day is no longer news: the worker will have found its work by then.
  message_retention_seconds = 86400
  # A message received 5 times without being deleted means the worker keeps failing just after
  # receiving it. It moves to the dead-letter queue, where it can be looked at.
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.dead_letters.arn
    maxReceiveCount     = 5
  })
}

resource "aws_sqs_queue" "dead_letters" {
  name                    = "${var.name}-investigations-dead"
  sqs_managed_sse_enabled = true
  # Longer than the queue's own day: a message keeps its first arrival time when it moves here.
  message_retention_seconds = 1209600
}

# Only the investigations queue may send its messages here.
resource "aws_sqs_queue_redrive_allow_policy" "dead_letters" {
  queue_url = aws_sqs_queue.dead_letters.id
  redrive_allow_policy = jsonencode({
    redrivePermission = "byQueue"
    sourceQueueArns   = [aws_sqs_queue.investigations.arn]
  })
}

locals {
  queues = {
    investigations = aws_sqs_queue.investigations
    dead_letters   = aws_sqs_queue.dead_letters
  }
}

data "aws_iam_policy_document" "queue_tls_only" {
  for_each = local.queues
  statement {
    sid       = "DenyWithoutTLS"
    effect    = "Deny"
    actions   = ["sqs:*"]
    resources = [each.value.arn]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_sqs_queue_policy" "tls_only" {
  for_each  = local.queues
  queue_url = each.value.id
  policy    = data.aws_iam_policy_document.queue_tls_only[each.key].json
}
