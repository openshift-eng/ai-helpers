#!/usr/bin/env python3
"""
Download everything the analysis needs about one bug into a local directory,
so that the analysing agent does not need Jira credentials.

Writes into --out:
    bug.md           the bug as readable text: fields, description, comments, links
    issue.json       the raw issue
    attachments/     attachments up to --max-attachment-mb each (others are listed in bug.md)
    linked/<KEY>.md  each linked issue
    similar.md       recently updated bugs in the same components with a similar summary

Usage:
    python3 fetch_bug.py OCPBUGS-12345 --out ./bug [--config team.json] [--max-attachment-mb 200]

When the team config publishes comments publicly, comments restricted to a group
or role are left out of the copy, so a public analysis cannot quote them.
"""

import argparse
import json
import os
import re
import shutil
import sys

import common

FIELDS = ["summary", "description", "components", "versions", "fixVersions", "priority", "labels",
          "status", "reporter", "assignee", "created", "updated", "issuelinks", "attachment",
          "environment", "issuetype", "security"]


def _name(value):
    if isinstance(value, dict):
        return value.get("name") or value.get("displayName") or value.get("value") or ""
    return value or ""


def _names(values):
    return ", ".join(_name(v) for v in values or []) or "-"


def safe_filename(attachment):
    name = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(attachment.get("filename") or "file"))
    return "%s-%s" % (attachment["id"], name.lstrip(".") or "file")


def render_issue(issue, comments=()):
    f = issue["fields"]
    lines = [
        "# %s: %s" % (issue["key"], f.get("summary", "")),
        "",
        "- Status: %s" % _name(f.get("status")),
        "- Priority: %s" % _name(f.get("priority")),
        "- Components: %s" % _names(f.get("components")),
        "- Affects versions: %s" % _names(f.get("versions")),
        "- Target versions: %s" % _names(f.get("fixVersions")),
        "- Labels: %s" % (", ".join(f.get("labels") or []) or "-"),
        "- Reporter: %s" % _name(f.get("reporter")),
        "- Assignee: %s" % (_name(f.get("assignee")) or "unassigned"),
        "- Created: %s" % f.get("created", ""),
        "- Security level: %s" % (_name(f.get("security")) or "none"),
        "",
        "## Description",
        "",
        common.adf_text(f.get("description")).strip() or "(empty)",
    ]
    environment = common.adf_text(f.get("environment")).strip()
    if environment:
        lines += ["", "## Environment", "", environment]
    links = []
    for link in f.get("issuelinks") or []:
        for side, verb in (("outwardIssue", "outward"), ("inwardIssue", "inward")):
            other = link.get(side)
            if other:
                links.append("- %s %s (%s): %s" % (
                    link.get("type", {}).get(verb, "relates to"), other["key"],
                    _name(other.get("fields", {}).get("status")),
                    other.get("fields", {}).get("summary", "")))
    if links:
        lines += ["", "## Linked issues", ""] + links
    if comments:
        lines += ["", "## Comments"]
        for c in comments:
            restricted = c.get("visibility", {}).get("value")
            lines += ["", "### %s, %s%s" % (
                _name(c.get("author")), c.get("created", ""),
                " (restricted to %s)" % restricted if restricted else ""),
                "", common.adf_text(c.get("body")).strip()]
    return "\n".join(lines) + "\n"


def similar_jql(issue):
    words = re.findall(r"[A-Za-z][A-Za-z0-9-]{3,}", issue["fields"].get("summary", ""))[:8]
    components = ", ".join(common._quote(c["name"]) for c in issue["fields"].get("components") or [])
    if not words or not components:
        return None
    return 'project = OCPBUGS AND component in (%s) AND key != %s AND summary ~ "%s" ORDER BY updated DESC' % (
        components, issue["key"], " OR ".join(words))


def fetch(jira, key, out, max_attachment_bytes, include_restricted=True):
    # Start from empty so nothing from an earlier fetch into the same directory survives.
    for sub in ("attachments", "linked"):
        shutil.rmtree(os.path.join(out, sub), ignore_errors=True)
        os.makedirs(os.path.join(out, sub))
    if os.path.exists(os.path.join(out, "similar.md")):
        os.remove(os.path.join(out, "similar.md"))
    issue = jira.request("GET", "/rest/api/3/issue/%s?fields=%s" % (key, ",".join(FIELDS)))
    comments = jira.comments(key)
    if not include_restricted:
        comments = [c for c in comments if not c.get("visibility")]
    with open(os.path.join(out, "issue.json"), "w", encoding="utf-8") as f:
        json.dump({"issue": issue, "comments": comments}, f)

    text = render_issue(issue, comments)
    notes = []
    for attachment in issue["fields"].get("attachment") or []:
        name = safe_filename(attachment)
        if attachment.get("size", 0) > max_attachment_bytes:
            notes.append("- %s: not downloaded (%d bytes exceeds the limit)" % (name, attachment["size"]))
            continue
        try:
            data = jira.request(
                "GET", "/rest/api/3/attachment/content/%s?redirect=false" % attachment["id"], raw=True)
        except common.TriageError as e:
            notes.append("- %s: download failed (%s)" % (name, e))
            continue
        with open(os.path.join(out, "attachments", name), "wb") as f:
            f.write(data)
        notes.append("- attachments/%s (%d bytes)" % (name, len(data)))
    if notes:
        text += "\n## Attachments\n\n" + "\n".join(notes) + "\n"
    with open(os.path.join(out, "bug.md"), "w", encoding="utf-8") as f:
        f.write(text)

    for link in issue["fields"].get("issuelinks") or []:
        other = link.get("outwardIssue") or link.get("inwardIssue")
        if not other or not common.ISSUE_KEY_RE.match(other["key"]):
            continue
        try:
            linked = jira.request("GET", "/rest/api/3/issue/%s?fields=%s" % (other["key"], ",".join(FIELDS)))
            content = render_issue(linked)
        except common.TriageError as e:
            content = "# %s\n\nNot fetched: %s\n" % (other["key"], e)
        with open(os.path.join(out, "linked", other["key"] + ".md"), "w", encoding="utf-8") as f:
            f.write(content)

    jql = similar_jql(issue)
    if jql:
        error = None
        try:
            similar = jira.search(jql, ["summary", "status", "resolution", "fixVersions"], limit=20)
        except common.TriageError as e:
            similar, error = [], e
        with open(os.path.join(out, "similar.md"), "w", encoding="utf-8") as f:
            f.write("# Bugs with a similar summary in the same components\n\n")
            if error:
                f.write("The search failed (%s); absence of results here says nothing about duplicates.\n" % error)
            elif not similar:
                f.write("The search ran and found no similar bugs.\n")
            for s in similar:
                f.write("- %s (%s, %s): %s\n" % (
                    s["key"], _name(s["fields"].get("status")),
                    _name(s["fields"].get("resolution")) or "unresolved", s["fields"].get("summary", "")))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Download one bug for offline analysis")
    parser.add_argument("issue")
    parser.add_argument("--out", required=True)
    parser.add_argument("--config")
    parser.add_argument("--max-attachment-mb", type=int, default=200)
    args = parser.parse_args(argv)
    if not common.ISSUE_KEY_RE.match(args.issue):
        print("Error: not an issue key: %s" % args.issue, file=sys.stderr)
        return 2
    try:
        config = common.load_config(args.config)
        fetch(common.Jira(), args.issue, args.out, args.max_attachment_mb * 1024 * 1024,
              include_restricted=common.is_restricted(config))
    except (common.TriageError, OSError, ValueError) as e:
        print("Error: %s" % e, file=sys.stderr)
        return 1
    print("%s fetched" % args.issue)
    return 0


if __name__ == "__main__":
    sys.exit(main())
