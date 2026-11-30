#!/usr/bin/env python3
"""
Publish one triage analysis to Jira: a comment (restricted to the employee group,
or public, per the team config's comment_visibility), then (for a complete
analysis) the done label.

The issue key, the audience and who may be mentioned come from the caller and
the team config, never from the analysis. The analysis and result files are
written by an agent that read untrusted bug content.

    result.json   {"issue": "OCPBUGS-1", "state": "complete" | "waiting",
                   "owner_candidates": ["github-login", ...]}
    analysis.md   the analysis, Markdown

Usage:
    python3 publish.py OCPBUGS-1 --result result.json --analysis analysis.md --fingerprint <hex>
    python3 publish.py OCPBUGS-1 --repair-label

Exit codes: 0 done or nothing to do, 1 failed, 3 the comment restriction could
not be confirmed (stop all further writes).
"""

import argparse
import json
import re
import sys

import common
import md_adf

MAX_ANALYSIS_CHARS = 28000
# Jira rejects a comment whose serialized body exceeds 32767 characters.
MAX_BODY_JSON_CHARS = 30000
LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
FOOTER = ("AI-generated content: this analysis was produced by the OPNET AI triage bot and has not been "
          "reviewed by a human. Please verify before acting on it.")
EXIT_VISIBILITY = 3


class VisibilityError(common.TriageError):
    """The comment is not confirmed to be restricted to the employee group."""


def load_result(path, issue_key):
    with open(path, encoding="utf-8") as f:
        result = json.load(f)
    if not isinstance(result, dict) or result.get("issue") != issue_key:
        raise common.TriageError("result.json is not for %s" % issue_key)
    if result.get("state") not in common.STATES:
        raise common.TriageError("result.json state must be one of %s" % ", ".join(common.STATES))
    candidates = result.get("owner_candidates") or []
    if not isinstance(candidates, list) or not all(
            isinstance(c, str) and LOGIN_RE.match(c) for c in candidates):
        raise common.TriageError("result.json owner_candidates must be a list of GitHub logins")
    return result["state"], candidates[:5]


def owner_paragraph(candidates, people):
    """Mention the first candidate with a known Jira account; name the others in plain text."""
    if not candidates:
        return None
    content = [md_adf.text("Suggested owner: ")]
    mentioned = next((c for c in candidates if (people.get(c) or {}).get("jira_account_id")), None)
    if mentioned:
        content.append({"type": "mention", "attrs": {"id": people[mentioned]["jira_account_id"]}})
        content.append(md_adf.text(" (GitHub %s)" % mentioned))
    else:
        content.append(md_adf.text("GitHub %s (no Jira account on file, not notified)" % candidates[0]))
    others = [c for c in candidates if c != (mentioned or candidates[0])]
    if others:
        content.append(md_adf.text(". Other candidates: %s" % ", ".join(others)))
    return {"type": "paragraph", "content": content}


def build_comment(config, state, analysis, candidates, fingerprint):
    limit = MAX_ANALYSIS_CHARS
    while True:
        text = analysis if len(analysis) <= limit else (
            analysis[:limit] + "\n\n(Analysis truncated to fit a Jira comment.)")
        payload = _comment_payload(config, state, text, candidates, fingerprint)
        if len(json.dumps(payload["body"])) <= MAX_BODY_JSON_CHARS or limit < 1000:
            return payload
        limit = int(limit * 0.8)


def _comment_payload(config, state, analysis, candidates, fingerprint):
    title = "AI triage analysis" if state == "complete" else "AI triage: more data needed"
    content = [{"type": "heading", "attrs": {"level": 2}, "content": [md_adf.text(title)]}]
    owner = owner_paragraph(candidates, config.get("people") or {})
    if owner:
        content.append(owner)
    content.extend(md_adf.convert(analysis))
    content.append({"type": "rule"})
    content.append({"type": "panel", "attrs": {"panelType": "note"}, "content": [
        {"type": "paragraph", "content": [md_adf.text(FOOTER)]},
        {"type": "paragraph", "content": [md_adf.text(common.marker(state, fingerprint), [{"type": "code"}])]},
    ]})
    payload = {"body": {"type": "doc", "version": 1, "content": content}}
    if common.is_restricted(config):
        # Jira accepts the group by ID or by name, not both; the ID survives a group rename.
        if config.get("visibility_group_id"):
            payload["visibility"] = {"type": "group", "identifier": config["visibility_group_id"]}
        else:
            payload["visibility"] = {"type": "group", "value": config["visibility_group"]}
    return payload


def restricted(comment, config):
    visibility = (comment or {}).get("visibility") or {}
    if visibility.get("type") != "group":
        return False
    group_id = config.get("visibility_group_id")
    return visibility.get("value") == config["visibility_group"] or bool(
        group_id and visibility.get("identifier") == group_id)


def ensure_restricted(jira, config, key, comment_id):
    """Read the comment back; delete it and raise VisibilityError unless it is restricted."""
    if not common.is_restricted(config):
        return
    path = "/rest/api/3/issue/%s/comment/%s" % (key, comment_id)
    try:
        confirmed = restricted(jira.request("GET", path), config)
    except common.TriageError:
        confirmed = False
    if not confirmed:
        try:
            jira.request("DELETE", path)
            removed = "it was deleted"
        except common.TriageError:
            removed = "DELETING IT FAILED, remove comment %s by hand" % comment_id
        raise VisibilityError("%s: the comment restriction could not be confirmed; %s" % (key, removed))


def post_comment(jira, config, key, payload):
    created = jira.request("POST", "/rest/api/3/issue/%s/comment" % key, payload)
    ensure_restricted(jira, config, key, created["id"])
    return created["id"]


def add_label(jira, config, key):
    jira.request("PUT", "/rest/api/3/issue/%s" % key,
                 {"update": {"labels": [{"add": config["done_label"]}]}})


def publish(jira, config, key, state=None, analysis=None, candidates=(), fingerprint=None):
    """Returns what was done: skipped-ineligible, labelled, commented or commented+labelled."""
    if not jira.search(common.build_jql(config, key), ["summary"], limit=1):
        return "skipped-ineligible"
    found = common.bot_marker(jira.comments(key), jira.account_id())
    if state is None:
        if not found or found[0] != "complete":
            raise common.TriageError("%s has no complete triage comment to repair the label for" % key)
        # An earlier run may have stopped between posting and checking the restriction.
        ensure_restricted(jira, config, key, found[2])
        add_label(jira, config, key)
        return "labelled"
    done = "commented"
    if found and found[0] == state and found[1] == fingerprint:
        ensure_restricted(jira, config, key, found[2])
        done = "comment-exists"
    else:
        post_comment(jira, config, key, build_comment(config, state, analysis, candidates, fingerprint))
    if state == "complete":
        add_label(jira, config, key)
        done += "+labelled"
    return done


def main(argv=None):
    parser = argparse.ArgumentParser(description="Publish one triage analysis to Jira")
    parser.add_argument("issue")
    parser.add_argument("--config")
    parser.add_argument("--result")
    parser.add_argument("--analysis")
    parser.add_argument("--fingerprint")
    parser.add_argument("--repair-label", action="store_true")
    args = parser.parse_args(argv)
    if not common.ISSUE_KEY_RE.match(args.issue):
        print("Error: not an issue key: %s" % args.issue, file=sys.stderr)
        return 2
    try:
        config = common.load_config(args.config)
        if args.repair_label:
            done = publish(common.Jira(), config, args.issue)
        else:
            if not (args.result and args.analysis and re.fullmatch(r"[0-9a-f]{16}", args.fingerprint or "")):
                parser.error("--result, --analysis and --fingerprint are required")
            state, candidates = load_result(args.result, args.issue)
            with open(args.analysis, encoding="utf-8") as f:
                analysis = f.read().strip()
            if not analysis:
                raise common.TriageError("the analysis is empty")
            done = publish(common.Jira(), config, args.issue, state, analysis, candidates, args.fingerprint)
    except VisibilityError as e:
        print("Error: %s" % e, file=sys.stderr)
        return EXIT_VISIBILITY
    except (common.TriageError, OSError, ValueError) as e:
        print("Error: %s" % e, file=sys.stderr)
        return 1
    print("%s\t%s" % (args.issue, done))
    return 0


if __name__ == "__main__":
    sys.exit(main())
