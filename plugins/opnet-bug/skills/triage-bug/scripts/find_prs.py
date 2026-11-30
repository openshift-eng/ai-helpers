#!/usr/bin/env python3
"""
Search a public GitHub repository for pull requests that mention the given terms,
without credentials (GitHub's unauthenticated search API; GH_TOKEN is used if set).

Pass code terms only: function, file or package names, flags, error strings from
the code. Never pass bug content; the query goes to an external service.

Usage:
    python3 find_prs.py --repo openshift/kube-vip grpc
    python3 find_prs.py --repo openshift/machine-config-operator --state all addr-gen-mode

Prints one line per pull request: number, state, base branch ("?" if it could
not be read from the pull request page), last update, title, URL.
Exit codes: 0 done (also when nothing matched), 1 the search failed (rate limit, network).
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
TERM_RE = re.compile(r"^[A-Za-z0-9_./:=+-]{2,100}$")
TIMEOUT = 30


def _get(url):
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "opnet-bug-triage")
    if os.environ.get("GH_TOKEN"):
        req.add_header("Authorization", "Bearer " + os.environ["GH_TOKEN"])
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def search(repo, terms, state="open", limit=20, retries=2):
    query = "repo:%s is:pr %s" % (repo, " ".join(terms))
    if state != "all":
        query += " is:" + state
    url = "%s/search/issues?%s" % (API, urllib.parse.urlencode(
        {"q": query, "sort": "updated", "order": "desc", "per_page": limit}))
    for attempt in range(retries + 1):
        try:
            return _get(url).get("items", [])
        except urllib.error.HTTPError as e:
            # Unauthenticated search allows 10 requests a minute.
            if e.code in (403, 429) and attempt < retries:
                time.sleep(30)
                continue
            raise


BASE_RE = re.compile(r'"baseBranch":"([^"]{1,200})"')


def base_branch(repo, number):
    """Base branch of a PR from its public web page, which is not under the API rate limit."""
    req = urllib.request.Request("https://github.com/%s/pull/%d" % (repo, number))
    req.add_header("User-Agent", "opnet-bug-triage")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            match = BASE_RE.search(resp.read().decode("utf-8", "replace"))
    except urllib.error.URLError:
        return "?"
    return match.group(1) if match else "?"


def main(argv=None):
    parser = argparse.ArgumentParser(description="Search a public GitHub repository for pull requests")
    parser.add_argument("--repo", required=True, help="org/repo")
    parser.add_argument("--state", choices=("open", "closed", "all"), default="open")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("terms", nargs="+", help="code terms, not bug content")
    args = parser.parse_args(argv)
    if not REPO_RE.match(args.repo):
        print("Error: --repo must be org/repo", file=sys.stderr)
        return 2
    bad = [t for t in args.terms if not TERM_RE.match(t)]
    if bad:
        print("Error: terms must be code identifiers (letters, digits, _./:=+-): %s" % " ".join(bad),
              file=sys.stderr)
        return 2
    try:
        items = search(args.repo, args.terms, args.state, max(1, min(args.limit, 100)))
    except (urllib.error.URLError, ValueError) as e:
        print("Error: GitHub search failed: %s" % e, file=sys.stderr)
        return 1
    for pr in items:
        state = "merged" if (pr.get("pull_request") or {}).get("merged_at") else pr["state"]
        print("#%d\t%s\t%s\t%s\t%s\t%s" % (pr["number"], state, base_branch(args.repo, pr["number"]),
                                           pr["updated_at"][:10], pr["title"], pr["html_url"]))
    if not items:
        print("no pull requests matched")
    return 0


if __name__ == "__main__":
    sys.exit(main())
