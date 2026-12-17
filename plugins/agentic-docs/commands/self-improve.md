---
description: Analyze session changes and suggest retrospective improvements to AGENTS.md and ai-docs
argument-hint: "[--path PATH] [--scope full|changed]"
---

## Name
agentic-docs:self-improve

## Synopsis
```
/agentic-docs:self-improve [--path PATH] [--scope full|changed]
```

## Description
Analyze the current session's git diff and working-tree changes, then suggest
retrospective improvements to `AGENTS.md` and `ai-docs/` documentation. The
command evaluates what changed, why it may matter to future AI-assisted sessions,
and which documentation gaps or stale claims the changes expose.

This command **does not auto-apply changes** — it produces a prioritized list of
suggestions for the user to review and accept, modify, or reject.

Typical use cases:
- End-of-session retrospective: review what you built or fixed and capture
  learnings in documentation before they are forgotten
- Pre-PR documentation check: ensure AGENTS.md reflects new Makefile targets,
  environment variables, test commands, or architectural decisions introduced
  in the current branch
- Continuous improvement: identify patterns in repeated sessions that should
  become documented conventions

## Implementation

### Step 1: Resolve the target repository

Parse `$ARGUMENTS` for `--path` (default: current working directory) and
`--scope` (default: `changed`).

Resolve `--path` to an absolute directory. Confirm it is a git repository:
```bash
REPO_PATH=$(cd "${PATH_ARG:-.}" && pwd)
git -C "$REPO_PATH" rev-parse --git-dir >/dev/null 2>&1
```

### Step 2: Gather session changes

First, resolve the default branch dynamically — do not assume `main`:
```bash
_remote=$(git -C "$REPO_PATH" remote | head -1)
BASE_BRANCH=$(git -C "$REPO_PATH" symbolic-ref "refs/remotes/${_remote}/HEAD" 2>/dev/null \
  | sed "s|^refs/remotes/${_remote}/||") \
  || BASE_BRANCH=$(git -C "$REPO_PATH" rev-parse --abbrev-ref "${_remote}/HEAD" 2>/dev/null) \
  || BASE_BRANCH="main"
```
If neither method succeeds, ask the user which branch to compare against.

Collect all four categories of session changes using the resolved base branch:

- **(a) Committed branch changes**: `git diff ${BASE_BRANCH}..HEAD` — the full
  diff of commits on the current branch since it diverged from the base.
- **(b) Working-tree changes**: `git diff HEAD` — unstaged modifications to
  tracked files.
- **(c) Staged changes**: `git diff --cached` — changes added to the index but
  not yet committed.
- **(d) Untracked files**: `git ls-files --others --exclude-standard` — new
  files not yet tracked by git.

Use the scope argument to decide breadth:

- **changed** (default): Collect all four categories above, plus
  `git log --oneline ${BASE_BRANCH}..HEAD` for the commit history.
- **full**: Read the entire `AGENTS.md` and `ai-docs/` tree regardless of
  whether they changed.

For the `changed` scope, also collect:
- Files added or removed (`git diff --name-status ${BASE_BRANCH}..HEAD`)
- New Makefile targets, env vars, or CLI flags introduced in the diff
- New or modified test files and their patterns

### Step 3: Read existing documentation

Read the current state of documentation files. Prioritize:
1. `AGENTS.md` (or `CLAUDE.md` if it is a symlink to `AGENTS.md`)
2. `ai-docs/ARCHITECTURE.md`
3. `ai-docs/DEVELOPMENT.md`
4. `ai-docs/TESTING.md`
5. Any other markdown files under `ai-docs/`

If `--scope full`, read every file. If `--scope changed`, read only files that
appear in the diff or that document areas affected by the diff.

### Step 4: Analyze and generate suggestions

For each category below, compare all four change sets — committed branch
changes (a), working-tree changes (b), staged changes (c), and untracked
files (d) — against existing documentation and identify gaps, staleness, or
opportunities:

**4a. Build & development commands**
- New or changed Makefile targets not reflected in `AGENTS.md` or
  `ai-docs/DEVELOPMENT.md`
- New scripts, CLI tools, or container commands introduced but undocumented
- Changed default values (ports, timeouts, versions) that documentation still
  shows with old values

**4b. Architecture & design**
- New packages, controllers, or major code paths that `ARCHITECTURE.md` does
  not mention
- Changed dependency relationships (new imports, removed packages)
- New CRDs, API types, or webhook registrations

**4c. Testing patterns**
- New test directories, frameworks, or helpers not documented in `TESTING.md`
- Changed test commands or environment requirements
- New integration or e2e test patterns

**4d. Conventions & pitfalls**
- Patterns that appeared repeatedly in the session diff (naming conventions,
  error handling idioms, logging patterns) that could become documented
  conventions
- Workarounds or non-obvious decisions in the diff that future sessions would
  benefit from knowing
- Environment variables or feature flags the session relied on

**4e. Stale claims**
- Documentation assertions contradicted by the current diff (e.g., "this
  controller uses informers" when the diff shows a migration to watches)
- Version references that no longer match `go.mod`, `Dockerfile`, or
  `package.json`
- File paths referenced in documentation that the diff deletes or renames

### Step 5: Prioritize and present suggestions

Rank suggestions by impact:
1. **Stale/incorrect claims** — highest priority; mislead future sessions
2. **Missing critical commands** — undocumented build/test/deploy steps
3. **Architecture gaps** — new components without documentation
4. **Convention opportunities** — patterns worth codifying
5. **Minor improvements** — wording, formatting, additional examples

For each suggestion, include:
- **Category** and **priority** (critical / recommended / optional)
- **Target file** and approximate location
- **Current state** — what the documentation says now (or "missing")
- **Suggested change** — concrete text to add, update, or remove
- **Evidence** — the diff hunk, file, or pattern that motivates the suggestion

### Step 6: Summary

Present a summary table with counts per category and priority, then the
detailed suggestion list. Remind the user that no changes have been applied
and offer to apply accepted suggestions if requested.

## Examples

1. **End-of-session retrospective**:
   ```
   /agentic-docs:self-improve
   ```
   Analyzes uncommitted and branch changes, suggests AGENTS.md updates.

2. **Full documentation audit**:
   ```
   /agentic-docs:self-improve --scope full
   ```
   Reads all documentation and compares against the entire codebase.

3. **Specific repository**:
   ```
   /agentic-docs:self-improve --path /home/user/openshift/cluster-kube-apiserver-operator
   ```
   Analyzes changes in the specified repository.

## Return Value

A prioritized list of documentation improvement suggestions, each with:
- Category, priority, target file, current state, suggested change, and evidence
- Summary table with counts per category and priority
- No files are modified — suggestions are presented for user review only

## Arguments

- `--path PATH`: Path to the target repository (default: current working directory)
- `--scope full|changed`: Whether to analyze full documentation or only areas
  affected by the current session's changes (default: `changed`)
