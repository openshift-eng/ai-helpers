# NI&D Team Plugin

Development and workflow tools for the Network Ingress & DNS team.

## Prerequisites

- GitHub CLI (`gh`) authenticated interactively with `read:project` and `project` scopes, or via `GH_TOKEN` / `GITHUB_TOKEN` (including GitHub App installation tokens with organization Projects read/write access)
- Jira read access via `acli` locally, or headless credentials (`JIRA_CLIENT_ID` + `JIRA_CLIENT_SECRET` for an Atlassian OAuth 2.0 service account, or `JIRA_USERNAME` + `JIRA_API_TOKEN` — set `JIRA_CLOUD_ID` or `JIRA_URL` as well when using a scoped API token)

## Installation

Add to your Claude Code settings:

```json
{
  "enabledPlugins": {
    "nid-team@ai-helpers": true
  }
}
```

## Commands

The plugin also exposes `sync-pr-dashboard` and `nudge-prs` as Codex skills.
Select either workflow from Codex's skill picker. The skills follow the same
command instructions and use the bundled scripts and shared team configuration.

### `/nid-team:sync-pr-dashboard`

Syncs the [NI&D PR Review](https://github.com/orgs/openshift/projects/28) GitHub Projects board. Populates PR Author, Area, and Author Type fields, syncs reviewer assignments to GitHub, adds shared repo and docs PRs, and uses AI to classify ambiguous areas.

Shared-repo discovery includes team authors, assignees, and actual reviewers.
GitHub review requests never qualify a PR for inclusion.
It tracks open PRs and merges from the last seven days so completed
reviews are accounted for between syncs. BGP Cloud Connector and its related
release CI changes use the **BGP** Area.

Every sync orders open PRs by when they were added to the dashboard, newest
first. This brings recent additions into the initially loaded rows of grouped
views such as All. Ordering changes preserve item IDs and fields, and a repeat
run makes no moves when the PRs are already ordered. Views with an explicit
sort retain their own display order; longer groups still load in pages.

### `/nid-team:nudge-prs` (experimental)

Sends automated reminder comments on high-priority assigned PRs that have had no human activity for a configurable number of days. This command is experimental and may be removed in the future.

