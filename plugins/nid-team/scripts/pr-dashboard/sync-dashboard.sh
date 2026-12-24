#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
JIRA_HELPER="$SCRIPT_DIR/jira_helper.py"
JIRA_TOKEN_CACHE_FILE=""
cleanup_jira_cache() {
    if [ -n "$JIRA_TOKEN_CACHE_FILE" ]; then
        rm -f "$JIRA_TOKEN_CACHE_FILE"
    fi
}
trap cleanup_jira_cache EXIT

# --- Preflight checks ---
echo "Running preflight checks..."

if ! command -v gh &>/dev/null; then
    echo "ERROR: gh CLI not found. Install from https://cli.github.com/" >&2
    exit 1
fi

# GitHub App installation tokens (GH_TOKEN/GITHUB_TOKEN=ghs_...) cannot call
# GET /user, which causes `gh auth status` to fail even when the token is valid.
# When no token env var is set, verify interactive login via `gh auth status`;
# otherwise validate token auth directly via `/rate_limit` below.
if [ -z "${GH_TOKEN:-}${GITHUB_TOKEN:-}" ]; then
    if ! gh auth status &>/dev/null; then
        echo "ERROR: gh is not authenticated. Run: gh auth login (or set GH_TOKEN)" >&2
        exit 1
    fi
fi

if ! RATE_JSON=$(gh api /rate_limit 2>/dev/null); then
    echo "ERROR: gh API authentication failed. Check GH_TOKEN/GITHUB_TOKEN or run: gh auth login" >&2
    exit 1
fi
GRAPHQL_REMAINING=$(echo "$RATE_JSON" | python3 -c "import json,sys; print(json.load(sys.stdin).get('resources',{}).get('graphql',{}).get('remaining',0))" 2>/dev/null || echo "0")
if [ "$GRAPHQL_REMAINING" -lt 300 ]; then
    RESET_TIME=$(echo "$RATE_JSON" | python3 -c "
import json,sys,datetime
reset = json.load(sys.stdin).get('resources',{}).get('graphql',{}).get('reset',0)
dt = datetime.datetime.fromtimestamp(reset)
print(dt.strftime('%H:%M:%S'))
" 2>/dev/null || echo "unknown")
    echo "ERROR: GitHub GraphQL rate limit too low ($GRAPHQL_REMAINING remaining, need 300+). Resets at $RESET_TIME" >&2
    exit 1
fi
echo "  GraphQL rate limit: $GRAPHQL_REMAINING remaining"

JIRA_MODE="acli"
if python3 "$JIRA_HELPER" enabled; then
    JIRA_MODE="rest"
    JIRA_TOKEN_CACHE_FILE=$(mktemp)
    chmod 600 "$JIRA_TOKEN_CACHE_FILE"
    export JIRA_TOKEN_CACHE_FILE
    if ! python3 "$JIRA_HELPER" preflight; then
        echo "ERROR: Headless Jira authentication or OCPBUGS access check failed." >&2
        exit 1
    fi
    echo "  Jira auth: headless REST API"
else
    if ! command -v acli &>/dev/null; then
        echo "ERROR: Neither Jira credentials (JIRA_CLIENT_ID/JIRA_CLIENT_SECRET or JIRA_API_TOKEN) nor acli CLI found." >&2
        exit 1
    fi
    if ! acli jira workitem view OCPBUGS-86709 --fields labels --json 2>/dev/null | python3 -c "import json,sys; d=json.load(sys.stdin); assert d.get('key')" &>/dev/null; then
        echo "ERROR: acli jira access failed. Make sure you have access to OCPBUGS project." >&2
        exit 1
    fi
    echo "  Jira auth: acli"
fi

jira_view_json() {
    local key="$1" fields="$2"
    if [ "$JIRA_MODE" = "rest" ]; then
        python3 "$JIRA_HELPER" view "$key" --fields "$fields" 2>/dev/null || echo "{}"
    else
        acli jira workitem view "$key" --fields "$fields" --json 2>/dev/null || echo "{}"
    fi
}

jira_search_filter_keys() {
    local filter_id="$1" limit="$2"
    if [ "$JIRA_MODE" = "rest" ]; then
        python3 "$JIRA_HELPER" search-keys --jql "filter = $filter_id" --limit "$limit" 2>/dev/null || true
    else
        acli jira workitem search --filter "$filter_id" --fields "key" --csv --limit "$limit" 2>/dev/null | tail -n +2 | cut -d',' -f1 || true
    fi
}

jira_search_jql_keys() {
    local jql="$1" limit="$2"
    if [ "$JIRA_MODE" = "rest" ]; then
        python3 "$JIRA_HELPER" search-keys --jql "$jql" --limit "$limit" 2>/dev/null || true
    else
        acli jira workitem search --jql "$jql" --fields "key" --csv --limit "$limit" 2>/dev/null | tail -n +2 | cut -d',' -f1 || true
    fi
}

echo "Preflight checks passed."
echo ""

# Load shared configuration (team members, project IDs, repo maps)
source "$SCRIPT_DIR/config.sh"

echo "=== NI&D Dashboard Sync ==="
echo ""

# Fetch all project items
echo "Fetching project items..."
ITEMS_JSON=$(gh project item-list "$PROJECT_NUM" --owner "$OWNER" --format json --limit 2000)
ITEM_COUNT=$(echo "$ITEMS_JSON" | python3 -c "import json,sys; print(len(json.load(sys.stdin)['items']))")
echo "Found $ITEM_COUNT items"
echo ""

# --- Operation B: Sync Reviewers → GitHub Assignees ---
# We can't modify PR assignees via the API (org permissions), so this syncs by
# commenting /assign on the PR. The Primary/Secondary Reviewer columns on the
# dashboard make reviewer assignments visible at a glance without changing how
# we assign today — just set the reviewer on the board and the script handles the rest.
echo "--- Operation B: Sync Reviewers → Assignees ---"

# Sync Primary and Secondary Reviewer to GitHub assignees.
# "Other" means a non-team reviewer is handling it — skip the /assign.
echo "$ITEMS_JSON" | python3 -c "
import json, sys
data = json.load(sys.stdin)
for item in data['items']:
    if item.get('content', {}).get('type') != 'PullRequest':
        continue
    url = item['content']['url']
    repo = item['content']['repository']
    number = item['content']['number']
    assignees = ','.join(item.get('assignees', []))
    item_id = item['id']
    status = item.get('status', '')
    jira_pri = item.get('jira Priority', '')
    pr_pri = item.get('pR Priority', '')
    primary = item.get('primary Reviewer', '')
    secondary = item.get('secondary Reviewer', '')
    if primary:
        print(f'{primary}|{url}|{repo}|{number}|{assignees}|{item_id}|{status}|{jira_pri}|{pr_pri}')
    if secondary and secondary != primary and secondary != 'Other':
        print(f'{secondary}|{url}|{repo}|{number}|{assignees}|{item_id}|{status}|{jira_pri}|{pr_pri}')
" | while IFS='|' read -r reviewer url repo number assignees item_id status jira_pri pr_pri; do
    # "Other" means a non-team reviewer — set status to Assigned but skip /assign
    if [ "$reviewer" = "Other" ]; then
        if [ "$status" = "New" ]; then
            gh project item-edit --project-id "$PROJECT_ID" --id "$item_id" \
                --field-id "$FIELD_STATUS" --single-select-option-id "$STATUS_ASSIGNED" 2>/dev/null
            echo "  STATUS: $repo#$number → Assigned (Other reviewer)"
            # Copy Jira Priority → PR Priority if not set
            if [ -z "$pr_pri" ] && [ -n "$jira_pri" ]; then
                pri_option_id=""
                case "$jira_pri" in
                    Urgent) pri_option_id="$PR_PRIORITY_URGENT" ;;
                    High)   pri_option_id="$PR_PRIORITY_HIGH" ;;
                    Medium) pri_option_id="$PR_PRIORITY_MEDIUM" ;;
                    Low)    pri_option_id="$PR_PRIORITY_LOW" ;;
                esac
                if [ -n "$pri_option_id" ]; then
                    gh project item-edit --project-id "$PROJECT_ID" --id "$item_id" \
                        --field-id "$FIELD_PR_PRIORITY" --single-select-option-id "$pri_option_id" 2>/dev/null
                    echo "  PR PRIORITY: $repo#$number → $jira_pri (from Jira)"
                fi
            fi
        fi
        continue
    fi

    login="$(login_for_fullname "$reviewer")"
    if [ -z "$login" ]; then
        echo "  SKIP: Unknown reviewer name '$reviewer' on $repo#$number"
        continue
    fi
    if [[ ",$assignees," == *",$login,"* ]]; then
        if [ "$status" = "New" ] || [ -z "$status" ]; then
            echo "  ASSIGN: $repo#$number → $login ($reviewer) [already assigned on GH]"
            gh project item-edit --project-id "$PROJECT_ID" --id "$item_id" \
                --field-id "$FIELD_STATUS" --single-select-option-id "$STATUS_ASSIGNED" 2>/dev/null
            echo "  STATUS: $repo#$number → Assigned"
            if [ -z "$pr_pri" ] && [ -n "$jira_pri" ]; then
                pri_option_id=""
                case "$jira_pri" in
                    Urgent) pri_option_id="$PR_PRIORITY_URGENT" ;;
                    High)   pri_option_id="$PR_PRIORITY_HIGH" ;;
                    Medium) pri_option_id="$PR_PRIORITY_MEDIUM" ;;
                    Low)    pri_option_id="$PR_PRIORITY_LOW" ;;
                esac
                if [ -n "$pri_option_id" ]; then
                    gh project item-edit --project-id "$PROJECT_ID" --id "$item_id" \
                        --field-id "$FIELD_PR_PRIORITY" --single-select-option-id "$pri_option_id" 2>/dev/null
                    echo "  PR PRIORITY: $repo#$number → $jira_pri (from Jira)"
                fi
            fi
        else
            echo "  OK: $repo#$number already assigned to $login"
        fi
        continue
    fi
    echo "  ASSIGN: $repo#$number → $login ($reviewer)"
    if ! gh pr comment "$url" --body "/assign @$login"; then
        echo "  ERROR: failed to assign $login on $repo#$number" >&2
    fi
    # Set status to Assigned
    if [ "$status" = "New" ]; then
        gh project item-edit --project-id "$PROJECT_ID" --id "$item_id" \
            --field-id "$FIELD_STATUS" --single-select-option-id "$STATUS_ASSIGNED" 2>/dev/null
        echo "  STATUS: $repo#$number → Assigned"
    fi
    # Copy Jira Priority → PR Priority if PR Priority is not set
    if [ -z "$pr_pri" ] && [ -n "$jira_pri" ]; then
        pri_option_id=""
        case "$jira_pri" in
            Urgent) pri_option_id="$PR_PRIORITY_URGENT" ;;
            High)   pri_option_id="$PR_PRIORITY_HIGH" ;;
            Medium) pri_option_id="$PR_PRIORITY_MEDIUM" ;;
            Low)    pri_option_id="$PR_PRIORITY_LOW" ;;
        esac
        if [ -n "$pri_option_id" ]; then
            gh project item-edit --project-id "$PROJECT_ID" --id "$item_id" \
                --field-id "$FIELD_PR_PRIORITY" --single-select-option-id "$pri_option_id" 2>/dev/null
            echo "  PR PRIORITY: $repo#$number → $jira_pri (from Jira)"
        fi
    fi
done

echo ""

# --- Operation C: Add shared repo PRs involving team members ---
# Search explicit authorship, assignment, and review roles rather than adding
# every PR in a shared repo. A PR can be relevant even when its author is not
# on the team. Recent merges account for reviews completed between syncs.
echo "--- Operation C: Add shared repo team PRs ---"

ADDED_URLS=""
EXISTING_URLS=$(echo "$ITEMS_JSON" | python3 -c "
import json, sys
data = json.load(sys.stdin)
for item in data['items']:
    url = item.get('content', {}).get('url', '')
    if url:
        print(url)
")

SHARED_ADDED=0
SHARED_MERGED_SINCE=$(python3 -c "
import datetime
print((datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=$SHARED_MERGED_DAYS)).date())
")

for repo in "${SHARED_REPOS[@]}"; do
    for member in "${TEAM_USERNAMES[@]}"; do
        query="(author:$member OR assignee:$member OR reviewed-by:$member) (is:open OR merged:>=$SHARED_MERGED_SINCE)"
        prs=$(gh pr list --repo "$repo" --state all --search "$query" --limit 200 --json url,state -q '.[] | .url + "|" + .state' 2>/dev/null || echo "")
        while IFS='|' read -r url pr_state; do
            [ -z "$url" ] && continue
            if echo "$EXISTING_URLS" | grep -qFx "$url"; then
                continue
            fi
            echo "  ADD: $url (team member: $member)"
            if ! item_id=$(gh project item-add "$PROJECT_NUM" --owner "$OWNER" --url "$url" --format json --jq '.id'); then
                echo "  ERROR: failed to add $url" >&2
                continue
            fi
            EXISTING_URLS="$EXISTING_URLS
$url"
            ADDED_URLS="$ADDED_URLS
$url"
            SHARED_ADDED=$((SHARED_ADDED + 1))
            if [ "$pr_state" = "MERGED" ]; then
                if gh project item-edit --project-id "$PROJECT_ID" --id "$item_id" \
                    --field-id "$FIELD_STATUS" --single-select-option-id "$STATUS_DONE"; then
                    echo "  STATUS: $repo#${url##*/} → Done (recently merged)"
                else
                    echo "  ERROR: failed to mark $url Done" >&2
                fi
            fi
        done <<< "$prs"
    done
done

echo ""

# --- Operation C2: Add shared repo PRs linked to team bugs (any author) ---
# This also catches PRs by non-team members working on our bugs before a team
# member has been assigned or requested for review.
# Gets our bug keys from Jira filter 23465, then searches each shared repo
# once for all open PRs with OCPBUGS- in the title and matches locally.
# This uses ~10 search API calls instead of bugs × repos.
echo "--- Operation C2: Add shared repo PRs for team bugs ---"

BUG_KEYS_FILE=$(mktemp)
jira_search_filter_keys 23465 500 | grep "OCPBUGS" > "$BUG_KEYS_FILE" 2>/dev/null || true
BUG_COUNT=$(wc -l < "$BUG_KEYS_FILE" | tr -d ' ')
echo "  Found $BUG_COUNT bugs in filter 23465"

BUGPR_ADDED=0
for repo in "${SHARED_REPOS[@]}"; do
    prs=$(gh pr list --repo "$repo" --state open --search "OCPBUGS- in:title" --json url,title --limit 200 -q '.[] | .url + "|" + .title' 2>/dev/null || true)
    [ -z "$prs" ] && continue
    while IFS='|' read -r url pr_title; do
        [ -z "$url" ] && continue
        if echo "$EXISTING_URLS" | grep -qFx "$url"; then
            continue
        fi
        matched_key=$(echo "$pr_title" | grep -oE 'OCPBUGS-[0-9]+' | head -1 || true)
        [ -z "$matched_key" ] && continue
        if ! grep -qFx "$matched_key" "$BUG_KEYS_FILE"; then
            continue
        fi
        echo "  ADD: $url ($matched_key)"
        if ! gh project item-add "$PROJECT_NUM" --owner "$OWNER" --url "$url"; then
            echo "  ERROR: failed to add $url" >&2
            continue
        fi
        EXISTING_URLS="$EXISTING_URLS
$url"
        ADDED_URLS="$ADDED_URLS
$url"
        BUGPR_ADDED=$((BUGPR_ADDED + 1))
    done <<< "$prs"
done

rm -f "$BUG_KEYS_FILE"

echo ""

# --- Operation F: Add docs PRs linked to team's Jira issues ---
# Docs PRs are written by the docs team, not us, but we need to review them.
# We can't filter openshift-docs PRs by author (they're not our team) or by
# file path (too expensive). Instead, we query Jira for issues with our
# components, then search openshift-docs for PRs matching those issue keys.
# We search both OSDOCS (docs-specific issues) and OCPBUGS (bugs that have
# docs PRs filed under "Documentation / Network Edge").
echo "--- Operation F: Add docs PRs from Jira issues ---"

DOCS_ADDED=0

# Search OSDOCS with "Network Edge" component
OSDOCS_KEYS=$(jira_search_jql_keys 'project = OSDOCS AND component = "Network Edge" AND status NOT IN (Closed, "Release Pending")' 100)
OSDOCS_COUNT=$(echo "$OSDOCS_KEYS" | grep -c "OSDOCS" || true)

# Search OCPBUGS with "Documentation / Network Edge" component
OCPBUGS_DOCS_KEYS=$(jira_search_jql_keys 'project = OCPBUGS AND component = "Documentation / Network Edge" AND status NOT IN (Closed, "Release Pending")' 100)
OCPBUGS_DOCS_COUNT=$(echo "$OCPBUGS_DOCS_KEYS" | grep -c "OCPBUGS" || true)

ALL_DOCS_KEYS="$OSDOCS_KEYS $OCPBUGS_DOCS_KEYS"
echo "  Found $OSDOCS_COUNT OSDOCS + $OCPBUGS_DOCS_COUNT OCPBUGS docs issues"

for key in $ALL_DOCS_KEYS; do
    [ -z "$key" ] && continue
    urls=$(gh pr list -R openshift/openshift-docs --state open --search "\"$key\" in:title" --json url,title -q '.[] | .url + "|" + .title' 2>/dev/null || true)
    while IFS='|' read -r url pr_title; do
        [ -z "$url" ] && continue
        if ! echo "$pr_title" | grep -qF "$key"; then
            continue
        fi
        if echo "$EXISTING_URLS" | grep -qFx "$url"; then
            continue
        fi
        echo "  ADD: $url ($key)"
        if ! gh project item-add "$PROJECT_NUM" --owner "$OWNER" --url "$url"; then
            echo "  ERROR: failed to add $url" >&2
            continue
        fi
        EXISTING_URLS="$EXISTING_URLS
$url"
        ADDED_URLS="$ADDED_URLS
$url"
        DOCS_ADDED=$((DOCS_ADDED + 1))
    done <<< "$urls"
done

echo ""

# Re-fetch items if we added new ones
if [ "$SHARED_ADDED" -gt 0 ] || [ "$BUGPR_ADDED" -gt 0 ] || [ "$DOCS_ADDED" -gt 0 ]; then
    echo "Re-fetching project items after additions..."
    # Project item-list can briefly omit newly added PRs. Wait for all additions
    # before processing fields, so the same run populates their metadata.
    for attempt in 1 2 3 4 5 6; do
        ITEMS_JSON=$(gh project item-list "$PROJECT_NUM" --owner "$OWNER" --format json --limit 2000)
        missing=$(printf '%s' "$ITEMS_JSON" | python3 -c "
import json, sys
expected = {url for url in sys.argv[1].splitlines() if url}
present = {item.get('content', {}).get('url', '') for item in json.load(sys.stdin)['items']}
print(len(expected - present))
" "$ADDED_URLS")
        [ "$missing" -eq 0 ] && break
        if [ "$attempt" -lt 6 ]; then
            echo "  Waiting for $missing newly added PRs to appear on the board..."
            sleep 5
        else
            echo "  WARNING: $missing newly added PRs are not visible yet" >&2
        fi
    done
    ITEM_COUNT=$(echo "$ITEMS_JSON" | python3 -c "import json,sys; print(len(json.load(sys.stdin)['items']))")
    echo "Now $ITEM_COUNT items"
    echo ""
fi

# --- Operation A: Populate PR Author ---
# GitHub Projects doesn't have a built-in Author column, so we use a free-text
# field and populate it with display names from the team map (or raw login).
# Runs after C/C2/F and again at the end for items added during the sync.
populate_pr_authors() {
echo "--- Operation A: Populate PR Author ---"

echo "$ITEMS_JSON" | python3 -c "
import json, sys
data = json.load(sys.stdin)
for item in data['items']:
    pr_author = item.get('pR Author', '')
    if not pr_author and item.get('content', {}).get('type') == 'PullRequest':
        repo = item['content']['repository']
        number = item['content']['number']
        item_id = item['id']
        print(f'{item_id}\t{repo}\t{number}')
" | while IFS=$'\t' read -r item_id repo number; do
    author=$(gh pr view "$number" -R "$repo" --json author -q '.author.login' 2>/dev/null || echo "")
    if [ -z "$author" ]; then
        echo "  SKIP: Could not get author for $repo#$number"
        continue
    fi
    display="$(display_name "$author")"
    echo "  SET: $repo#$number → $display"
    if ! gh project item-edit \
        --project-id "$PROJECT_ID" \
        --id "$item_id" \
        --field-id "$FIELD_PR_AUTHOR" \
        --text "$display"; then
        echo "  ERROR: failed to set PR Author for $repo#$number" >&2
    fi
done
}
populate_pr_authors

echo ""

# --- Operation D: Set Area for deterministic repos ---
# Area represents which sub-area of the team owns a PR: GWAPI, Router, DNS,
# ExDNS, ALBO, or Misc. Some repos map 1:1 to an area (e.g.,
# external-dns-operator is always "ExDNS"). Those are set here.
# Ambiguous repos like cluster-ingress-operator (could be Router or GWAPI)
# are left for AI classification in the skill's Step 2.
echo "--- Operation D: Set Area (repo-based) ---"

echo "$ITEMS_JSON" | python3 -c "
import json, sys
data = json.load(sys.stdin)
for item in data['items']:
    area = item.get('area', '')
    if not area and item.get('content', {}).get('type') == 'PullRequest':
        repo = item['content']['repository']
        item_id = item['id']
        number = item['content']['number']
        print(f'{item_id}\t{repo}\t{number}')
" | while IFS=$'\t' read -r item_id repo number; do
    area_id="$(area_for_repo "$repo")"
    if [ -z "$area_id" ]; then
        continue
    fi
    case "$area_id" in
        "$AREA_EXTERNAL_DNS") area_name="ExDNS" ;;
        "$AREA_ALBO") area_name="ALBO" ;;
        "$AREA_BGP") area_name="BGP" ;;
        "$AREA_DNS") area_name="DNS" ;;
        "$AREA_AI") area_name="AI" ;;
        "$AREA_ROUTER") area_name="Router" ;;
        "$AREA_GWAPI") area_name="GWAPI" ;;
        *) area_name="unknown" ;;
    esac
    echo "  SET: $repo#$number → area $area_name"
    if ! gh project item-edit \
        --project-id "$PROJECT_ID" \
        --id "$item_id" \
        --field-id "$FIELD_AREA" \
        --single-select-option-id "$area_id"; then
        echo "  ERROR: failed to set area for $repo#$number" >&2
    fi
done

echo ""

# --- Operation E: Set Author Type ---
# Author Type categorizes who opened the PR: Team, External, Bot, Sustaining,
# or Docs. This lets us slice the dashboard by author type during triage —
# e.g., review all team PRs first, then external, then bots. Sustaining is
# detected by checking if the linked OCPBUGS issue has the "ocp-sustaining"
# label in Jira. Docs is set for openshift-docs PRs.
echo "--- Operation E: Set Author Type ---"

# Write untyped items to a temp file to avoid subshell issues with pipes
UNTYPED_FILE=$(mktemp)
echo "$ITEMS_JSON" | python3 -c "
import json, sys
data = json.load(sys.stdin)
for item in data['items']:
    author_type = item.get('author Type', '')
    if not author_type and item.get('content', {}).get('type') == 'PullRequest':
        pr_author = item.get('pR Author', '')
        repo = item['content']['repository']
        number = item['content']['number']
        title = item['content'].get('title', '')
        item_id = item['id']
        print(f'{item_id}|{repo}|{number}|{pr_author}|{title}')
" > "$UNTYPED_FILE"

echo "  Found $(wc -l < "$UNTYPED_FILE") items to classify"

while IFS='|' read -r item_id repo number pr_author title; do
    [ -z "$item_id" ] && continue

    # Determine author login - if PR Author is empty, fetch from GitHub
    author_login=""
    if [ -n "$pr_author" ]; then
        author_login="$(login_for_display "$pr_author")"
        # If no match in display names, pr_author might be the raw login
        if [ -z "$author_login" ]; then
            author_login="$pr_author"
        fi
    else
        # PR Author not cached yet, fetch directly
        author_login=$(gh pr view "$number" -R "$repo" --json author -q '.author.login' 2>/dev/null || echo "")
    fi

    # Classify
    type_id=""
    type_name=""

    # Check if it's a docs PR
    if [ "$repo" = "openshift/openshift-docs" ]; then
        type_id="$AUTHOR_TYPE_DOCS"
        type_name="Docs"
    fi

    # Check if it's a team member
    if [ -z "$type_id" ]; then
        for member in "${TEAM_USERNAMES[@]}"; do
            if [ "$author_login" = "$member" ]; then
                type_id="$AUTHOR_TYPE_TEAM"
                type_name="Team"
                break
            fi
        done
    fi

    # Check if it's a bot
    if [ -z "$type_id" ]; then
        # GitHub Apps start with "app/"
        if [[ "$author_login" == app/* ]]; then
            type_id="$AUTHOR_TYPE_BOT"
            type_name="Bot"
        fi
        # Known bot logins
        for bot in $BOT_USERNAMES; do
            if [ "$author_login" = "$bot" ]; then
                type_id="$AUTHOR_TYPE_BOT"
                type_name="Bot"
                break
            fi
        done
    fi

    # Check if it's a sustaining PR (OCPBUGS with ocp-sustaining label in Jira)
    if [ -z "$type_id" ]; then
        ocpbugs_id=$(echo "$title" | grep -oE 'OCPBUGS-[0-9]+' | head -1 || true)
        if [ -n "$ocpbugs_id" ]; then
            has_sustaining=$(jira_view_json "$ocpbugs_id" "labels" \
                | python3 -c "import json,sys; d=json.load(sys.stdin); print('yes' if 'ocp-sustaining' in d.get('fields',{}).get('labels',[]) else 'no')" 2>/dev/null || echo "no")
            if [ "$has_sustaining" = "yes" ]; then
                type_id="$AUTHOR_TYPE_SUSTAINING"
                type_name="Sustaining"
            fi
        fi
    fi

    # Default to External
    if [ -z "$type_id" ]; then
        type_id="$AUTHOR_TYPE_EXTERNAL"
        type_name="External"
    fi

    echo "  SET: $repo#$number ($pr_author) → $type_name"
    if ! gh project item-edit \
        --project-id "$PROJECT_ID" \
        --id "$item_id" \
        --field-id "$FIELD_AUTHOR_TYPE" \
        --single-select-option-id "$type_id"; then
        echo "  ERROR: failed to set author type for $repo#$number" >&2
    fi
done < "$UNTYPED_FILE"

rm -f "$UNTYPED_FILE"

echo ""

# --- Operation G: Set Jira Priority from linked issues ---
# Determines priority from linked Jira issues:
# - OCPBUGS: use bug priority (Critical→Urgent, Major→High, Normal→Medium, Minor→Low)
# - CVE/Vulnerability: floor at High, Urgent if Critical or blocker
# - NE stories: walk up Story→Epic→Feature, use Feature priority (Critical/Major→High)
# - blocker+ label on features: High (Urgent reserved for production bugs)
# - Fallback: jira/severity-* labels on the PR
# Items with Jira Priority already set are skipped. Blanks mean Jira
# doesn't have priority data — the team should set it during triage.
echo "--- Operation G: Set Jira Priority ---"

PRIORITY_FILE=$(mktemp)
echo "$ITEMS_JSON" | python3 -c "
import json, sys
data = json.load(sys.stdin)
for item in data['items']:
    ai_priority = item.get('jira Priority', '')
    if ai_priority:
        continue
    content = item.get('content', {})
    if content.get('type') != 'PullRequest':
        continue
    title = content.get('title', '')
    item_id = item['id']
    repo = content.get('repository', '')
    number = content.get('number', '')
    labels = ','.join(item.get('labels', []))
    print(f'{item_id}|{repo}|{number}|{title}|{labels}')
" > "$PRIORITY_FILE"

PRIORITY_COUNT=$(wc -l < "$PRIORITY_FILE" | tr -d ' ')
echo "  Found $PRIORITY_COUNT items without Jira Priority"

while IFS='|' read -r item_id repo number title labels; do
    [ -z "$item_id" ] && continue

    priority_id=""
    priority_name=""
    reason=""

    # Extract Jira key from title
    jira_key=$(echo "$title" | grep -oE '(OCPBUGS|NE)-[0-9]+' | head -1 || true)

    if [ -n "$jira_key" ]; then
        # Fetch Jira issue details (including Release Blocker customfield_10847)
        jira_json=$(jira_view_json "$jira_key" "priority,issuetype,labels,parent,customfield_10847")

        jira_priority=$(echo "$jira_json" | python3 -c "import json,sys; print((json.load(sys.stdin).get('fields',{}).get('priority') or {}).get('name',''))" 2>/dev/null || echo "")
        jira_type=$(echo "$jira_json" | python3 -c "import json,sys; print((json.load(sys.stdin).get('fields',{}).get('issuetype') or {}).get('name',''))" 2>/dev/null || echo "")
        jira_labels=$(echo "$jira_json" | python3 -c "import json,sys; print(','.join(json.load(sys.stdin).get('fields',{}).get('labels') or []))" 2>/dev/null || echo "")
        parent_key=$(echo "$jira_json" | python3 -c "import json,sys; p=json.load(sys.stdin).get('fields',{}).get('parent'); print(p.get('key','') if p else '')" 2>/dev/null || echo "")

        # Check Release Blocker field (customfield_10847) — Approved = Urgent
        release_blocker=$(echo "$jira_json" \
            | python3 -c "import json,sys; d=json.load(sys.stdin); f=d.get('fields',{}).get('customfield_10847'); print(f.get('value','') if isinstance(f, dict) else '')" 2>/dev/null || echo "")
        if [ "$release_blocker" = "Approved" ]; then
            priority_id="$JIRA_PRIORITY_URGENT"
            priority_name="Urgent"
            reason="Release Blocker (Approved) on $jira_key"
        fi

        # Check for blocker label
        if [ -z "$priority_id" ] && echo "$jira_labels" | grep -qi "blocker+"; then
            priority_id="$JIRA_PRIORITY_URGENT"
            priority_name="Urgent"
            reason="blocker+ on $jira_key"
        fi

        # Check for CVE/Vulnerability — floor at High
        if [ -z "$priority_id" ] && ([ "$jira_type" = "Vulnerability" ] || echo "$jira_labels" | grep -qi "Security" || echo "$title" | grep -qi "CVE"); then
            if [ "$jira_priority" = "Critical" ] || [ "$jira_priority" = "Blocker" ]; then
                priority_id="$JIRA_PRIORITY_URGENT"
                priority_name="Urgent"
                reason="Critical CVE $jira_key"
            else
                priority_id="$JIRA_PRIORITY_HIGH"
                priority_name="High"
                reason="CVE $jira_key"
            fi
        fi

        # For NE stories/epics, walk up to Feature
        if [ -z "$priority_id" ] && [[ "$jira_key" == NE-* ]]; then
            # Walk up: Story→Epic→Feature
            current_key="$jira_key"
            feature_priority=""
            for _depth in 1 2 3; do
                if [ -z "$parent_key" ]; then
                    break
                fi
                parent_json=$(jira_view_json "$parent_key" "priority,issuetype,labels,parent")
                parent_type=$(echo "$parent_json" | python3 -c "import json,sys; print((json.load(sys.stdin).get('fields',{}).get('issuetype') or {}).get('name',''))" 2>/dev/null || echo "")
                parent_priority=$(echo "$parent_json" | python3 -c "import json,sys; print((json.load(sys.stdin).get('fields',{}).get('priority') or {}).get('name',''))" 2>/dev/null || echo "")
                parent_labels=$(echo "$parent_json" | python3 -c "import json,sys; print(','.join(json.load(sys.stdin).get('fields',{}).get('labels') or []))" 2>/dev/null || echo "")

                # Check for blocker at any level — High for features (not Urgent,
                # which is reserved for production bugs/outages)
                if echo "$parent_labels" | grep -qi "blocker+"; then
                    priority_id="$JIRA_PRIORITY_HIGH"
                    priority_name="High"
                    reason="blocker+ on $parent_key (feature)"
                    break
                fi

                # If we reached a Feature, use its priority
                if [ "$parent_type" = "Feature" ] || [ "$parent_type" = "Initiative" ]; then
                    feature_priority="$parent_priority"
                    reason="$parent_key ($parent_type) $parent_priority"
                    break
                fi

                # Move up
                current_key="$parent_key"
                parent_key=$(echo "$parent_json" | python3 -c "import json,sys; p=json.load(sys.stdin).get('fields',{}).get('parent'); print(p.get('key','') if p else '')" 2>/dev/null || echo "")
            done

            # Map feature priority — Critical features are High (not Urgent,
            # which is reserved for production bugs). Feature work has deadlines
            # but isn't a firefight.
            if [ -z "$priority_id" ] && [ -n "$feature_priority" ]; then
                case "$feature_priority" in
                    Critical|Blocker)
                        priority_id="$JIRA_PRIORITY_HIGH"
                        priority_name="High" ;;
                    Major)
                        priority_id="$JIRA_PRIORITY_HIGH"
                        priority_name="High" ;;
                    Normal)
                        priority_id="$JIRA_PRIORITY_MEDIUM"
                        priority_name="Medium" ;;
                    Minor)
                        priority_id="$JIRA_PRIORITY_LOW"
                        priority_name="Low" ;;
                esac
            fi
        fi

        # For OCPBUGS, use bug priority directly
        if [ -z "$priority_id" ] && [[ "$jira_key" == OCPBUGS-* ]]; then
            case "$jira_priority" in
                Critical|Blocker)
                    priority_id="$JIRA_PRIORITY_URGENT"
                    priority_name="Urgent"
                    reason="$jira_key $jira_priority" ;;
                Major)
                    priority_id="$JIRA_PRIORITY_HIGH"
                    priority_name="High"
                    reason="$jira_key $jira_priority" ;;
                Normal)
                    priority_id="$JIRA_PRIORITY_MEDIUM"
                    priority_name="Medium"
                    reason="$jira_key $jira_priority" ;;
                Minor)
                    priority_id="$JIRA_PRIORITY_LOW"
                    priority_name="Low"
                    reason="$jira_key $jira_priority" ;;
            esac
        fi
    fi

    # Fallback: check PR's jira/severity-* labels if still unset
    if [ -z "$priority_id" ] && [ -n "$labels" ]; then
        if echo "$labels" | grep -q "jira/severity-critical"; then
            priority_id="$JIRA_PRIORITY_URGENT"
            priority_name="Urgent"
            reason="severity-critical label"
        elif echo "$labels" | grep -q "jira/severity-important"; then
            priority_id="$JIRA_PRIORITY_HIGH"
            priority_name="High"
            reason="severity-important label"
        elif echo "$labels" | grep -q "jira/severity-moderate"; then
            priority_id="$JIRA_PRIORITY_MEDIUM"
            priority_name="Medium"
            reason="severity-moderate label"
        elif echo "$labels" | grep -q "jira/severity-low"; then
            priority_id="$JIRA_PRIORITY_LOW"
            priority_name="Low"
            reason="severity-low label"
        elif echo "$labels" | grep -q "jira/severity-informational"; then
            priority_id="$JIRA_PRIORITY_LOW"
            priority_name="Low"
            reason="severity-informational label"
        fi
    fi

    # Set if we determined a priority
    if [ -n "$priority_id" ]; then
        echo "  SET: $repo#$number → $priority_name ($reason)"
        gh project item-edit --project-id "$PROJECT_ID" --id "$item_id" \
            --field-id "$FIELD_JIRA_PRIORITY" --single-select-option-id "$priority_id" 2>/dev/null
    fi
done < "$PRIORITY_FILE"

rm -f "$PRIORITY_FILE"

# Auto-add workflows may add items during the sync after the first snapshot.
# Sweep blank author fields again using the latest board state.
echo ""
echo "--- Final refresh for late project items ---"
ITEMS_JSON=$(gh project item-list "$PROJECT_NUM" --owner "$OWNER" --format json --limit 2000)
ITEM_COUNT=$(echo "$ITEMS_JSON" | python3 -c "import json,sys; print(len(json.load(sys.stdin)['items']))")
populate_pr_authors

echo ""
echo "--- Operation H: Order open PRs newest first ---"
python3 "$SCRIPT_DIR/order-open-prs.py" --project-id "$PROJECT_ID"

echo ""
echo "=== Sync Complete ==="
echo "  Shared PRs added: $SHARED_ADDED"
echo "  Bug PRs added (non-team): $BUGPR_ADDED"
echo "  Docs PRs added: $DOCS_ADDED"
echo "$ITEMS_JSON" | python3 -c "
import json, sys
deterministic = set('''$(deterministic_repos)'''.split())
data = json.load(sys.stdin)
area_count = 0
for item in data['items']:
    if item.get('content', {}).get('type') != 'PullRequest':
        continue
    area = item.get('area', '')
    repo = item.get('content', {}).get('repository', '')
    if not area and repo not in deterministic:
        area_count += 1
print(f'  Items without Area (need AI classification): {area_count}')
"

# --- Post project status update ---
echo ""
echo "--- Posting project status update ---"

TOTAL_ADDED=$((SHARED_ADDED + BUGPR_ADDED + DOCS_ADDED))
STATUS_BODY="**Dashboard synced** ($(date '+%b %-d, %Y %H:%M %Z'))"
if [ "$TOTAL_ADDED" -gt 0 ]; then
    STATUS_BODY="$STATUS_BODY\n- $TOTAL_ADDED PRs added ($SHARED_ADDED shared, $BUGPR_ADDED bug, $DOCS_ADDED docs)"
fi
STATUS_BODY="$STATUS_BODY\n- $ITEM_COUNT total items on board"

ESCAPED_BODY=$(printf "%b\n" "$STATUS_BODY" | python3 -c "import sys,json; print(json.dumps(sys.stdin.read()))")

gh api graphql -f query="
  mutation {
    createProjectV2StatusUpdate(input: {
      projectId: \"$PROJECT_ID\"
      status: ON_TRACK
      body: $ESCAPED_BODY
    }) {
      statusUpdate { id }
    }
  }
" > /dev/null 2>&1 && echo "  Status update posted" || echo "  WARNING: Failed to post status update"
