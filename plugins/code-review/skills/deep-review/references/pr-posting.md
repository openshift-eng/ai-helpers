# Phase 6 — Post to PR

This phase runs ONLY when `--comment` was passed with a PR identifier.

Before posting, confirm repository coordinates from Step 1.2:

- **GitHub:** `$OWNER`, `$REPO`, `$PR_NUMBER` must be set
- **GitLab:** `$PROJECT`, `$MR_IID` must be set

If any required value is missing, derive it from the PR/MR URL or
the matching git remote (`git remote -v`) before continuing. Capture
any created review ID as `$REVIEW_ID` for later submit/drop steps.

## Step 6.1: Post as comment

Post the full verdict as a PR comment:

**GitHub:**
```bash
gh pr comment "$PR_NUMBER" --repo "$OWNER/$REPO" --body "$(cat <<'EOF'
<verdict content>
EOF
)"
```

**GitLab:**
```bash
glab mr note "$MR_IID" --repo "$PROJECT" --message "$(cat <<'EOF'
<verdict content>
EOF
)"
```

If the comment fails, report the error but still display the verdict
to the user — the review itself is not lost.

## Step 6.2: Offer inline review (GitHub only)

After posting the comment, offer to also create a PENDING review
with inline comments on specific lines:

**Ask the user**: "Want me to also add inline review comments?
(yes / no)"

If the user says no, stop here.

If yes, create **exactly one** PENDING review for this review run,
with every inline comment included in the initial create payload.

**Use `gh api` for review creation.** Do not use the GitHub MCP
`pull_request_review_write` tool (or any other wrapper) to create
the review, and do not create an empty review and add comments to it
afterwards — the comments must be in the single create call.

### Step 6.2a: Build the payload

Pin the reviewed head SHA:

```bash
COMMIT_ID=$(gh api "repos/$OWNER/$REPO/pulls/$PR_NUMBER" --jq '.head.sha')
```

**GitHub inline comment fields:**
- Always set `commit_id` to `$COMMIT_ID` (the SHA you reviewed).
  Omitting it defaults to the current PR head, which can drift if
  a new push lands between diff calculation and the API call
- Prefer `path`, `line`, and `side` (`RIGHT` for additions/context
  on the new file; `LEFT` for deletions)
- For multi-line comments, also set `start_line` / `start_side`
- Do **not** use `position` — GitHub is deprecating it

If a finding's line falls outside any diff hunk, skip the inline
comment and include it in the review body instead.

Cap at **30 inline comments**. Overflow goes to the review body.

Write the payload to `/tmp/deep-review-payload.json` with exactly
these top-level keys: `commit_id`, `body`, `comments`:

```json
{
  "commit_id": "<COMMIT_ID>",
  "body": "<short review summary>",
  "comments": [
    {"path": "pkg/foo.go", "line": 42, "side": "RIGHT", "body": "..."}
  ]
}
```

**CRITICAL**: Do NOT include an `"event"` field in the create payload
— not `COMMENT`, not `REQUEST_CHANGES`, not `APPROVE`, not an empty
string. Omitting `event` is what makes the review PENDING. Any
`event` value submits the review immediately as a top-level review
and bypasses the approval gate in Step 6.3.

### Step 6.2b: Preflight (before calling GitHub)

Run this before the create call. If it fails, do **not** call the
create endpoint — report the failure to the user:

```bash
PAYLOAD=/tmp/deep-review-payload.json
fail() { echo "Preflight failed: $*" >&2; exit 1; }
jq -e . "$PAYLOAD" >/dev/null || fail "payload is not valid JSON"
[ "$(jq '.comments | length' "$PAYLOAD")" -ge 1 ] || fail "no inline comments to post"
! jq -e 'has("event")' "$PAYLOAD" >/dev/null || fail "payload contains an event field"
echo "Preflight OK: $(jq '.comments | length' "$PAYLOAD") inline comments"
```

If there are no inline comments (e.g., every finding fell outside
diff hunks), do not create a review at all. Tell the user there are
no inline-eligible findings; the verdict comment from Step 6.1
already covers them.

### Step 6.2c: Create the review (once)

```bash
gh api "repos/$OWNER/$REPO/pulls/$PR_NUMBER/reviews" \
  --method POST \
  --input /tmp/deep-review-payload.json \
  > /tmp/deep-review-response.json
```

**Call this endpoint once per review run.** If it returns a 2xx
response, a review now exists — **never retry the create**, even if
the response looks wrong or output parsing fails. Go to Step 6.2d.

If the create call fails (non-2xx, e.g., 422 for a line outside the
diff), check whether you already have a PENDING review on the PR
before doing anything else (GitHub allows only one per user per PR):

```bash
ME=$(gh api user --jq '.login') && [ -n "$ME" ] \
  || { echo "Lookup failed: could not resolve gh user" >&2; exit 1; }
gh api --paginate "repos/$OWNER/$REPO/pulls/$PR_NUMBER/reviews" \
  --jq ".[] | select(.state == \"PENDING\" and .user.login == \"$ME\") | .id" \
  || { echo "Lookup failed: could not list reviews" >&2; exit 1; }
```

If the lookup fails, stop and report it; do not create again. If it
prints an ID, do not create again; ask the user whether that review
is from this run. If it succeeds and prints nothing, move the offending
comments to the review body, re-run the preflight, and make one final
create attempt. Never retry with an `event` field or with an empty
`comments` array.

### Step 6.2d: Verify before the approval gate

```bash
fail() { echo "Verification failed: $*" >&2; exit 1; }
EXPECTED_COMMENTS=$(jq '.comments | length' /tmp/deep-review-payload.json)
REVIEW_ID=$(jq -r '.id' /tmp/deep-review-response.json)
REVIEW_STATE=$(jq -r '.state' /tmp/deep-review-response.json)
[[ "$REVIEW_ID" =~ ^[0-9]+$ ]] || fail "no numeric review ID in response"
[ "$REVIEW_STATE" = "PENDING" ] || fail "review state is $REVIEW_STATE, not PENDING"
PAGE_COUNTS=$(gh api --paginate \
  "repos/$OWNER/$REPO/pulls/$PR_NUMBER/reviews/$REVIEW_ID/comments" \
  --jq 'length') || fail "could not fetch review comments"
ACTUAL_COMMENTS=$(printf '%s\n' "$PAGE_COUNTS" | jq -s 'add // 0')
[ "$ACTUAL_COMMENTS" = "$EXPECTED_COMMENTS" ] \
  || fail "found $ACTUAL_COMMENTS inline comments, expected $EXPECTED_COMMENTS"
echo "Verification OK: review $REVIEW_ID, $ACTUAL_COMMENTS inline comments"
```

Proceed to Step 6.3 only when this prints `Verification OK`. If the
response file is missing or unparseable after a successful create,
recover the ID with the PENDING-review query from Step 6.2c and
fetch that review into the response file — do **not** create again —
then re-run this verification:

```bash
gh api "repos/$OWNER/$REPO/pulls/$PR_NUMBER/reviews/<recovered ID>" \
  > /tmp/deep-review-response.json
```

If verification fails, do not submit and do not create another
review; report the mismatch with the review ID and offer to "drop"
it (Step 6.3).

### Inline comment format

**For BLOCKING findings with a confirmed reproducer:**
```markdown
**Bug: {title}**

{body}

Fix: {suggestion}

<details>
<summary>Reproducer</summary>

**Steps:** {steps}

**Expected:** {expected}

**Actual:** {actual}
</details>
```

**For findings where the reproducer failed:**
```markdown
**Potential: {title}**

{body}

Note: A reproducer was attempted but did not confirm this bug.
Manual verification recommended.
```

**For SUGGESTION/NOTE findings:**
```markdown
**{Severity}: {title}**

{body}

Suggestion: {suggestion}
```

## Step 6.3: User approval gate

```text
PENDING review $REVIEW_ID created with N inline comments on PR #NNN
(verified: N of N expected).

Commands:
  "submit"           — post as informational comment
  "request changes"  — post requesting changes
  "drop"             — delete the pending review
```

**Do NOT submit automatically. Wait for the user.**

On "submit":
```bash
gh api "repos/$OWNER/$REPO/pulls/$PR_NUMBER/reviews/$REVIEW_ID/events" \
  --method POST -f event="COMMENT"
```

On "request changes":
```bash
gh api "repos/$OWNER/$REPO/pulls/$PR_NUMBER/reviews/$REVIEW_ID/events" \
  --method POST -f event="REQUEST_CHANGES"
```

On "drop":
```bash
gh api -X DELETE "repos/$OWNER/$REPO/pulls/$PR_NUMBER/reviews/$REVIEW_ID"
```
