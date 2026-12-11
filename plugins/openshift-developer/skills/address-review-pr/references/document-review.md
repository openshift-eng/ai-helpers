# Prepare a document review

## Verify the PR and Jira inputs

The caller selects an open public PR, verifies its identity and branch,
fetches the exact base and head into a trusted temporary bare repository,
and pins the original path under its repository policy. The caller must
obtain both Jira issues anonymously, with only the fields needed for identity,
public visibility, context, and the subtask-to-parent relationship. Apply
any additional repository-specific checks in the caller.

The [document helper](../scripts/review_document.py) exposes
`--format` (`address-review-document-v1`) and `--prompt` (shared review
guidance and tool-free document output instructions). Supply a private JSON
request with `issues.parent` and `issues.planning` as the Jira records and
`target` containing:

- `repo`, `number`, and `author` for the selected PR.
- `head_repo`, `head_ref`, `head_sha`, `base_ref`, and `base_sha` for its
  exact refs and commits.
- `path` for the pinned Markdown document, `reply_author` for the trusted
  publisher identity used to recognize exact prior replies, and the boolean
  `no_new_em_dashes` for the caller's document policy. Supply the exact
  publisher login, including its `[bot]` suffix if present.

## Collect feedback and prepare the patch

With `--request`, `--git-dir`, and a fresh `--output` path, run `input`.
It checks the full diff for one newly added regular Markdown file and
collects authorized comments through the same intake as ordinary reviews.
Only the `model_input` object and the prompt go to the worker. The caller
isolates the worker from tools, the trusted files, and write credentials.
Keep Jira input, feedback snapshots, worker results, and proposed changes
out of logs and public artifacts.

Run `prepare` with the same request and Git directory plus `--input`
pointing to the trusted input file and `--result` pointing to the worker's
JSON. The helper rereads the PR and feedback and checks the candidate against
the pinned path, original content, and document policy. A stale, missing,
or changed input fails. A valid result has one explicit status:

- `prepared` contains a patch against the recorded head and reply drafts
  for fixed feedback. Each draft gives its exact feedback IDs and the inline
  thread root, or a null root for the PR conversation. Each target records
  a digest of the original feedback as computed by the helper's
  `feedback_digest` function. Draft bodies use trusted wording with
  exact target markers. Worker prose is excluded.
- `no_change` contains no patch or replies. It may include counts for
  explanation, out-of-scope, or decision drafts in the private worker result.

## Hand off the result

The result is a local handoff. Publication requires separate authorization.
Before using it, recheck the exact PR identity, live refs, and continued
eligibility of the reply targets. Apply the patch only to its recorded head.
Verify the resulting full diff, public disclosure, and repository checks
before any update.
Use a normal fast-forward if authorized. Confirm the revision is public on
the intended PR before delivering any fixed replies. A missing or invalid
handoff, `no_change`, or an unconfirmed ref update provides no evidence of
publication. Reconcile ambiguous updates or partial delivery with live
state and exact reply markers before any retry.
