#!/bin/bash
# before_each hook for the generate-test-plan eval: check out the case's target
# repository (repo_url at repo_ref in input.yaml) at the root of its workspace.
# Cases without a repo_url are left alone.
#
# The harness commits the files it stages, so a plain checkout of another
# repository deletes them, the Jira guard included, and the guard then blocks
# every tool call. Start an empty branch instead: the checkout then removes
# nothing, and still fails if the target has a file of the same name.
set -euo pipefail

field() { sed -n "s/^$1:[[:space:]]*[\"']\{0,1\}\([^\"'#[:space:]]*\).*/\1/p" "${CASE_INPUT}"; }
repo_url="$(field repo_url)"
repo_ref="$(field repo_ref)"
[ -n "${repo_url}" ] || exit 0
[ -n "${repo_ref}" ] || { echo "repo_url without repo_ref in ${CASE_INPUT}" >&2; exit 1; }

cd "${CASE_WORKSPACE}"
git ls-files > .git/staged-by-harness
# Links to this repository (CLAUDE.md, scripts/) collide with the target's own.
find . -maxdepth 1 -type l -delete

for attempt in 1 2 3; do
  git fetch -q --depth 1 "${repo_url}" "${repo_ref}" && break
  [ "${attempt}" -lt 3 ] || exit 1
  sleep $((attempt * 5))
done
git symbolic-ref HEAD refs/heads/eval-target
git read-tree --empty
git read-tree -m -u FETCH_HEAD
git update-ref HEAD FETCH_HEAD
git remote add origin "${repo_url}"

while read -r path; do
  [ -L "${path}" ] || [ -e "${path}" ] || case "${path}" in
    CLAUDE.md|scripts) ;;
    *) echo "checkout removed ${path}" >&2; exit 1 ;;
  esac
done < .git/staged-by-harness
{ git ls-files --others --exclude-standard | sed 's|^|/|'; echo /output/; echo /.staged-plugins/; echo /subagents/; } >> .git/info/exclude
echo "checked out ${repo_url} at $(git rev-parse HEAD)"
