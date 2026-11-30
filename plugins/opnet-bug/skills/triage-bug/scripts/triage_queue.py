#!/usr/bin/env python3
"""
List the bugs waiting for AI triage and decide what to do with each.

Runs the team filter (see team.json) and, for every match, looks for the bot's
own earlier triage comment:

  analyze       no triage comment yet, or a 'waiting' one whose bug has gained
                new human input since
  repair-label  a 'complete' triage comment exists but the label is missing
                (an earlier run stopped between the comment and the label)
  skip-waiting  the bot asked for data and nothing has changed since

Usage:
    python3 triage_queue.py [--config team.json] [--issue OCPBUGS-1] --out inventory.json

Only issue keys and actions are printed; the inventory file holds nothing more.
"""

import argparse
import json
import sys

import common


def decide(found, current_fingerprint):
    if found is None:
        return "analyze"
    state, old_fingerprint, _ = found
    if state == "complete":
        return "repair-label"
    return "skip-waiting" if old_fingerprint == current_fingerprint else "analyze"


def build_inventory(jira, config, issue_key=None):
    jql = common.build_jql(config, issue_key) + " ORDER BY priority DESC, created ASC"
    issues = jira.search(jql, common.FINGERPRINT_FIELDS)
    bot = jira.account_id()
    inventory = []
    for issue in issues:
        comments = jira.comments(issue["key"])
        current = common.fingerprint(issue["fields"], comments, bot)
        action = decide(common.bot_marker(comments, bot), current)
        inventory.append({"key": issue["key"], "action": action, "fingerprint": current})
    return inventory


def filter_clauses(config):
    """(name, JQL) for each part of the queue filter, to tell which one excludes an issue."""
    clauses = [(c.strip(), c.strip()) for c in config["base_jql"].split(" AND ")
               if c.strip() and not c.strip().lower().startswith("project")]
    components = ", ".join(common._quote(c["name"]) for c in config["components"])
    clauses.append(("component in team components", "component in (%s)" % components))
    label = common._quote(config["done_label"])
    clauses.append(("not labelled %s" % config["done_label"], "labels is EMPTY OR labels != %s" % label))
    return clauses


def explain_missing(jira, config, key):
    """Why a requested issue is not in the queue; prints no issue content."""
    try:
        jira.request("GET", "/rest/api/3/issue/%s?fields=status" % key)
    except common.TriageError as e:
        return "%s is not visible to the triage account (%s); check its issue security level access" % (key, e)
    types = config.get("issue_types") or ["Bug"]
    if jira.search("key = %s AND issuetype in (%s)" % (key, ", ".join(common._quote(t) for t in types)),
                   ["status"], limit=1):
        failing = [name for name, clause in filter_clauses(config)
                   if not jira.search("key = %s AND (%s)" % (key, clause), ["status"], limit=1)]
        return "%s is visible but is excluded by: %s" % (key, "; ".join(failing) or "the combined filter")
    return "%s is visible but its type is not one of: %s" % (key, ", ".join(types))


def main(argv=None):
    parser = argparse.ArgumentParser(description="List bugs waiting for AI triage")
    parser.add_argument("--config")
    parser.add_argument("--issue", help="Only consider this issue (it must still match the team filter)")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    if args.issue and not common.ISSUE_KEY_RE.match(args.issue):
        print("Error: not an issue key: %s" % args.issue, file=sys.stderr)
        return 2
    try:
        config = common.load_config(args.config)
        jira = common.Jira()
        inventory = build_inventory(jira, config, args.issue)
        if args.issue and not inventory:
            print("Error: %s" % explain_missing(jira, config, args.issue), file=sys.stderr)
            return 1
    except common.TriageError as e:
        print("Error: %s" % e, file=sys.stderr)
        return 1
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(inventory, f, indent=2)
    print("%d bug(s) match the filter." % len(inventory))
    for entry in inventory:
        print("%s\t%s" % (entry["key"], entry["action"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
