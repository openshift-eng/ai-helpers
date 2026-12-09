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

If yes, build the inline comments, run the preflight checks, then
create **exactly one** PENDING review for this review run with every
inline comment included in the initial create payload.

**Use `gh api` for review creation.** Do not use the GitHub MCP
`pull_request_review_write` tool (or any other wrapper) to create
the review, and do not create an empty review and add comments to it
afterwards — the comments must be in the single create call.

### Step 6.2a: Build the payload

Pin the reviewed commit: set `COMMIT_ID` to the `REVIEWED_SHA`
recorded at checkout in Step 1.2. Do not re-fetch the PR head here.
If the PR advanced after checkout, the findings describe the older
commit, so the review must stay attached to it:

```bash
COMMIT_ID='<REVIEWED_SHA recorded in Step 1.2>'
[[ "$COMMIT_ID" =~ ^[0-9a-f]{40}$ ]] || { echo "REVIEWED_SHA is not a full commit SHA" >&2; exit 1; }
CURRENT_HEAD=$(gh api "repos/$OWNER/$REPO/pulls/$PR_NUMBER" --jq '.head.sha') \
  || { echo "Could not fetch current PR head" >&2; exit 1; }
[ "$CURRENT_HEAD" = "$COMMIT_ID" ] \
  || echo "Note: PR head moved to $CURRENT_HEAD since review; posting against reviewed commit $COMMIT_ID"
REVIEW_RUN_TOKEN="deep-review-$(date +%Y%m%d%H%M%S)-$$-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
RUN_DIR="/tmp/deep-review-${REVIEW_RUN_TOKEN}"
TOKEN_FILE="$RUN_DIR/run-marker"
PAYLOAD_FILE="$RUN_DIR/payload.json"
RESPONSE_FILE="$RUN_DIR/response.json"
ENV_FILE="$RUN_DIR/run-env"
REVIEW_RUN_MARKER="<!-- deep-review-run:$REVIEW_RUN_TOKEN -->"
mkdir -p "$RUN_DIR"
printf '%s' "$REVIEW_RUN_MARKER" > "$TOKEN_FILE"
{
  printf 'RUN_DIR=%q\n' "$RUN_DIR"
  printf 'TOKEN_FILE=%q\n' "$TOKEN_FILE"
  printf 'PAYLOAD_FILE=%q\n' "$PAYLOAD_FILE"
  printf 'RESPONSE_FILE=%q\n' "$RESPONSE_FILE"
  printf 'COMMIT_ID=%q\n' "$COMMIT_ID"
  printf 'REVIEW_RUN_MARKER=%q\n' "$REVIEW_RUN_MARKER"
  printf 'OWNER=%q\n' "$OWNER"
  printf 'REPO=%q\n' "$REPO"
  printf 'PR_NUMBER=%q\n' "$PR_NUMBER"
} > "$ENV_FILE"
echo "RUN_DIR=$RUN_DIR"
```

Bash variables do not persist between commands. Record the printed
`RUN_DIR` and begin every later Bash command in this phase with:

```bash
RUN_DIR='<the exact RUN_DIR printed above>'
source "$RUN_DIR/run-env"
```

**GitHub inline comment fields:**
- Always set `commit_id` to `$COMMIT_ID` (the reviewed commit from
  checkout). Omitting it defaults to the current PR head, which can
  differ from the code that was reviewed if a new push landed
- Prefer `path`, `line`, and `side` (`RIGHT` for additions/context
  on the new file; `LEFT` for deletions)
- For multi-line comments, also set `start_line` / `start_side`
- Do **not** use `position` — GitHub is deprecating it

If a finding's line falls outside any diff hunk, skip the inline
comment and include it in the review body instead.

Cap at **30 inline comments**. Overflow goes to the review body.

Write the payload to `$PAYLOAD_FILE` with exactly these top-level
keys: `commit_id`, `body`, `comments`. Example:

```json
{
  "commit_id": "<COMMIT_ID>",
  "body": "<short review summary>\n<!-- deep-review-run:$REVIEW_RUN_TOKEN -->",
  "comments": [
    {"path": "pkg/foo.go", "line": 42, "side": "RIGHT", "body": "..."}
  ]
}
```

The HTML comment in `body` is the run marker. It is not visible in the
rendered review, but it lets recovery confirm that a recovered PENDING
review was created by this review run rather than another session.
Use the exact `$REVIEW_RUN_MARKER` generated above, store all run files
under `$RUN_DIR`, and keep that directory until the review is submitted
or dropped. These run-specific paths prevent a concurrent run from
overwriting this run's payload, response, or marker.

**CRITICAL**: Do NOT include an `"event"` field in the create payload
— not `COMMENT`, not `REQUEST_CHANGES`, not `APPROVE`, not an empty
string. Omitting `event` is what makes the review PENDING. Any
`event` value submits the review immediately as a top-level review
and bypasses the approval gate in Step 6.3.

### Step 6.2b: Preflight checks (before calling GitHub)

Run this as a single command before the create call. It exits
non-zero and prints the reason if any check fails. If it fails, do
**not** call the create endpoint — report the failure to the user.

```bash
RUN_DIR='<the exact RUN_DIR printed above>'
source "$RUN_DIR/run-env"
(
  PAYLOAD="$PAYLOAD_FILE"
  fail() { echo "Preflight failed: $*" >&2; exit 1; }
  jq -e . "$PAYLOAD" >/dev/null || fail "payload is not valid JSON"
  REVIEW_RUN_MARKER=$(cat "$TOKEN_FILE") || fail "could not read review run marker"
  [ -n "$REVIEW_RUN_MARKER" ] || fail "review run marker is empty"
  jq -e --arg marker "$REVIEW_RUN_MARKER" '.body | contains($marker)' \
    "$PAYLOAD" >/dev/null || fail "body does not contain the review run marker"
  # 1. Intended inline comment count must be nonempty.
  EXPECTED_COMMENTS=$(jq '.comments | length' "$PAYLOAD")
  [ "$EXPECTED_COMMENTS" -ge 1 ] || fail "no inline comments to post"
  # 2. No event field in the create payload.
  ! jq -e 'has("event")' "$PAYLOAD" >/dev/null \
    || fail "payload contains an event field"
  # 3. commit_id is the pinned SHA.
  [ "$(jq -r '.commit_id' "$PAYLOAD")" = "$COMMIT_ID" ] \
    || fail "commit_id does not match pinned SHA"
  # 4. The authenticated user has no existing PENDING review on this PR.
  ME=$(gh api user --jq '.login') || fail "could not resolve gh user"
  [ -n "$ME" ] || fail "gh user lookup returned an empty login"
  EXISTING=$(gh api --paginate "repos/$OWNER/$REPO/pulls/$PR_NUMBER/reviews" \
    --jq ".[] | select(.state == \"PENDING\" and .user.login == \"$ME\") | .id") \
    || fail "could not list existing reviews"
  [ -z "$EXISTING" ] || fail "existing PENDING review(s): $EXISTING"
  echo "Preflight OK: $EXPECTED_COMMENTS inline comments"
)
```

- If the preflight fails on check 1 (zero inline comments — e.g.,
  every finding fell outside diff hunks), do not create a review at all. Tell the user
  there are no inline-eligible findings; the verdict comment from
  Step 6.1 already covers them.
- If the preflight fails on check 4, a pending review already exists
  (GitHub allows only one per user per PR). Stop and ask the user
  whether to drop it or keep it; never create a second review and
  never delete it without explicit confirmation.

### Step 6.2c: Create the review (once)

```bash
RUN_DIR='<the exact RUN_DIR printed above>'
source "$RUN_DIR/run-env"
gh api "repos/$OWNER/$REPO/pulls/$PR_NUMBER/reviews" \
  --method POST \
  --input "$PAYLOAD_FILE" \
  > "$RESPONSE_FILE"
```

**Make at most one initial create call per review run.** If it returns
a 2xx response, a review now exists — **never retry the create**, even
if the response looks wrong, output parsing fails, or the comment
count does not match. Go to Step 6.2d and fix forward on the
existing `$REVIEW_ID` (or ask the user to drop it). A second and final
create call is permitted only after the first returns non-2xx and the
matching-review query confirms that no review was created.

If the create call fails (non-2xx, e.g., 422 for a line outside the
diff), do not blindly retry. First run the matching-review query in
Step 6.2d: if exactly one pending review matching this run's marker,
`commit_id`, and authenticated user exists, fetch that review object
into `$RESPONSE_FILE`, treat it as the review for this run, and go to
Step 6.2d. If there are multiple matches, stop and ask the user how
to handle them; do not adopt a review that cannot be confirmed as
this run's review. If the query confirms that no review was created,
fix the offending comments (move them to the review body), re-run all
preflight checks, and make one final create attempt. Never send a
retry with an `event` field or with an empty `comments` array.

### Step 6.2d: Verify before the approval gate

```bash
RUN_DIR='<the exact RUN_DIR printed above>'
source "$RUN_DIR/run-env"
EXPECTED_COMMENTS=$(jq '.comments | length' "$PAYLOAD_FILE")
REVIEW_ID=$(jq -r '.id' < "$RESPONSE_FILE")
[[ "$REVIEW_ID" =~ ^[0-9]+$ ]] || { echo "Response has no numeric review ID" >&2; exit 1; }
# Re-fetch the live review so state reflects GitHub now, not the create response.
gh api "repos/$OWNER/$REPO/pulls/$PR_NUMBER/reviews/$REVIEW_ID" \
  > "$RUN_DIR/review-live.json" \
  || { echo "Could not fetch review $REVIEW_ID" >&2; exit 1; }
cp "$RUN_DIR/review-live.json" "$RESPONSE_FILE"
REVIEW_STATE=$(jq -r '.state' < "$RESPONSE_FILE")
# Fail if any comment page fails; never compare a partial count.
gh api --paginate \
  "repos/$OWNER/$REPO/pulls/$PR_NUMBER/reviews/$REVIEW_ID/comments" \
  --jq 'length' > "$RUN_DIR/comment-page-counts.txt" \
  || { echo "Comment lookup failed; count is unverified" >&2; exit 1; }
ACTUAL_COMMENTS=$(jq -s 'add // 0' "$RUN_DIR/comment-page-counts.txt")
echo "review=$REVIEW_ID state=$REVIEW_STATE comments=$ACTUAL_COMMENTS expected=$EXPECTED_COMMENTS"
fail() { echo "Verification failed: $*" >&2; exit 1; }
[ "$REVIEW_STATE" = "PENDING" ] || fail "review state is $REVIEW_STATE, not PENDING"
[ "$(jq -r '.commit_id' "$RESPONSE_FILE")" = "$COMMIT_ID" ] || fail "review commit_id does not match $COMMIT_ID"
jq -e --arg marker "$REVIEW_RUN_MARKER" '.body | contains($marker)' "$RESPONSE_FILE" >/dev/null \
  || fail "review body does not contain this run's marker"
[ "$ACTUAL_COMMENTS" = "$EXPECTED_COMMENTS" ] || fail "found $ACTUAL_COMMENTS inline comments, expected $EXPECTED_COMMENTS"
echo "Verification OK"
```

The script exits non-zero unless all of these hold. Proceed to
Step 6.3 only when it prints `Verification OK`:

- `$REVIEW_ID` is a non-empty numeric ID (not `null`)
- `$REVIEW_STATE` (from the re-fetched review) is `PENDING`
- The response's `commit_id` equals `$COMMIT_ID`
- The response body contains the exact `$REVIEW_RUN_MARKER`
- `$ACTUAL_COMMENTS` equals `$EXPECTED_COMMENTS`

If the response file is missing or unparseable after a successful
create, recover this run's PENDING review on the PR, fetch that
review object into `$RESPONSE_FILE`, and re-run this
verification step — do **not** create again:

```bash
RUN_DIR='<the exact RUN_DIR printed above>'
source "$RUN_DIR/run-env"
ME=$(gh api user --jq '.login') || { echo "Identity lookup failed; matching-review result is unresolved" >&2; exit 1; }
[ -n "$ME" ] || { echo "Identity lookup returned an empty login; matching-review result is unresolved" >&2; exit 1; }
REVIEW_RUN_MARKER=$(cat "$TOKEN_FILE") || { echo "Could not read review run marker" >&2; exit 1; }
[ -n "$REVIEW_RUN_MARKER" ] || { echo "Review run marker is empty" >&2; exit 1; }
if ! gh api --paginate \
  "repos/$OWNER/$REPO/pulls/$PR_NUMBER/reviews" \
  --jq ".[] | select(.state == \"PENDING\" and .user.login == \"$ME\" and .commit_id == \"$COMMIT_ID\" and (.body | contains(\"$REVIEW_RUN_MARKER\"))) | .id" \
  > "$RUN_DIR/candidates.txt"; then
  echo "Matching-review lookup failed; do not retry create" >&2
  exit 1
fi
CANDIDATE_COUNT=$(awk 'NF {count++} END {print count+0}' "$RUN_DIR/candidates.txt")
if [ "$CANDIDATE_COUNT" -eq 1 ]; then
  RECOVERED_REVIEW_ID=$(awk 'NF' "$RUN_DIR/candidates.txt" | head -1)
  gh api "repos/$OWNER/$REPO/pulls/$PR_NUMBER/reviews/$RECOVERED_REVIEW_ID" \
    > "$RESPONSE_FILE"
else
  echo "Matching reviews found: $CANDIDATE_COUNT"
  awk 'NF' "$RUN_DIR/candidates.txt"
fi
```

Distinguish lookup outcomes:

- **Lookup failed**: the `gh api` command returned non-zero. Do not
  guess, retry the lookup blindly, or create another review.
- **Zero matches**: the lookup succeeded and found no review. During
  missing-response recovery, stop and report that no matching review
  can be recovered. After a failed create only, this confirms no
  review was created and permits the one final retry documented in
  Step 6.2c.
- **One match**: fetch and verify that review.
- **Multiple matches**: do not guess. Show the candidate review IDs
  to the user and ask which review belongs to this run.

If any check fails, do not submit and do not create another review.
Report the mismatch to the user with the review ID and offer to
"drop" it (Step 6.3) so they can decide how to proceed.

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
RUN_DIR='<the exact RUN_DIR printed above>'
source "$RUN_DIR/run-env"
REVIEW_ID=$(jq -r '.id' "$RESPONSE_FILE")
[[ "$REVIEW_ID" =~ ^[0-9]+$ ]] || { echo "Verified response has no numeric review ID" >&2; exit 1; }
gh api "repos/$OWNER/$REPO/pulls/$PR_NUMBER/reviews/$REVIEW_ID/events" \
  --method POST -f event="COMMENT"
```

On "request changes":
```bash
RUN_DIR='<the exact RUN_DIR printed above>'
source "$RUN_DIR/run-env"
REVIEW_ID=$(jq -r '.id' "$RESPONSE_FILE")
[[ "$REVIEW_ID" =~ ^[0-9]+$ ]] || { echo "Verified response has no numeric review ID" >&2; exit 1; }
gh api "repos/$OWNER/$REPO/pulls/$PR_NUMBER/reviews/$REVIEW_ID/events" \
  --method POST -f event="REQUEST_CHANGES"
```

On "drop":
```bash
RUN_DIR='<the exact RUN_DIR printed above>'
source "$RUN_DIR/run-env"
REVIEW_ID=$(jq -r '.id' "$RESPONSE_FILE")
[[ "$REVIEW_ID" =~ ^[0-9]+$ ]] || { echo "Verified response has no numeric review ID" >&2; exit 1; }
gh api -X DELETE "repos/$OWNER/$REPO/pulls/$PR_NUMBER/reviews/$REVIEW_ID"
```
