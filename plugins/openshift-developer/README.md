# openshift-developer

Executable workflows for OpenShift development.

These workflows are meant to be a common engine for different consumption models: 

- Developer's laptop
- Shared infrastructure like Prow for the OCPBUG autofix platform
- Slack chai-bot

 Each skill and command is a self-contained unit of work that any of these environments can invoke identically.

## Common workflows

### Pre-PR (author loop)

Run `/openshift-developer:jira-solve` for the end-to-end workflow. It analyzes the Jira issue, chooses a proportional skill chain, and invokes `implement`, `code-review:pre-commit-review`, `check-gates`, and `create-pr` when appropriate.

Run `/openshift-developer:preassessment` when only a read-only decision about planning readiness is needed. It returns structured JSON and does not create a plan, change Jira, implement code, or deliver work.

Run `/openshift-developer:jira-plan <ORIGINAL_ISSUE_KEY> <PLANNING_SUBTASK_KEY> [remote] [--ci]` to investigate both issues and deliver a repository-grounded planning document PR without implementing the feature. A Prow planning job invokes it with `--ci` in the selected repository workspace; a developer can invoke the same skill from a remote workspace using its workspace selector. This is an independent workflow and is not part of `jira-solve`.

Alternatively, invoke the building blocks directly when you need manual control:

1. `/openshift-developer:implement` — Implement the ticket or apply findings from `/code-review:pre-commit-review`.
2. `/openshift-developer:check-gates` — Loop until requirements, tests, lint, builds, production readiness, and a clean worktree are all satisfied.
3. `/openshift-developer:create-pr` — Push the completed branch and create the Jira-linked PR.

### OpenShift backport (chai-bot / RWS)

1. `/openshift-developer:backport` — coordinator playbook: plan the Jira clone
   chain with `ocp_backport_*` tools, open one cherry-pick PR per release branch,
   and monitor progression (used by Slack chai-bot).
2. `/openshift-developer:cherry-pick` — the agent applies the coordinator's
   BACKPORT BRIEF (`git cherry-pick -x`, conflict policy, tests, push). Never
   opens the PR.

### Post-PR (review loop)

1. `/openshift-developer:has-review-work` — Gate: `COMMENT_WORK` (review comments) and/or `CI_WORK` (new non-optional CI failures, or a `needs-rebase` label)?
2. `/openshift-developer:address-review-pr` — Fetch reviewer comments, categorize by priority, make code changes, post replies, and push.
3. `/openshift-developer:address-ci-failures` — Rebase when needed, triage failing CI checks; fix only PR-caused failures, report infra/pre-existing issues.

Repeat steps 1-3 until the PR is approved and CI is green or non-actionable failures are reported.

## What's included

### Plugins

- `jira` — Jira automation
- `ci` — OpenShift CI / Prow job analysis
- `golang` — Go development tools
- `prodsec-skills` — Product security skills
- `git` — Git workflow automation and utilities

### Skills

- **preassessment** — Read-only classification of Jira work as implementation-ready, planning-required, decomposition-required, or needing clarification.
- **jira-plan** — Investigate an implementation issue and its planning subtask, then create and deliver an actionable planning document without implementing the feature.
- **jira-refine** — Refine a Jira bug into an evidence-backed disposition (CLOSE, SOLVE, NEEDS_INFO, or NEED_HUMAN_ANALYSIS) and apply it to the ticket; a SOLVE also sets the Target Backport Versions the fix should reach.
- **jira-solve** — Central Jira workflow orchestrator that chooses implementation, review, gate, and delivery skills based on ticket complexity.
- **implement** — Implement Jira requirements or apply local pre-commit review findings.
- **address-review-precommit** — Deprecated compatibility alias for `implement`; retained temporarily for existing Chai callers.
- **check-gates** — Fix and revalidate until tests, lint, builds, issue requirements, production readiness, and git cleanliness all pass.
- **create-pr** — Push a completed feature branch and create a Jira-linked pull request.
- **generate-test-plan** — Generate a comprehensive manual testing guide from a Jira issue, GitHub PR URLs, or both.
- **address-review-pr** — Fetch and address PR review comments: categorizes by priority, makes code changes, posts replies, and pushes. Does not handle CI failures.
- **address-ci-failures** — Rebase when the PR needs it, then triage failing CI checks; fix only failures caused by the PR's changes, report infra/pre-existing/flake issues instead of out-of-scope fixes.
- **has-review-work** — Read-only gate: `COMMENT_WORK` (unanswered authorized review comments) and `CI_WORK` (new non-optional CI failures, or a `needs-rebase` label) for follow-up agents.
- **pr-risk-assessment** — Read-only risk tier (Low, Moderate, Critical) of a pull request from its runtime change and the blast radius of a defect, with an auditable reason; chai-bot uses it to label PRs for risk-based review. Repository specifics come from the repository's own `AGENTS.md`.

### Hooks

- **ensure-precommit** — On `SessionStart`, installs pre-commit and pre-push hooks via `pre-commit` if the repo has a `.pre-commit-config.yaml`. Fails if `pre-commit` is not installed. Every commit and push is then gated by the repo's hooks at zero ongoing token cost.

### MCP Servers

- **atlassian** — Atlassian MCP server (`https://mcp.atlassian.com/v1/mcp`)

## Prerequisites

- `pre-commit` — hook manager (`pip install pre-commit` or `brew install pre-commit`)
- `gitlint` — commit message linter (`pip install gitlint`)
- `gopls` — Go language server (`go install golang.org/x/tools/gopls@latest`)
- `gh` — GitHub CLI, authenticated (`brew install gh`)
- `PyYAML` — YAML parser for OWNERS files (`pip install pyyaml`)

## Installation

Add the marketplaces (one-time):

```sh
claude plugin marketplace add openshift-eng/ai-helpers
claude plugin marketplace add RedHatProductSecurity/prodsec-skills
```

Install the bundle:

```sh
claude plugin install openshift-developer@ai-helpers
```

For Codex, install the marketplace plugin and its solve-workflow dependencies:

```sh
codex plugin add openshift-developer@ai-helpers
codex plugin add jira@ai-helpers
codex plugin add ci@ai-helpers
codex plugin add golang@ai-helpers
codex plugin add git@ai-helpers
codex plugin add code-review@ai-helpers
```

Then run the workflow from the target product repository:

```text
/openshift-developer:jira-solve OCPBUGS-12345
```

For a local feature branch before it is merged, point the marketplace lookup at the checkout
for that invocation:

```sh
codex -c 'marketplaces.ai-helpers.source_type="local"' \
  -c 'marketplaces.ai-helpers.source="/path/to/ai-helpers"' \
  plugin add openshift-developer@ai-helpers
```

Codex must also have Jira MCP access. The workflow remains read-only during triage; Jira writes
and implementation actions follow the normal approval and repository-workflow rules.

If Codex stops because a required dependency is missing, it should report the missing plugin and
the blocked workflow step. After approval, install the named dependency with `codex plugin add`
and retry; do not silently continue with a reduced solve chain.

## Note for non-Claude Code editors

This bundle can also be installed via APM with `--target`:

```sh
apm install openshift-eng/ai-helpers/plugins/openshift-developer --global --target cursor
```
