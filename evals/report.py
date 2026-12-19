"""Saving a test's report in evals/results, without the AWS account's number.

On EKS, what a test records can name the AWS account: Kubernetes records the shop's images by their
address in the image registry, and an AWS error names the identity it refused. Every report is saved with
the number replaced by `<account>`, as the docs write it, by sre_agent.privacy.save, which `sre export`
uses too.
"""

from sre_agent.privacy import ACCOUNT, save, without_account

__all__ = ["ACCOUNT", "save", "without_account"]
