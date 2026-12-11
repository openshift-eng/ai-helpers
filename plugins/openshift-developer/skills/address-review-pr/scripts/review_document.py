#!/usr/bin/env python3
"""Prepare a local document review from a caller-verified PR and checkout."""

import argparse
from collections import Counter
import contextlib
import hashlib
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
from urllib.parse import unquote, urlsplit

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL.parent / "has-review-work" / "scripts"))
from collect_review_work import check_authorized, review_comments, run_gh
from check_replied import EXACT_REPLY_MARKER

FORMAT = "address-review-document-v1"
KEY = r"[A-Z][A-Z0-9]*-[1-9][0-9]*"
SHA = r"[0-9a-f]{40}"
SCHEME_RUN = re.compile(r"[a-z0-9+.-]+", re.IGNORECASE)
SCHEME_START = re.compile(r"\b[a-z]", re.IGNORECASE)
EXTERNAL_URL_PREFIX = re.compile(r"(?<![\w:/])//|\bwww\.|\bmailto:", re.IGNORECASE)
EXTERNAL_URL_TAIL = re.compile(r"[^\s<>\[\]()\"']+")
MAX_DOCUMENT = 80_000
FEEDBACK_FIELDS = ("type", "id", "author", "body", "created_at", "thread_id", "thread_root_id")


class Stop(Exception):
    """An error safe to include in caller output."""


def require(condition, message):
    if not condition:
        raise Stop(message)


def git(directory, *args, data=None, index=None, message="Git could not verify the document"):
    env = dict(os.environ, GIT_INDEX_FILE=str(index)) if index is not None else None
    result = subprocess.run(
        ["git", "-C", str(directory), *args], env=env, input=data,
        capture_output=True, timeout=60, check=False,
    )
    require(result.returncode == 0, message)
    return result.stdout


def scheme_prefixes(text):
    # Find each maximal run once, checking for the delimiter before looking
    # for a valid scheme start within that run.
    for run in SCHEME_RUN.finditer(text):
        if text.startswith("://", run.end()):
            start = SCHEME_START.search(text, run.start(), run.end())
            if start:
                yield start.start(), run.end() + 3


def external_urls(text):
    # Decode escapes before checking for absolute and protocol-relative links.
    text = unquote(unescape(text)).replace("\\/", "/")
    prefixes = (match.span() for match in EXTERNAL_URL_PREFIX.finditer(text))
    end = 0
    for start, prefix_end in merge(scheme_prefixes(text), prefixes):
        if start >= end:
            match = EXTERNAL_URL_TAIL.match(text, prefix_end)
            if match:
                end = match.end()
                yield text[start:end]


def changed_file(directory, old, new, expected):
    raw = git(directory, "diff", "--raw", "--abbrev=40", "--no-renames", "--no-relative",
              "--ignore-submodules=none", "-z", old, new, "--")
    parts = raw.split(b"\0")
    require(len(parts) == 3 and parts[2] == b"", "Diff must contain exactly one review document")
    metadata, path = parts[0].decode().split(), parts[1].decode()
    old_mode, new_mode = (":000000", "100644") if expected == "A" else (":100644", "100644")
    require(metadata[:2] == [old_mode, new_mode] and metadata[-1] == expected,
            "Diff must contain one regular Markdown document with the expected change")
    return path


def validate_document(original, revised, no_new_em_dashes):
    require(isinstance(revised, str) and 0 < len(revised.encode()) <= MAX_DOCUMENT
            and revised.endswith("\n") and not re.search(r"[\x00-\x08\x0b-\x1f\x7f]", revised)
            and re.search(r"^# \S", revised, re.MULTILINE),
            "Documentation check failed: expected a UTF-8 Markdown document with a top-level heading")
    require(not Counter(external_urls(revised)) - Counter(external_urls(original)),
            "Documentation check failed: revision would introduce an external URL")
    if no_new_em_dashes:
        require(revised.count("—") <= original.count("—"),
                "Documentation check failed: revision adds an em dash")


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


def public_issue_context(issues):
    parent, planning = issues["parent"], issues["planning"]
    keys = (parent["key"], planning["key"])
    require(all(re.fullmatch(KEY, key) for key in keys) and keys[0] != keys[1]
            and planning["fields"]["issuetype"]["subtask"] is True
            and planning["fields"]["parent"]["key"] == keys[0],
            "Jira did not confirm the planning subtask and parent relationship")
    origins = [urlsplit(issue["self"]) for issue in (parent, planning)]
    require(all(origin.scheme == "https" and origin.hostname and origin.netloc == origin.hostname
                for origin in origins) and origins[0].netloc == origins[1].netloc,
            "Invalid Jira issue origin")

    # The caller must obtain both issues anonymously. Only these fields are
    # used, and lines with external links are kept out of the worker input.
    context = {}
    for role, issue in (("parent", parent), ("planning", planning)):
        fields = issue["fields"]
        require(fields.get("security") is None, "Jira context is restricted")
        context[role] = {"key": issue["key"]}
        for field in ("summary", "description"):
            value = fields[field]
            require(value is None or isinstance(value, str), "Unexpected Jira context format")
            context[role][field] = "\n".join(
                line for line in (value or "").splitlines() if next(external_urls(line), None) is None
            )[:12000]
    return context


def verify_pull(target):
    repo, number = target["repo"], target["number"]
    pr = run_gh(["api", f"repos/{repo}/pulls/{number}"])
    head, base = pr["head"], pr["base"]
    require(pr["number"] == number and pr["state"] == "open" and pr["merged"] is False
            and pr["user"]["login"].lower() == target["author"].lower()
            and pr["html_url"].lower() == f"https://github.com/{repo.lower()}/pull/{number}"
            and base["repo"]["full_name"].lower() == repo.lower() and base["repo"]["private"] is False
            and head["repo"]["full_name"].lower() == target["head_repo"].lower()
            and head["repo"]["private"] is False and head["ref"] != head["repo"]["default_branch"]
            and (repo.lower() == target["head_repo"].lower() or head["repo"]["fork"] is True)
            and (base["ref"], base["sha"]) == (target["base_ref"], target["base_sha"])
            and (head["ref"], head["sha"]) == (target["head_ref"], target["head_sha"]),
            "Public PR identity, base, or head changed; verify the selection again")


def review_input(directory, request):
    target = request["target"]
    require(set(target) == {"repo", "number", "author", "head_repo", "head_ref", "head_sha",
                            "base_ref", "base_sha", "path", "reply_author", "no_new_em_dashes"}
            and all(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", target[field])
                    and not {".", ".."}.intersection(target[field].split("/"))
                    for field in ("repo", "head_repo"))
            and type(target["number"]) is int and target["number"] > 0
            and all(re.fullmatch(r"[A-Za-z0-9-]+(?:\[bot\])?", target[field])
                    for field in ("author", "reply_author"))
            and all(re.fullmatch(SHA, target[field]) for field in ("head_sha", "base_sha"))
            and type(target["no_new_em_dashes"]) is bool,
            "Expected an explicit PR identity and document policy")
    path = target["path"]
    require(isinstance(path, str) and path.endswith(".md")
            and not {"", ".", ".."}.intersection(path.split("/")), "Expected a pinned Markdown path")
    require(git(directory, "rev-parse", "--is-bare-repository").strip() == b"true",
            "Document review requires a caller-owned bare repository")
    for side in ("base", "head"):
        git(directory, "check-ref-format", f"refs/heads/{target[f'{side}_ref']}")
        require(git(directory, "cat-file", "-t", target[f"{side}_sha"]).strip() == b"commit",
                "PR base and head must be commit objects")
    context = public_issue_context(request["issues"])
    verify_pull(target)
    head, base = target["head_sha"], target["base_sha"]
    merge_base = git(directory, "merge-base", "--all", base, head).decode().strip()
    require(re.fullmatch(SHA, merge_base), "PR does not have a unique verified merge base")
    require(changed_file(directory, merge_base, head, "A") == path,
            "PR diff does not match the pinned document")
    original = git(directory, "cat-file", "blob", f"{head}:{path}")
    require(len(original) <= MAX_DOCUMENT, "Review document exceeds worker input limit")
    snapshot = review_comments(target["repo"], target["number"], target["reply_author"],
                               exact_replies=True, include_approved=True)
    verify_pull(target)
    return {
        "format": FORMAT, "target": target, "merge_base": merge_base,
        "model_input": {"issues": context, "path": path, "document": original.decode(),
                        "comments": snapshot["comment_candidates"]},
    }


def document_patch(directory, target, merge_base, revised):
    head, path = target["head_sha"], target["path"]
    with tempfile.TemporaryDirectory(prefix="review-index-") as work:
        index = Path(work) / "index"
        git(directory, "read-tree", head, index=index)
        blob = git(directory, "hash-object", "-w", "--stdin", data=revised.encode()).decode().strip()
        git(directory, "update-index", "--cacheinfo", f"100644,{blob},{path}", index=index)
        tree = git(directory, "write-tree", index=index).decode().strip()
    for old, expected in ((head, "M"), (merge_base, "A")):
        require(changed_file(directory, old, tree, expected) == path,
                "Candidate changed the pinned document path")
        git(directory, "diff", "--check", "--no-ext-diff", "--no-textconv", old, tree, "--",
            message="Documentation check failed: git diff --check")
    return git(directory, "diff", "--binary", "--full-index", "--no-color", "--no-ext-diff",
               "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", head, tree, "--").decode()


def feedback_digest(feedback):
    evidence = json.dumps([feedback.get(field) for field in FEEDBACK_FIELDS], ensure_ascii=True)
    return hashlib.sha256(evidence.encode()).hexdigest()


def fixed_drafts(candidates, fixed):
    deliveries = {}
    for feedback in candidates:
        kind, identifier = feedback["type"], feedback["id"]
        if (kind, identifier) not in fixed:
            continue
        root = feedback.get("thread_root_id")
        if kind == "review_comment":
            require(type(root) is int and root > 0, "Invalid review thread root")
        destination = ("inline", root) if kind == "review_comment" else (kind, identifier)
        deliveries.setdefault(destination, []).append({
            "type": kind, "id": identifier, "feedback_sha256": feedback_digest(feedback),
        })
    drafts = []
    for (destination, identifier), targets in deliveries.items():
        body = "Updated the review document to address this feedback.\n\n---\n*AI-assisted response*"
        body += "".join("\n" + EXACT_REPLY_MARKER.format(t["type"], t["id"]) for t in targets)
        drafts.append({"thread_root_id": identifier if destination == "inline" else None,
                       "targets": targets, "body": body})
    return drafts


def prepare(directory, request, previous, result):
    current = review_input(directory, request)
    require(current == previous, "Prepared input or review feedback changed; collect it again")
    target, inputs = current["target"], current["model_input"]
    candidates = inputs["comments"]
    fixed, counts = reply_targets(result, candidates)
    revised, original = result["document"], inputs["document"]
    patch, replies = None, []
    if revised is None or revised == original:
        require(not fixed, "Worker claimed a fix without a document revision")
    else:
        require(fixed, "Worker proposed a revision with no addressed review feedback")
        validate_document(original, revised, target["no_new_em_dashes"])
        patch = document_patch(directory, target, current["merge_base"], revised)
        replies = fixed_drafts(candidates, set(fixed))
    verify_pull(target)
    return {"format": FORMAT, "status": "prepared" if patch is not None else "no_change",
            "target": target, "patch": patch, "reply_drafts": replies, "dispositions": dict(counts)}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--format", action="version", version=FORMAT)
    parser.add_argument("--prompt", action="store_true", help="Print the tool-free document review instructions")
    sub = parser.add_subparsers(dest="action")
    for action in ("input", "prepare"):
        command = sub.add_parser(action)
        for name in ("--request", "--git-dir", "--output"):
            command.add_argument(name, type=Path, required=True)
        if action == "prepare":
            command.add_argument("--input", type=Path, required=True)
            command.add_argument("--result", type=Path, required=True)
    args = parser.parse_args()
    if args.prompt and args.action is None:
        for name in ("review-guidance.md", "document-output.md"):
            print((SKILL / "references" / name).read_text(encoding="utf-8"))
        return 0
    if args.action is None or args.prompt:
        parser.error("Specify input, prepare, or --prompt")
    try:
        # Helpers or tools can include untrusted API text in diagnostics.
        with contextlib.redirect_stderr(io.StringIO()):
            request = read_json(args.request)
            if args.action == "input":
                result = review_input(args.git_dir, request)
            else:
                result = prepare(args.git_dir, request, read_json(args.input), read_json(args.result))
            payload = json.dumps(result) + "\n"
            with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                           "w", encoding="utf-8") as output:
                output.write(payload)
    except Stop as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1
    except (KeyError, ValueError, RuntimeError, OSError, TypeError, IndexError, subprocess.TimeoutExpired,
            check_authorized.OwnersLookupError, check_authorized.OrgMembershipLookupError):
        print("ERROR: Could not verify document review input or service response.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
