#!/usr/bin/env python3
"""Trusted planning PR selector and publisher. The model only exchanges text."""

import argparse
from collections import Counter
import contextlib
from heapq import merge
from html import unescape
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import unquote, urlsplit

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))
sys.path.insert(0, str(SKILL.parent / "has-review-work" / "scripts"))
from collect_review_work import (
    PLAN_REPLY_MARKER, check_authorized, collect_snapshot, paginated_items, run_gh,
)

CONTRACT = "trt-plan-review-v1"
NO_NEW_EM_DASHES = {
    "openshift/origin": False,
    "openshift/sippy": True,
    "openshift-eng/ship-status-dash": True,
}
KEY = r"[A-Z][A-Z0-9]*-[1-9][0-9]*"
SHA = r"[0-9a-f]{40}"
SCHEME_RUN = re.compile(r"[a-z0-9+.-]+", re.IGNORECASE)
SCHEME_START = re.compile(r"\b[a-z]", re.IGNORECASE)
URL_PREFIX = re.compile(r"\bwww\.", re.IGNORECASE)
EXTERNAL_URL_PREFIX = re.compile(r"(?<![\w:/])//|\bwww\.|\bmailto:", re.IGNORECASE)
URL_TAIL = re.compile(r"[^\s<>\[\]()]+")
EXTERNAL_URL_TAIL = re.compile(r"[^\s<>\[\]()\"']+")
MAX_DOCUMENT = 80_000
STATE = "plan-review-selection.json"


class Stop(Exception):
    """An error safe to include in CI output."""


def require(condition, message):
    if not condition:
        raise Stop(message)


def command(args, *, message, cwd=None, env=None, data=None, timeout=60):
    try:
        result = subprocess.run(
            args, cwd=cwd, env=env, input=data, capture_output=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as err:
        raise Stop(message) from err
    require(result.returncode == 0, message)
    return result.stdout


def git(directory, *args, data=None, message="Git could not verify the candidate", timeout=60):
    return command(
        ["git", "-C", str(directory), "-c", "push.followTags=false", *args], data=data, message=message, timeout=timeout,
    )


def scheme_prefixes(text):
    # Find each maximal run once, checking for the delimiter before looking
    # for a valid scheme start within that run.
    for run in SCHEME_RUN.finditer(text):
        if text.startswith("://", run.end()):
            start = SCHEME_START.search(text, run.start(), run.end())
            if start:
                yield start.start(), run.end() + 3


def urls(text, prefix=URL_PREFIX, tail=URL_TAIL):
    end = 0
    for start, prefix_end in merge(scheme_prefixes(text), (m.span() for m in prefix.finditer(text))):
        if start >= end:
            match = tail.match(text, prefix_end)
            if match:
                end = match.end()
                yield text[start:end]


def external_urls(text):
    # Decode escapes before checking for absolute and protocol-relative links.
    decoded = unquote(unescape(text))
    return urls(decoded.replace("\\/", "/"), EXTERNAL_URL_PREFIX, EXTERNAL_URL_TAIL)


def issue_context(shared):
    parent_key = (shared / "jira-issue-key").read_text().strip()
    planning_key = (shared / "planning-issue-key").read_text().strip()
    require(
        re.fullmatch(KEY, parent_key) and re.fullmatch(KEY, planning_key) and parent_key != planning_key,
        "Invalid planning or parent issue key",
    )
    parent = json.loads((shared / "jira-issue.json").read_text())
    planning = json.loads((shared / "planning-issue.json").read_text())
    require(
        parent["key"] == parent_key and planning["key"] == planning_key
        and planning["fields"]["issuetype"]["subtask"] is True
        and planning["fields"]["parent"]["key"] == parent_key,
        "Jira did not confirm the planning subtask and parent relationship",
    )
    origins = [urlsplit(issue["self"]) for issue in (parent, planning)]
    require(
        all(origin.scheme == "https" and origin.hostname and origin.netloc == origin.hostname
            for origin in origins) and origins[0].netloc == origins[1].netloc,
        "Invalid Jira issue origin",
    )
    # Init fetches these selected fields anonymously and rejects restricted issues.
    # Comments, attachments, API metadata, and link-bearing lines stay out of model input.
    context = {}
    for role, issue in (("parent", parent), ("planning", planning)):
        fields = issue["fields"]
        require(fields.get("security") is None, "Jira context is restricted")
        content = {"key": issue["key"]}
        for field in ("summary", "description"):
            value = fields[field]
            require(value is None or isinstance(value, str), "Unexpected Jira context format")
            content[field] = "\n".join(
                line for line in (value or "").splitlines() if next(external_urls(line), None) is None
            )[:12000]
        context[role] = content
    return context, f"https://{origins[0].netloc}/browse/"


def pr_metadata(upstream, number):
    return run_gh(["api", f"repos/{upstream}/pulls/{number}"])


def select_pr(upstream, fork, login, context, jira_browse, explicit):
    planning = context["planning"]["key"]
    parent = context["parent"]["key"]
    repo = run_gh(["api", f"repos/{upstream}"])
    require(repo["visibility"] == "public" and repo["full_name"].lower() == upstream,
            "Planning follow-up requires the configured public upstream")

    prefix = f"{planning}: plan for: "
    if explicit:
        require(re.fullmatch(r"[1-9][0-9]*", explicit), "PR_NUMBER must be a positive integer")
        number = int(explicit)
    else:
        # Enumerate open PRs, including all pages. Search indexing can omit recent PRs.
        pulls = paginated_items(f"repos/{upstream}/pulls?state=open", run_gh)
        candidates = [pr["number"] for pr in pulls if pr["title"].startswith(prefix)]
        require(len(candidates) == 1, "Expected one planning PR for the subtask. Supply PR_NUMBER.")
        number = candidates[0]

    pr = pr_metadata(upstream, number)
    require(pr["title"].startswith(prefix), "PR title does not identify the planning subtask")
    # The planner can provide its own body, with Markdown links instead of
    # the fallback labels. Generated HTML comment blocks are not evidence.
    body = re.sub(r"<!--.*?(?:-->|$)", "", pr["body"] or "", flags=re.DOTALL)
    lines = body.splitlines()
    links = set(urls(body))
    expected = {
        "Planning subtask: ": planning,
        "Fixes: ": planning,
        "Parent: ": parent,
    }
    for label, key in expected.items():
        link = jira_browse + key
        marked = [line for line in lines if line.startswith(label)]
        require(link in links and (not marked or marked == [label + link]),
                "PR body does not verify both Jira issues or contains conflicting markers")
    base = pr["base"]
    head = pr["head"]
    require(
        pr["number"] == number and pr["state"] == "open"
        and not pr["merged"] and pr["user"]["login"].lower() == login.lower()
        and base["repo"]["full_name"].lower() == upstream
        and pr["html_url"].lower() == f"https://github.com/{upstream}/pull/{number}"
        and head["repo"]["full_name"].lower() == fork and head["repo"]["fork"] is True
        and head["repo"]["private"] is False and fork != upstream
        and head["ref"] != head["repo"]["default_branch"]
        and all(re.fullmatch(SHA, part["sha"]) for part in (base, head)),
        "PR is not open on the exact configured planner fork and head",
    )
    return {
        "upstream": upstream, "fork": fork, "pr": number,
        "base_ref": base["ref"], "base_sha": base["sha"],
        "head_ref": head["ref"], "head_sha": head["sha"],
    }


def repository_url(repo):
    return f"https://github.com/{repo}.git"


def fetch_pr(directory, selection):
    git(directory, "init", "--bare", "--template=")
    for side, repo_field in (("base", "upstream"), ("head", "fork")):
        source = f"refs/heads/{selection[f'{side}_ref']}"
        git(directory, "check-ref-format", source)
        local = f"refs/verify/{side}"
        git(directory, "fetch", "--no-tags", "--no-recurse-submodules", "--",
            repository_url(selection[repo_field]), f"+{source}:{local}",
            message="Unable to fetch the exact PR and base refs", timeout=180)
        require(git(directory, "rev-parse", f"{local}^{{commit}}").decode().strip()
                == selection[f"{side}_sha"], "PR or base moved during fetch. Retry.")
    bases = git(directory, "merge-base", "--all", selection["base_sha"], selection["head_sha"])
    merge_base = bases.decode().strip()
    require(re.fullmatch(SHA, merge_base), "PR does not have a unique verified merge base")
    return merge_base


def changed_file(directory, old, new, expected):
    raw = git(directory, "diff", "--raw", "--abbrev=40", "--no-renames", "--no-relative",
              "--ignore-submodules=none", "-z", old, new, "--")
    parts = raw.split(b"\0")
    require(len(parts) == 3 and parts[2] == b"", "Diff must contain exactly one planning document")
    metadata, path = parts[0].decode().split(), parts[1].decode()
    old_mode, new_mode = (":000000", "100644") if expected == "A" else (":100644", "100644")
    require(metadata[:2] == [old_mode, new_mode] and metadata[-1] == expected,
            "Diff must contain one regular Markdown document with the expected change")
    return path


def plan_path(directory, merge_base, head, parent):
    path = changed_file(directory, merge_base, head, "A")
    pattern = rf"docs/plans/{re.escape(parent.lower())}-[a-z0-9]+(?:-[a-z0-9]+)*-plan\.md"
    require(re.fullmatch(pattern, path), "Planning path does not match the supported convention")
    # Preserve the path across fresh invocations even when the fork was
    # advanced by another commit that removed an older planning path.
    additions = git(directory, "log", "--first-parent", "--diff-merges=first-parent",
                    "--format=", "--no-renames", "--diff-filter=A", "--name-only", "-z",
                    f"{merge_base}..{head}", "--", "docs/plans/")
    added_plans = {name for name in additions.decode().split("\0") if re.fullmatch(pattern, name)}
    require(added_plans == {path}, "Planning history does not preserve one stable document path")
    return path


def model_result(inputs, model):
    require(re.fullmatch(r"claude-[a-z0-9.-]+", model or ""),
            "Planning review requires a Claude model for the tool-free worker")
    skill = (SKILL / "SKILL.md").read_text()
    section = skill.split("## CI planning review contract (version 1)\n", 1)[1]
    instructions = section.split("## Implementation\n", 1)[0]
    with tempfile.TemporaryDirectory(prefix="plan-review-model-") as home:
        # A fresh CWD and HOME, no inherited credential or tool configuration, and
        # no registered tools. The process receives only Vertex auth and text.
        env = {key: os.environ[key] for key in (
            "CLAUDE_CODE_USE_VERTEX", "CLOUD_ML_REGION", "ANTHROPIC_VERTEX_PROJECT_ID",
            "GOOGLE_APPLICATION_CREDENTIALS",
        ) if key in os.environ}
        env.update({
            "PATH": "/usr/bin:/bin", "HOME": home, "CLAUDE_CONFIG_DIR": home,
            "DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1",
            "DISABLE_NONESSENTIAL_TRAFFIC": "1",
        })
        require(env.get("CLAUDE_CODE_USE_VERTEX") == "1"
                and all(env.get(key) for key in ("CLOUD_ML_REGION", "ANTHROPIC_VERTEX_PROJECT_ID",
                                                 "GOOGLE_APPLICATION_CREDENTIALS")),
                "Planning review model credentials are unavailable")
        output = command([
            "/usr/bin/claude", "--print", "--bare", "--restricted", "--safe-mode",
            "--tools", "", "--disable-slash-commands", "--strict-mcp-config",
            "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "",
            "--no-chrome", "--no-session-persistence", "--model", model,
            "--output-format", "text", "--system-prompt", instructions,
        ], cwd=home, env=env, data=json.dumps(inputs).encode(), timeout=300,
            message="Tool-free planning review worker failed or is unavailable")
    return json.loads(output)


def reply_targets(result, candidates):
    require(isinstance(result, dict) and set(result) == {"document", "replies"}
            and isinstance(result["replies"], list), "Worker returned an invalid result")
    by_id = {(c["type"], c["id"]): c for c in candidates}
    seen = set()
    counts = Counter()
    fixed = []
    for reply in result["replies"]:
        require(isinstance(reply, dict) and set(reply) == {"type", "id", "disposition", "draft"}
                and isinstance(reply["type"], str) and type(reply["id"]) is int
                and isinstance(reply["draft"], str) and 0 < len(reply["draft"]) <= 1000
                and reply["disposition"] in ("fixed", "explanation", "needs_decision", "out_of_scope"),
                "Worker returned an invalid reply draft")
        key = (reply["type"], reply["id"])
        require(key in by_id and key not in seen, "Worker returned an unknown or duplicate reply target")
        seen.add(key)
        counts[reply["disposition"]] += 1
        if reply["disposition"] == "fixed":
            fixed.append(key)
    return fixed, counts


def validate_document(upstream, original, revised):
    require(isinstance(revised, str) and 0 < len(revised.encode()) <= MAX_DOCUMENT
            and revised.endswith("\n") and not re.search(r"[\x00-\x08\x0b-\x1f\x7f]", revised)
            and re.search(r"^# \S", revised, re.MULTILINE),
            "Documentation check failed: expected a UTF-8 Markdown plan with a top-level heading")
    require(not Counter(external_urls(revised)) - Counter(external_urls(original)),
            "Documentation check failed: revision would introduce an external URL")
    if NO_NEW_EM_DASHES[upstream]:
        require(revised.count("—") <= original.count("—"),
                "Documentation check failed: revision adds an em dash")


def candidate_commit(directory, merge_base, selected, original, revised):
    validate_document(selected["upstream"], original, revised)
    head = selected["head_sha"]
    path = selected["path"]
    git(directory, "read-tree", head)
    blob = git(directory, "hash-object", "-w", "--stdin", data=revised.encode()).decode().strip()
    git(directory, "update-index", "--cacheinfo", f"100644,{blob},{path}")
    tree = git(directory, "write-tree").decode().strip()
    for old, expected in ((head, "M"), (merge_base, "A")):
        require(changed_file(directory, old, tree, expected) == path,
                "Publication rejected: candidate changed the pinned path")
        git(directory, "diff", "--check", old, tree, "--",
            message="Documentation check failed: git diff --check")
    return git(
        directory, "-c", "user.name=openshift-trt", "-c", "user.email=openshift-trt@redhat.com",
        "-c", "commit.gpgsign=false", "commit-tree", tree, "-p", head,
        "-m", "docs: address planning review feedback",
    ).decode().strip()


def review_snapshot(upstream, pr, login):
    # Shared helpers can emit diagnostics with untrusted API text and links.
    with contextlib.redirect_stderr(io.StringIO()):
        try:
            return collect_snapshot(upstream, pr, {"agent_login": login, "plan_review": True})
        except (check_authorized.OwnersLookupError, check_authorized.OrgMembershipLookupError) as err:
            raise Stop("Could not verify review author authorization") from err


def publish(directory, selected, commit, fixed, candidates, refresh_selection, login, original):
    upstream, pr = selected["upstream"], selected["pr"]
    planned = {(c["type"], c["id"]): c for c in candidates}
    snapshot = review_snapshot(upstream, pr, login)
    current = {(c["type"], c["id"]): c for c in snapshot["comment_candidates"]}
    require(snapshot["head_ref_oid"] == selected["head_sha"]
            and all(current.get(key) == planned[key] for key in fixed),
            "Review feedback changed before publication. Retry.")
    require(refresh_selection() == original, "PR or base changed before publication. Retry.")
    branch = f"refs/heads/{selected['head_ref']}"
    git(directory, "push", f"--force-with-lease={branch}:{selected['head_sha']}", "--",
        repository_url(selected["fork"]), f"{commit}:{branch}",
        message="Planning revision push was rejected. Inspect the PR head and retry.")
    published = dict(original, head_sha=commit)
    try:
        for attempt in range(4):
            current = refresh_selection()
            if current == published:
                break
            require(current == original and attempt < 3, "PR could not confirm the published revision")
            time.sleep(2)
        print("Planning document published.")
        snapshot = review_snapshot(upstream, pr, login)
        require(snapshot["head_ref_oid"] == commit, "Published head changed before reply delivery")
        eligible = {(c["type"], c["id"]): c for c in snapshot["comment_candidates"]}
        deliveries = {}
        for kind, comment_id in fixed:
            key = (kind, comment_id)
            comment = eligible.get(key)
            # GitHub can move lines or mark a comment outdated after our push.
            evidence = ("author", "body", "created_at", "thread_root_id")
            if comment is None or any(comment.get(field) != planned[key].get(field) for field in evidence):
                continue
            if kind == "review_comment":
                thread = comment["thread_id"]
                root = comment["thread_root_id"]
                require(type(root) is int and root > 0, "Invalid review thread root")
                endpoint = f"repos/{upstream}/pulls/{pr}/comments/{root}/replies"
                delivery = (kind, thread)
            else:
                endpoint = f"repos/{upstream}/issues/{pr}/comments"
                delivery = key
            deliveries.setdefault(delivery, (endpoint, []))[1].append(key)
        for endpoint, targets in deliveries.values():
            body = "Updated the planning document to address this feedback.\n\n---\n*AI-assisted response*"
            body += "".join("\n" + PLAN_REPLY_MARKER.format(kind, comment_id) for kind, comment_id in targets)
            run_gh(["api", "--method", "POST", endpoint, "-f", f"body={body}"])
    except (Stop, RuntimeError, ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired) as err:
        raise Stop("Push completed. Inspect the PR head and review threads before retrying replies.") from err


def run(args):
    shared = Path(os.environ["SHARED_DIR"])
    upstream, fork = [os.environ[key].lower() for key in ("UPSTREAM_REPO", "FORK_REPO")]
    require(upstream in NO_NEW_EM_DASHES and re.fullmatch(r"[a-z0-9_.-]+/[a-z0-9_.-]+", fork)
            and not any(part in (".", "..") for part in fork.split("/")),
            "Planning document checks are unavailable for the configured repository")
    login = (shared / "gh-app-bot-login").read_text().strip()
    require(re.fullmatch(r"[A-Za-z0-9-]+\[bot\]", login), "Invalid configured planner bot login")
    context, browse = issue_context(shared)
    if args.action == "select":
        state = None
        explicit = args.pr
    else:
        state = json.loads((shared / STATE).read_text())
        explicit = str(state["pr"])

    def resolve():
        return select_pr(upstream, fork, login, context, browse, explicit)

    selected = resolve()
    with tempfile.TemporaryDirectory(prefix="plan-review-git-") as directory:
        merge_base = fetch_pr(directory, selected)
        head = selected["head_sha"]
        path = plan_path(directory, merge_base, head, context["parent"]["key"])
        pinned = dict(selected, path=path, parent=context["parent"]["key"],
                      planning=context["planning"]["key"], merge_base=merge_base)
        if state is None:
            target = shared / STATE
            temporary = target.with_suffix(".tmp")
            temporary.write_text(json.dumps(pinned) + "\n")
            temporary.replace(target)
            print(f"Verified planning PR #{selected['pr']} and pinned its document.")
            return

        require(pinned == state, "Planning PR identity, base, head, or pinned path changed. Retry.")
        original = git(directory, "cat-file", "blob", f"{head}:{path}").decode()
        require(len(original.encode()) <= MAX_DOCUMENT, "Planning document exceeds worker input limit")
        snapshot = review_snapshot(upstream, selected["pr"], login)
        require(snapshot["head_ref_oid"] == head, "PR moved during review intake. Retry.")
        if snapshot["failing_checks"]:
            print("Required CI needs separate attention. Planning review performs document checks only.")
        candidates = snapshot["comment_candidates"]
        if not candidates:
            print("No unanswered authorized review feedback.")
            return
        result = model_result({"issues": context, "path": path, "document": original,
                               "comments": candidates}, args.model)
        fixed, counts = reply_targets(result, candidates)
        revised = result["document"]
        if revised is None or revised == original:
            require(not fixed, "Worker claimed a fix without a document revision")
            print(f"No document changes. Draft dispositions: {dict(counts)}")
            return
        require(fixed, "Worker proposed a revision with no addressed review feedback")
        commit = candidate_commit(directory, merge_base, pinned, original, revised)
        print("Trusted planning document checks passed.")
        publish(directory, pinned, commit, fixed, candidates, resolve, login, selected)
        print(f"Review dispositions: {dict(counts)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--contract", action="version", version=CONTRACT)
    sub = parser.add_subparsers(dest="action", required=True)
    select = sub.add_parser("select")
    select.add_argument("--pr", default="")
    respond = sub.add_parser("respond")
    respond.add_argument("--model", required=True)
    args = parser.parse_args()
    try:
        run(args)
    except Stop as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1
    except (KeyError, ValueError, RuntimeError, OSError, TypeError, IndexError, subprocess.TimeoutExpired):
        # Jira, git, GitHub and model payloads are untrusted and may contain sensitive text.
        print("ERROR: Planning review could not verify the input or service response.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
