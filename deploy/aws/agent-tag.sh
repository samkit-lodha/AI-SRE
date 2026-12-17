#!/usr/bin/env bash
# Prints the tag of the agent's image: push-images.sh builds it under this tag, and deploy.sh runs it.
#
#   <commit>                  the files the image is built from are committed: the last commit that
#                             changed them, so a commit of docs alone doesn't call for a new image
#   <commit>-test-<content>   they have changes that aren't committed yet, so a step can be tried on
#                             EKS before it's committed. <content> is a hash of exactly those files as
#                             they are now, so the tag still says what's inside, and any further change
#                             makes a new tag (the registry never overwrites one).
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

files=(sre_agent deploy/agent pyproject.toml uv.lock)
commit=$(git log -1 --format=%h --abbrev=12 -- "${files[@]}")

if [ -z "$(git status --porcelain -- "${files[@]}")" ]; then
  echo "$commit"
  exit
fi

# Stage the files as they are now in a copy of git's index, never the real one, and hash the list of
# their names and contents. Files git ignores are left out, as they are from the image.
index=$(mktemp)
trap 'rm -f "$index"' EXIT
cp "$(git rev-parse --git-path index)" "$index"
GIT_INDEX_FILE=$index git add --all -- "${files[@]}"
content=$(GIT_INDEX_FILE=$index git ls-files --stage -- "${files[@]}" | git hash-object --stdin)
echo "$commit-test-${content:0:12}"
