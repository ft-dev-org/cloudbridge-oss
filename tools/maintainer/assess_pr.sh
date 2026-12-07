#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 CloudBridge contributors
# SPDX-License-Identifier: AGPL-3.0-only
#
# Assesses ONE pull request: risk label and the contributor summary comment (docs/governance/contribution-pipeline.md).
#
#     assess_pr.sh <pr-number>        (env: GH_TOKEN, REPO, RUNNER_TEMP)
#
# Runs in .github/workflows/pr-assess.yml from the DEFAULT branch checkout. It reads the pull request only through
# the GitHub API and never checks out, builds or runs anything from it. Contributor-controlled strings never reach a
# shell: file names go from the API into a file parsed in Python, and the comment shows our rule names only.
set -euo pipefail

PR="${1:-}"
case "$PR" in '' | *[!0-9]*) echo "::error::invalid pull request number"; exit 1 ;; esac
: "${REPO:?}" "${RUNNER_TEMP:?}"
here="$(cd "$(dirname "$0")" && pwd)"
work="$RUNNER_TEMP/pr-$PR"
mkdir -p "$work"

# Risk class: computed from main's classifier and CODEOWNERS on the API file list (fail closed on any doubt). The file
# list must belong to one revision (head AND base): if the pull request moves or is retargeted while it is read, read
# it again (at most 3 times), then fail closed. Nothing is published from a list that may mix two revisions. Later
# changes are picked up by the next run (every push triggers one, and a sweep runs every 30 minutes).
stable=""
for _attempt in 1 2 3; do
  gh api "repos/$REPO/pulls/$PR" > "$work/pr.json"
  state="$(jq -r .state "$work/pr.json")"
  [ "$state" = "open" ] || { echo "pull request $PR is $state: nothing to do"; exit 0; }
  changed="$(jq -r .changed_files "$work/pr.json")"
  case "$changed" in '' | *[!0-9]*) echo "::error::unreadable changed_files"; exit 1 ;; esac
  gh api --paginate "repos/$REPO/pulls/$PR/files?per_page=100" --jq '.[]' | jq -s '.' > "$work/files.json"
  rev="$(jq -r '.head.sha + " " + .base.sha + " " + .base.ref' "$work/pr.json")"
  now="$(gh api "repos/$REPO/pulls/$PR" --jq '.head.sha + " " + .base.sha + " " + .base.ref')"
  if [ "$rev" = "$now" ]; then stable=1; break; fi
  echo "pull request $PR moved while it was read: reading it again"
done
[ -n "$stable" ] || { echo "::error::pull request $PR kept moving during assessment"; exit 1; }
author="$(jq -r .user.login "$work/pr.json")"
assoc="$(jq -r .author_association "$work/pr.json")"
python3 -I "$here/classify_pr.py" "$work/files.json" --changed-files "$changed" > "$work/risk.json"
risk="$(jq -r .risk "$work/risk.json")"
case "$risk" in low | medium | high) ;; *) echo "::error::unexpected risk class"; exit 1 ;; esac

# Exactly one risk label: if it is already right, write nothing; otherwise add ours first, then remove the others, then
# verify. An interruption therefore never removes an existing label before ours is in place (two labels read as "not
# assessed", never as low), and a failure here fails closed in the caller.
risk_labels() {
  gh api "repos/$REPO/issues/$PR/labels?per_page=100" --jq '[.[].name | select(startswith("risk: "))] | join(",")'
}
labels="$(risk_labels)"
if [ "$labels" != "risk: $risk" ]; then
  gh api -X POST "repos/$REPO/issues/$PR/labels" -f "labels[]=risk: $risk" > /dev/null
  for r in low medium high; do
    if [ "$r" != "$risk" ]; then
      gh api -X DELETE "repos/$REPO/issues/$PR/labels/risk:%20$r" > /dev/null 2>&1 || true
    fi
  done
  labels="$(risk_labels)"
  if [ "$labels" != "risk: $risk" ]; then echo "::error::risk labels are not exactly one"; exit 1; fi
fi
# The label must describe the current revision: if the pull request moved while we wrote it, fail closed (the caller
# labels it high) and let the run that the new push triggered assess it again.
if [ "$(gh api "repos/$REPO/pulls/$PR" --jq '.head.sha + " " + .base.sha + " " + .base.ref')" != "$rev" ]; then
  echo "::error::pull request $PR moved during assessment"; exit 1
fi
echo "pull request $PR: risk $risk"

# One sticky contributor comment (not for Dependabot: dependency updates follow docs/governance/dependency-policy.md).
# The label above is the security-relevant result; a failure from here on only warns, so it cannot override it.
[ "$author" = "dependabot[bot]" ] && exit 0
trap 'echo "::warning::contributor comment for pull request $PR was not updated"; exit 0' ERR
python3 -I "$here/pr_summary.py" "$work/risk.json" "$author" "$assoc" > "$work/comment.md"
marker='<!-- cloudbridge-contribution-assessment -->'
gh api --paginate "repos/$REPO/issues/$PR/comments?per_page=100" \
  --jq ".[] | select(.user.login == \"github-actions[bot]\" and (.body | startswith(\"$marker\"))) | {id, body}" \
  > "$work/existing.json"
existing="$(jq -rs '.[0].id // empty' "$work/existing.json")"
jq -Rs --arg m "$marker" '{body: ($m + "\n" + .)}' < "$work/comment.md" > "$work/body.json"
if [ -n "$existing" ]; then
  if [ "$(jq -rs '.[0].body' "$work/existing.json")" = "$(jq -r .body "$work/body.json")" ]; then exit 0; fi
  gh api -X PATCH "repos/$REPO/issues/comments/$existing" --input "$work/body.json" > /dev/null
else
  gh api -X POST "repos/$REPO/issues/$PR/comments" --input "$work/body.json" > /dev/null
fi
