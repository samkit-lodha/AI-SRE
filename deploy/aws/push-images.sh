#!/usr/bin/env bash
# Builds the platform's images for the cluster's ARM nodes and uploads them to the ECR registry.
# Run it with `make aws-images`, after `make aws-registry` has made the registry.
#
#   ai-sre/shop:1.0.0 and :1.1.0   the shop's two releases (1.1.0 is the faulty one in the tests)
#   ai-sre/sre-agent:<commit>      the agent and the fixer, tagged with the git commit they were built from
#
# Tags can't be overwritten in the registry, so a tag that is already there is skipped. A change to
# the shop's code needs a new release number. A change to the agent needs a new commit.
set -euo pipefail

profile=${AWS_PROFILE_NAME:-ai-sre}
region=${AWS_REGION_NAME:-ap-southeast-2}
cd "$(git rev-parse --show-toplevel)"

# Each tag must say exactly what's inside, so the files the images are built from must be committed.
if [ -n "$(git status --porcelain -- apps/shop sre_agent deploy/agent pyproject.toml uv.lock)" ]; then
  echo "The image files have changes that aren't committed. Commit them first:" >&2
  git status --short -- apps/shop sre_agent deploy/agent pyproject.toml uv.lock >&2
  exit 1
fi

account=$(aws sts get-caller-identity --profile "$profile" --query Account --output text) ||
  { echo "Sign in first: aws login --profile $profile" >&2; exit 1; }
registry="$account.dkr.ecr.$region.amazonaws.com"
ecr() { aws ecr --profile "$profile" --region "$region" "$@"; }

for repo in ai-sre/shop ai-sre/sre-agent; do
  ecr describe-repositories --repository-names "$repo" >/dev/null 2>&1 ||
    { echo "The registry has no repository $repo. Run make aws-registry first." >&2; exit 1; }
done

# Docker keeps the registry's sign-in (valid for 12 hours) only while this script runs.
ecr get-login-password | docker login --username AWS --password-stdin "$registry" >/dev/null
trap 'docker logout "$registry" >/dev/null' EXIT

# push <repository> <tag> <docker build arguments...>
push() {
  local repo=$1 tag=$2
  shift 2
  if ecr describe-images --repository-name "$repo" --image-ids imageTag="$tag" >/dev/null 2>&1; then
    echo "$repo:$tag is already in the registry, skipped"
    return
  fi
  echo "Building $repo:$tag"
  # One image per tag: no provenance or SBOM attachments, which would turn the tag into an index of
  # several manifests that the registry's clean-up rule could take apart.
  # On the newest base image, with today's date passed to the Dockerfiles' Debian security-update
  # step, so its cached result from an earlier day isn't reused.
  docker build --quiet --pull --platform linux/arm64 --provenance=false --sbom=false \
    --build-arg DEBIAN_UPDATES="$(date -u +%Y-%m-%d)" -t "$registry/$repo:$tag" "$@" >/dev/null
  docker push --quiet "$registry/$repo:$tag" >/dev/null
  docker image rm "$registry/$repo:$tag" >/dev/null
  echo "Pushed $repo:$tag"
}

push ai-sre/shop 1.0.0 --build-arg RELEASE=1.0.0 apps/shop
push ai-sre/shop 1.1.0 --build-arg RELEASE=1.1.0 apps/shop
# Tagged with the last commit that changed what goes into the image, so a commit of docs alone
# doesn't call for a new one.
push ai-sre/sre-agent "$(git log -1 --format=%h --abbrev=12 -- sre_agent deploy/agent pyproject.toml uv.lock)" \
  -f deploy/agent/Dockerfile .

# Every pushed image is checked for known vulnerabilities. Show what the checks found.
echo
echo "Vulnerability scan results (counts by severity):"
for repo in ai-sre/shop ai-sre/sre-agent; do
  for tag in $(ecr describe-images --repository-name "$repo" --query 'imageDetails[].imageTags[]' --output text); do
    ecr wait image-scan-complete --repository-name "$repo" --image-id imageTag="$tag" 2>/dev/null || true
    counts=$(ecr describe-image-scan-findings --repository-name "$repo" --image-id imageTag="$tag" \
      --query 'imageScanFindings.findingSeverityCounts' --output json 2>/dev/null || echo '"not finished yet"')
    echo "  $repo:$tag  $(echo "$counts" | tr -d ' \n')"
  done
done
