#!/usr/bin/env python3
"""Collect a read-only PR snapshot for has-review-work's semantic decision.

This helper returns JSON evidence, not COMMENT_WORK. The skill decides whether
the remaining comments contain requests rather than pure acknowledgments.
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

from filter_optional_checks import filter_checks
from label_checks import label_checks, validate_labels
from is_slash_command_only import is_slash_command_only

# Reuse the worker's authorization policy and historical reply signatures.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "address-review-pr" / "scripts"))
import check_authorized
from check_replied import is_bot_reply, normalized_login, paginated_items

GH_TIMEOUT = 30
MAX_COMMENT_BODY_LENGTH = 5000
# Keep the existing marker spelling so an exact reply can be recognized on retry.
EXACT_REPLY_MARKER = "<!-- trt-plan-review: {} {} -->"
EXACT_REPLY_PATTERN = re.compile(r"<!-- trt-plan-review: (issue_comment|review|review_comment) ([1-9][0-9]*) -->")
THREAD_QUERY = """
query($owner:String!,$repo:String!,$number:Int!,$endCursor:String) {
  repository(owner:$owner, name:$repo) {
    pullRequest(number:$number) {
      reviewThreads(first:100, after:$endCursor) {
        nodes { id isResolved comments(first:1) { nodes { databaseId } } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


def run_gh(args: list[str], *, allow_failure_json: bool = False) -> Any:
    result = subprocess.run(
        ["gh", *args], capture_output=True, text=True, timeout=GH_TIMEOUT,
    )
    if result.returncode and not allow_failure_json:
        raise RuntimeError(f"gh request failed (exit {result.returncode})")
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as err:
        # gh pr checks prints plain text when a PR has no checks. Any non-JSON
        # result from that call is an empty check list.
        if allow_failure_json:
            return []
        raise RuntimeError("gh request did not return valid JSON") from err
    return value


def fetch_threads(owner: str, repo: str, number: int) -> dict[int, dict]:
    pages = run_gh([
        "api", "graphql", "--paginate", "--slurp",
        "-f", f"owner={owner}", "-f", f"repo={repo}",
        "-F", f"number={number}", "-f", f"query={THREAD_QUERY}",
    ])
    roots = {}
    for page in pages:
        if page.get("errors"):
            raise RuntimeError("GraphQL review-thread lookup failed")
        connection = page["data"]["repository"]["pullRequest"]["reviewThreads"]
        for thread in connection["nodes"]:
            # All REST replies point to the thread's root. Only its id is needed,
            # so nested comment pagination is unnecessary, even in long threads.
            for comment in thread["comments"]["nodes"]:
                roots[comment["databaseId"]] = thread
    return roots


class Authorizer:
    """Cache OWNERS once and organization membership once per login."""

    def __init__(self, owner: str, repo: str):
        self.owner = owner
        self.repo = repo
        self.owners: set[str] | None = None
        self.cache: dict[str, bool] = {}

    def __call__(self, login: str) -> bool:
        key = login.lower()
        if key not in self.cache:
            if key in {bot.lower() for bot in check_authorized.APPROVED_BOTS}:
                self.cache[key] = True
            elif not login or normalized_login(login) in check_authorized.IGNORED_ACCOUNTS or key.endswith("[bot]"):
                self.cache[key] = False
            else:
                if self.owners is None:
                    self.owners = {
                        user.lower() for user in check_authorized.get_authorized_users(self.owner, self.repo)
                    }
                self.cache[key] = key in self.owners or check_authorized.is_org_member(self.owner, login)
        return self.cache[key]


def exact_reply_targets(inline, conversation, agent_login):
    """Read trailing target markers from replies by the explicitly trusted author."""
    answered = set()
    for replies, inline_reply in ((inline, True), (conversation, False)):
        for reply in replies:
            login = (reply.get("user") or {}).get("login", "")
            if not login or login.lower() != agent_login.lower():
                continue
            root = reply.get("in_reply_to_id") if inline_reply else None
            if inline_reply and (type(root) is not int or root < 1):
                continue
            for line in reversed((reply.get("body") or "").rstrip().splitlines()):
                marker = EXACT_REPLY_PATTERN.fullmatch(line)
                if not marker:
                    break
                kind, target = marker.groups()
                if inline_reply == (kind == "review_comment"):
                    answered.add((kind, int(target), root))
    return answered


def ordinary_reply_times(inline, conversation, bot_reply):
    latest_inline_reply: dict[int, str] = {}
    for comment in inline:
        if bot_reply(comment):
            root = comment.get("in_reply_to_id") or comment["id"]
            latest_inline_reply[root] = max(
                latest_inline_reply.get(root, ""), comment["created_at"],
            )
    latest_conversation_reply = max(
        (c["created_at"] for c in conversation if bot_reply(c)), default="",
    )
    latest_bot_reply = max(latest_conversation_reply, max(latest_inline_reply.values(), default=""))
    return latest_inline_reply, latest_bot_reply, latest_conversation_reply


def collect_candidates(
    inline: list[dict], reviews: list[dict], conversation: list[dict],
    threads: dict[int, dict], agent_login: str, authorize, *, exact_replies: bool = False,
    include_approved: bool = False,
) -> tuple[list[dict], dict[str, int]]:
    """Filter a single snapshot; never mutate shell state or refetch per item."""
    def bot_reply(comment: dict) -> bool:
        login = (comment.get("user") or {}).get("login", "")
        if exact_replies:
            return bool(login and login.lower() == agent_login.lower()) or is_bot_reply(login, "")
        return is_bot_reply(login, comment.get("body", ""), agent_login)

    if exact_replies:
        answered = exact_reply_targets(inline, conversation, agent_login)
        latest_inline_reply, latest_bot_reply, latest_conversation_reply = {}, "", ""
    else:
        answered = set()
        latest_inline_reply, latest_bot_reply, latest_conversation_reply = ordinary_reply_times(
            inline, conversation, bot_reply,
        )

    candidates = []
    skipped = Counter()
    for kind, items in (
        ("review_comment", inline), ("review", reviews), ("issue_comment", conversation),
    ):
        for comment in items:
            login = (comment.get("user") or {}).get("login", "")
            body = comment.get("body") or ""
            if bot_reply(comment) or normalized_login(login) in check_authorized.IGNORED_ACCOUNTS:
                skipped["bot"] += 1
                continue
            if kind == "review":
                state = comment.get("state")
                if state == "PENDING" or (state == "APPROVED" and not include_approved):
                    skipped["review_state"] += 1
                    continue
            if len(body) > MAX_COMMENT_BODY_LENGTH:
                skipped["oversized"] += 1
                continue
            if is_slash_command_only(body):
                skipped["empty_or_commands"] += 1
                continue

            thread = root = None
            if kind == "review_comment":
                if comment.get("line") is None and comment.get("original_line") is None:
                    skipped["orphaned"] += 1
                    continue
                root = comment.get("in_reply_to_id") or comment["id"]
                thread = threads.get(root)
                if thread is None:
                    raise RuntimeError("Inline comment missing from review-thread snapshot; retry")
                if thread["isResolved"]:
                    skipped["resolved"] += 1
                    continue
                replied_at = latest_inline_reply.get(root, "")
                created_at = comment["created_at"]
            elif kind == "review":
                replied_at = latest_bot_reply
                created_at = comment["submitted_at"]
            else:
                replied_at = latest_conversation_reply
                created_at = comment["created_at"]

            if exact_replies:
                already_replied = (kind, comment["id"], root) in answered
            else:
                already_replied = replied_at and replied_at > created_at
            if already_replied:
                skipped["replied"] += 1
                continue
            if not authorize(login):
                skipped["unauthorized"] += 1
                continue
            candidate = {
                "type": kind, "id": comment["id"], "author": login,
                "body": body, "created_at": created_at,
            }
            if thread is not None:
                candidate.update(
                    thread_id=thread["id"], path=comment.get("path"),
                    line=comment.get("line"), original_line=comment.get("original_line"),
                    diff_hunk=comment.get("diff_hunk", ""),
                )
                candidate["thread_root_id"] = root
            candidates.append(candidate)
    return candidates, dict(skipped)


def check_runs(checks: list[dict]) -> set[tuple[str, str]]:
    # The link identifies the run, so a retest that fails again is new work.
    return {(c["name"], c.get("link") or "") for c in checks}


def ci_decision(failing: list[dict], head: str, context: dict) -> str:
    if not failing:
        return "no"
    previous = context.get("previous_failing_checks")
    if previous is None or head != context.get("previous_head_ref_oid"):
        return "yes"
    return "yes" if check_runs(failing) != check_runs(previous) else "no"


def validate_checks(value: Any) -> list[dict]:
    if not isinstance(value, list) or any(
        not isinstance(c, dict) or any(not isinstance(c.get(k), str) for k in ("name", "state", "bucket"))
        for c in value
    ):
        raise ValueError("Checks must be a JSON array with name, state, and bucket strings")
    return value


def pull_metadata(repo, number):
    pr_args = [str(number)] if number is not None else []
    metadata = run_gh(["pr", "view", *pr_args, "--repo", repo, "--json", "number,headRefOid,labels"])
    head = metadata["headRefOid"]
    actual = metadata["number"]
    if (type(actual) is not int or actual < 1 or (number is not None and actual != number)
            or not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head)):
        raise ValueError("PR metadata has an invalid number or head SHA")
    return metadata


def review_comments(repo, number, agent=None, *, exact_replies=False, include_approved=False):
    """Read and filter authorized review feedback without querying CI checks."""
    owner, repo_name = repo.split("/")
    if exact_replies and not agent:
        raise ValueError("Exact reply matching needs a trusted author")
    if not agent:
        agent = run_gh(["api", "user"])["login"]
    if not isinstance(agent, str):
        raise ValueError("Agent login must be a string")

    prefix = f"repos/{repo}"
    inline = paginated_items(f"{prefix}/pulls/{number}/comments", run_gh)
    reviews = paginated_items(f"{prefix}/pulls/{number}/reviews", run_gh)
    conversation = paginated_items(f"{prefix}/issues/{number}/comments", run_gh)
    threads = fetch_threads(owner, repo_name, number)
    candidates, skipped = collect_candidates(
        inline, reviews, conversation, threads, agent, Authorizer(owner, repo_name),
        exact_replies=exact_replies, include_approved=include_approved,
    )
    return {"comment_candidates": candidates, "skipped": skipped}


def verify_head(repo, number, head):
    final_head = run_gh(["pr", "view", str(number), "--repo", repo, "--json", "headRefOid"])["headRefOid"]
    if final_head != head:
        raise RuntimeError("PR head changed during collection; retry")


def collect_snapshot(repo: str, number: int | None, context: dict, *, comments_only=False) -> dict:
    metadata = pull_metadata(repo, number)
    number = metadata["number"]
    head = metadata["headRefOid"]
    snapshot = {"head_ref_oid": head}
    if not comments_only:
        validate_labels(metadata["labels"])
    # The ordinary review worker also reads actionable text attached to an
    # approval. An approval alone does not wake the polling gate.
    snapshot.update(review_comments(repo, number, context.get("agent_login"), include_approved=comments_only))
    if not comments_only:
        check_args = ["pr", "checks", str(number), "--repo", repo, "--json", "name,state,bucket,link"]
        checks = validate_checks(run_gh(check_args, allow_failure_json=True))
        failing = filter_checks(checks) + label_checks(metadata["labels"])
        snapshot.update(ci_work=ci_decision(failing, head, context), failing_checks=failing)
    verify_head(repo, number, head)
    return snapshot


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr", type=int)
    parser.add_argument("--repo")
    parser.add_argument("--comments-only", action="store_true", help="Collect review feedback without querying CI")
    parser.add_argument("--context-stdin", action="store_true", help="Read optional caller context as JSON from stdin")
    args = parser.parse_args()
    try:
        context = json.load(sys.stdin) if args.context_stdin else {}
        if not isinstance(context, dict):
            raise ValueError("Caller context must be a JSON object")
        if context.get("previous_failing_checks") is not None:
            validate_checks(context["previous_failing_checks"])
        repo = args.repo or run_gh(["repo", "view", "--json", "nameWithOwner"])["nameWithOwner"]
        if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ValueError("Repository must be owner/repo")
        if args.pr is not None and args.pr < 1:
            raise ValueError("PR number must be positive")
        if args.comments_only:
            snapshot = collect_snapshot(repo, args.pr, context, comments_only=True)
        else:
            snapshot = collect_snapshot(repo, args.pr, context)
    except (
        RuntimeError, ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired,
        check_authorized.OwnersLookupError, check_authorized.OrgMembershipLookupError,
    ) as err:
        print(f"ERROR: cannot collect review work: {err}", file=sys.stderr)
        return 1
    print(json.dumps(snapshot, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
