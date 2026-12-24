---
description: Sync the NI&D GitHub Project board — populate PR authors, sync reviewers to assignees, add shared repo PRs, classify areas
argument-hint: ""
---

## Name

nid-team:sync-pr-dashboard

## Synopsis

```bash
/nid-team:sync-pr-dashboard
```

## Description

Syncs the NI&D PR Review GitHub Project board (https://github.com/orgs/openshift/projects/28). Runs a script for deterministic operations, then uses AI to classify ambiguous PR areas.

## Prerequisites

- GitHub CLI (`gh`) authenticated interactively (`read:project` and `project` scopes) or via `GH_TOKEN` / `GITHUB_TOKEN` (PAT or GitHub App installation token with organization Projects read/write access)
- Jira access to `OCPBUGS`, `NE`, and `OSDOCS`: either `acli` installed and authenticated locally, or headless credentials set via `JIRA_CLIENT_ID` + `JIRA_CLIENT_SECRET` (+ optional `JIRA_CLOUD_ID`) for an OAuth 2.0 service account, or `JIRA_USERNAME` + `JIRA_API_TOKEN` (+ `JIRA_CLOUD_ID` or `JIRA_URL` when using a scoped Atlassian API token)
- Access to the openshift org

## Implementation

### Step 1: Run the sync script

Run `${CLAUDE_PLUGIN_ROOT}/scripts/pr-dashboard/sync-dashboard.sh`.

This handles:
- **PR Author** — Populates blank "PR Author" fields with display names
- **Reviewer Sync** — When Primary or Secondary Reviewer is set, comments `/assign @user` on the PR if not already assigned
- **Shared Repo PRs** — Adds PRs authored by, assigned to, or actually reviewed by team members in shared repos (defined in `config.sh`). GitHub review requests never qualify a PR for inclusion. Includes open PRs and merges from the last `SHARED_MERGED_DAYS` days (default 7); newly discovered merged PRs are marked Done.
- **Area (deterministic)** — Sets Area for repos with obvious mappings (defined in `REPO_TO_AREA` in `config.sh`)
- **Open PR order** — Keeps open PRs ordered by when they were added to the dashboard, newest first. This brings recent additions into the initially loaded rows of grouped views such as All. The step paginates through all open PRs, changes only item positions, and makes no moves when already ordered. It applies to views using the project's manual order; GitHub still loads longer groups in pages.

### Step 2: Classify ambiguous PR areas with AI

After the script completes, run the helper script to get structured data on unclassified items:

```bash
${CLAUDE_PLUGIN_ROOT}/scripts/pr-dashboard/list-unclassified-areas.sh
```

This outputs each unclassified item with its item ID, repo, PR number, title, URL, and changed files.

For each item in the output, classify into one of these areas based on the title and changed files:

| Area | Option ID | Signals |
|---|---|---|
| **GWAPI** | `196a759b` | Files in `pkg/operator/controller/gateway*`, `pkg/operator/controller/gatewayclass*`, title mentions gateway/istio/sail/GWAPI/noOLM, api changes to gateway fields |
| **Router** | `667048b1` | Files in `pkg/operator/controller/ingress*`, router template changes, HAProxy config, route-controller-manager, IngressController API changes |
| **DNS** | `c2935ddd` | DNS-related api changes, coredns plugins |
| **ExDNS** | `b02c7810` | External DNS related changes |
| **ALBO** | `a6184328` | ALB related changes |
| **BGP** | `043d3184` | BGP Cloud Connector changes; related release CI files under `ci-operator/config/openshift/bgp-cloud-connector/`, `ci-operator/jobs/openshift/bgp-cloud-connector/`, or `ci-operator/step-registry/bgp-cloud-connector/` |
| **Misc** | `1ec39a5b` | OWNERS file updates, CI/Prow config, AGENTS.md, coderabbit config, repo meta, go bumps that span areas, docs that don't fit another area |
| **AI** | `9f9c29ab` | ai-helpers plugin PRs, MCP server tooling, Claude Code skills and agents |

4. Set the Area field:
```bash
gh project item-edit --project-id PVT_kwDOAAwXEc4BbxeH --id {item_id} --field-id PVTSSF_lADOAAwXEc4BbxeHzhW9Lxw --single-select-option-id {area_option_id}
```

5. Print what was classified: `SET AREA: repo#number → Area (reason)`

For release PRs specifically configuring or testing BGP Cloud Connector, use **BGP**, including CI/Prow changes. Apply this component-specific classification before the generic **Misc** rule. If the PR is clearly meta/repo-maintenance (OWNERS, CI config, go bumps spanning areas), use **Misc**. For feature/bug PRs that are ambiguous, default to **Router**.

### Step 3: Report summary

After the script and AI classification complete, output a summary table of all changes made during this sync. Use clickable markdown links for each PR. Group by operation type:

**Example output format:**

### Sync Summary

| Operation | PR | Detail |
|---|---|---|
| PR Author | [CIO#1503](https://github.com/openshift/cluster-ingress-operator/pull/1503) | → Ishmam A. |
| Shared PR Added | [release#81764](https://github.com/openshift/release/pull/81764) | by rhamini3 |
| Reviewer Assigned | [images#242](https://github.com/openshift/images/pull/242) | → @candita |
| Area (script) | [CDO#482](https://github.com/openshift/cluster-dns-operator/pull/482) | → DNS |
| Area (AI) | [CIO#1503](https://github.com/openshift/cluster-ingress-operator/pull/1503) | → GWAPI |
| Author Type | [CIO#1503](https://github.com/openshift/cluster-ingress-operator/pull/1503) | → Team |
| Jira Priority | [CDO#482](https://github.com/openshift/cluster-dns-operator/pull/482) | → High |
| Position | [router#888](https://github.com/openshift/router/pull/888) | → 8 in open PR order (newest dashboard additions first) |

If nothing changed for an operation, omit it from the table.
Include `POSITION:` changes from the script in the summary, and report an ordering error if the script fails to verify the final order.

If there were any reviewer assignments (including "Other") during this sync, also output a **PR Scrub Assignments** section in markdown bullet list format with clickable links and PR titles. Use this format:

**PR Scrub Assignments**

- [CIO#1456 — OCPBUGS-98310: Bump sail-operator install library to OSSM 3.4.0](https://github.com/openshift/cluster-ingress-operator/pull/1456) → @rikatz, @rhamini3
- [CIO#1469 — OCPBUGS-88353: Ensure canary cert matches the default ingress controller's cert](https://github.com/openshift/cluster-ingress-operator/pull/1469) → @bentito

Get the full PR title from the script output or via `gh pr view`. For "Other" assignments, show "→ Other" instead of a username.

After the PR Scrub Assignments, query for PRs that merged without ever being assigned a reviewer. Run:

```bash
gh project item-list 28 --owner openshift --format json --limit 2000 | python3 -c "
import json, sys, subprocess, datetime
data = json.load(sys.stdin)
one_week_ago = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=7)
results = []
for item in data['items']:
    c = item.get('content', {})
    if c.get('type') != 'PullRequest': continue
    if item.get('primary Reviewer', ''): continue
    repo = c.get('repository', '')
    number = c.get('number', '')
    title = c.get('title', '')
    r = subprocess.run(['gh','pr','view',str(number),'-R',repo,'--json','state,mergedAt','-q','.state + \" \" + .mergedAt'], capture_output=True, text=True)
    parts = r.stdout.strip().split(' ', 1)
    if len(parts) == 2 and parts[0] == 'MERGED':
        try:
            merged_at = datetime.datetime.fromisoformat(parts[1].replace('Z', '+00:00'))
            if merged_at >= one_week_ago:
                results.append((repo, number, title, merged_at.strftime('%Y-%m-%d')))
        except: pass
print(len(results))
for repo, number, title, date in results:
    short_repo = repo.split('/')[-1]
    print(f'{short_repo}#{number}|{repo}|{title}|{date}')
"
```

Output the result as a header and bulleted list with clickable links:

**PRs Merged Without an Assigned Reviewer in the last week: {count}**

- [router#818 — OCPBUGS-86729: Prevent SSRF via FQDN-typed EndpointSlices](https://github.com/openshift/router/pull/818) (2026-08-10)
- [release#83065 — NE-2788: drop TechPreview from haproxy28 presubmits](https://github.com/openshift/release/pull/83065) (2026-08-10)

If the count is 0, just show the header with 0 and no bullet list.

End with instructions: "Use `/copy` to copy the assignments above and paste into the PR Scrub doc."

End with:

Dashboard: https://github.com/orgs/openshift/projects/28

## Examples

```bash
/nid-team:sync-pr-dashboard
```

## Notes

- The script and AI classification are both idempotent
- Only sets fields that are currently blank; does not overwrite existing values
- Reviewer sync uses Prow `/assign` comments (not GitHub API) due to org permissions
- AI classification only runs on PRs from ambiguous repos that don't have Area set
