#!/usr/bin/env bash
# Print the commit the Pi may install: the newest commit of the branch that CI has promoted.
#
#   promoted_commit.sh <repo> <branch> <promoted branch> [deployed sha]
#
# CI moves the promoted branch ("stable") to each commit of the branch ("main") that passed its
# tests; see the "promote" job in .github/workflows/ci.yml. Reading it is a plain git fetch, so the
# Pi does not ask the GitHub API, whose hourly limit for the home address kept deploys waiting.
#
# Exit 0 and the sha on stdout: install it, or it is the one already installed.
# Exit 3: the promoted commit is not part of the branch, so CI did not put it there.
# Exit 4: the promoted commit is older than the installed one; the Pi never steps back by itself.
# Anything else: git failed (no network, no such branch yet); the caller tries again next minute.
set -euo pipefail

repo=$1 branch=$2 promoted=$3 deployed=${4:-}

git -C "$repo" fetch --quiet origin \
  "+refs/heads/$branch:refs/remotes/origin/$branch" \
  "+refs/heads/$promoted:refs/remotes/origin/$promoted"
sha=$(git -C "$repo" rev-parse "origin/$promoted")

if ! git -C "$repo" merge-base --is-ancestor "$sha" "origin/$branch"; then
  echo "$sha"
  exit 3
fi
if [ -n "$deployed" ] && [ "$sha" != "$deployed" ] \
  && git -C "$repo" merge-base --is-ancestor "$sha" "$deployed" 2>/dev/null; then
  echo "$sha"
  exit 4
fi
echo "$sha"
