#!/usr/bin/env python3
"""
List who could own a fix for the given paths of a repository checkout.

Candidates are the approvers and reviewers in the OWNERS files that apply to
the paths (nearest first, aliases from OWNERS_ALIASES expanded). Recent commit
authors on those paths are listed next to them as evidence of who is active;
git author names are not GitHub logins, so matching the two is left to the reader.

Usage:
    python3 suggest_owners.py --repo ./machine-config-operator templates/common/on-prem [more paths]
"""

import argparse
import collections
import json
import os
import re
import subprocess
import sys


def parse_owners(text, nested=False):
    """{'approvers': [...], 'reviewers': [...]} from an OWNERS file.

    Only top-level keys are read, so lists under filters or other nested blocks
    are ignored; nested=True also reads indented keys (OWNERS_ALIASES).
    """
    result, key = collections.defaultdict(list), None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if line.lstrip().startswith("- "):
            if key:
                result[key].append(line.lstrip()[2:].strip().strip("'\""))
        elif line.rstrip().endswith(":"):
            key = line.strip()[:-1] if nested or not line[:1].isspace() else None
        elif key == "options" and re.match(r"^\s+no_parent_owners:\s*true\s*$", line, re.IGNORECASE):
            result["no_parent_owners"] = True
        else:
            key = None
    return result


def load_aliases(repo):
    path = os.path.join(repo, "OWNERS_ALIASES")
    if not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as f:
        parsed = parse_owners(f.read(), nested=True)
    parsed.pop("aliases", None)
    # Alias names are case-insensitive.
    return {name.lower(): members for name, members in parsed.items()}


def owners_for(repo, path, aliases):
    """[(owners_file, login)] for a path, nearest OWNERS first, up to the repository root."""
    found = []
    current = os.path.abspath(os.path.join(repo, path))
    if not os.path.isdir(current):
        current = os.path.dirname(current)
    root = os.path.abspath(repo)
    while os.path.commonpath([root, current]) == root:
        owners = os.path.join(current, "OWNERS")
        if os.path.isfile(owners):
            with open(owners, encoding="utf-8") as f:
                parsed = parse_owners(f.read())
            for name in parsed.get("approvers", []) + parsed.get("reviewers", []):
                for login in aliases.get(name.lower(), [name]):
                    found.append((os.path.relpath(owners, root), login))
            if parsed.get("no_parent_owners") is True:
                break
        if current == root:
            break
        current = os.path.dirname(current)
    return found


def recent_authors(repo, paths, since):
    out = subprocess.run(
        ["git", "-C", repo, "log", "--no-merges", "--since=" + since, "--format=%an%x09%as", "--"] + list(paths),
        check=True, capture_output=True, text=True).stdout
    stats = {}
    for line in out.splitlines():
        name, date = line.split("\t")
        entry = stats.setdefault(name, {"name": name, "commits": 0, "last": date})
        entry["commits"] += 1
        entry["last"] = max(entry["last"], date)
    return sorted(stats.values(), key=lambda e: (-e["commits"], e["name"]))[:10]


def suggest(repo, paths, since="18 months ago"):
    aliases = load_aliases(repo)
    candidates, seen = [], set()
    for path in paths:
        for owners_file, login in owners_for(repo, path, aliases):
            if login.lower() not in seen:
                seen.add(login.lower())
                candidates.append({"github": login, "owners_file": owners_file})
    return {"candidates": candidates, "recent_authors": recent_authors(repo, paths, since)}


def main(argv=None):
    parser = argparse.ArgumentParser(description="List possible owners for paths in a repository")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--since", default="18 months ago")
    parser.add_argument("paths", nargs="+")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(suggest(args.repo, args.paths, args.since), indent=2))
    except (OSError, subprocess.CalledProcessError) as e:
        print("Error: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
