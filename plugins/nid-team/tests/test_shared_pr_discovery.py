"""Exercise dashboard discovery without contacting GitHub or Jira."""

import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse


PLUGIN = Path(__file__).resolve().parents[1]
SCRIPT = PLUGIN / "scripts/pr-dashboard/sync-dashboard.sh"

FAKE_CLI = r'''
import datetime
import json
import os
from pathlib import Path
import re
import sys

args = sys.argv[1:]
store = Path(os.environ["NID_TEST_STATE"])
data = json.loads(store.read_text())

def value(flag):
    return args[args.index(flag) + 1]

def save():
    store.write_text(json.dumps(data))

if Path(sys.argv[0]).name == "acli":
    print(json.dumps({"key": "OCPBUGS-86709", "fields": {}})
          if "view" in args else "key")
elif args[:2] == ["auth", "status"]:
    if data.get("forbid_gh_auth_status"):
        raise SystemExit("gh auth status fails for GitHub App installation tokens")
elif args[:2] == ["api", "/rate_limit"]:
    print(json.dumps({"resources": {"graphql": {"remaining": 5000}}}))
elif args[:2] == ["api", "graphql"]:
    if "--input" in args:
        request = json.load(sys.stdin)
        if "DashboardOrder" not in request["query"]:
            raise SystemExit("Unexpected ordering mutation")
        data["ordering_project"] = request["variables"]["project"]
        save()
        print(json.dumps({"data": {"node": {"items": {
            "nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}))
    else:
        print("{}")
elif args[:2] == ["project", "item-list"]:
    print(json.dumps({"items": data["items"]}))
elif args[:2] == ["project", "item-add"]:
    url = value("--url")
    pr = next(pr for pr in data["prs"] if pr["url"] == url)
    item = {"id": "ITEM_" + str(len(data["items"])),
            "content": {"type": "PullRequest", "repository": pr["repo"],
                        "number": pr["number"],
                        "title": pr.get("title", "Component change"),
                        "url": url}, "edits": {}}
    data["items"].append(item)
    data["added"].append(url)
    save()
    print(item["id"])
elif args[:2] == ["project", "item-edit"]:
    item = next(item for item in data["items"] if item["id"] == value("--id"))
    item["edits"][value("--field-id")] = value(
        "--text" if "--text" in args else "--single-select-option-id")
    save()
elif args[:2] == ["pr", "list"]:
    repo = value("--repo") if "--repo" in args else value("-R")
    query = value("--search")
    cutoff = re.search(r"merged:>=(\d{4}-\d{2}-\d{2})", query)
    for pr in data["prs"]:
        if pr["repo"] != repo:
            continue
        title = pr.get("title", "Component change")
        if "in:title" in query:
            if "OCPBUGS- in:title" in query:
                if "OCPBUGS-" not in title or pr["state"] != "OPEN":
                    continue
            else:
                key_match = re.search(r'"([^"]+)"\s+in:title', query)
                if not key_match or key_match[1] not in title or pr["state"] != "OPEN":
                    continue
        else:
            if not any(f"{role}:{user}" in query for role, user in pr["roles"]):
                continue
            if pr["state"] == "MERGED":
                if value("--state") != "all" or not cutoff or pr["merged"] < cutoff[1]:
                    continue
            elif pr["state"] != "OPEN":
                continue
        if "title" in value("--json"):
            print(pr["url"] + "|" + title)
        else:
            print(pr["url"] + "|" + pr["state"])
elif args[:2] == ["pr", "view"]:
    pr = next(pr for pr in data["prs"]
              if pr["repo"] == value("-R") and str(pr["number"]) == args[2])
    print(pr["author"])
else:
    data.setdefault("unhandled", []).append(args)
    save()
    raise SystemExit("Unexpected command: " + repr(args))
'''


class SharedPRDiscoveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="nid-dashboard-test-")
        cls.root = Path(cls.temp.name)
        cls.addClassCleanup(cls.temp.cleanup)
        cls.constants = dict(re.findall(
            r'^([A-Z_]+)="([^"\n]+)"$',
            (PLUGIN / "scripts/pr-dashboard/config.sh").read_text(), re.MULTILINE))
        today = datetime.datetime.now(datetime.timezone.utc).date()
        recent = str(today - datetime.timedelta(days=1))
        old = str(today - datetime.timedelta(days=30))

        def pr(repo, number, state="OPEN", roles=(), merged=recent, author="external-author"):
            return {"repo": repo, "number": number, "state": state,
                    "url": f"https://github.com/{repo}/pull/{number}",
                    "roles": roles, "merged": merged, "author": author}

        bgp = "openshift/bgp-cloud-connector"
        release = "openshift/release"
        prs = [
            pr(bgp, 187, "MERGED", [("assignee", "aswinsuryan"),
                                    ("reviewed-by", "pedjak")]),
            pr(release, 87291, "MERGED", [("assignee", "aswinsuryan")]),
            pr(bgp, 125, roles=[("author", "aswinsuryan")], author="aswinsuryan"),
            pr(bgp, 126, roles=[("author", "aswinsuryan")], author="aswinsuryan"),
            pr(release, 99901, roles=[("reviewed-by", "grzpiotrowski")]),
            pr(bgp, 99902, roles=[("author", "external-author")]),
            pr(bgp, 99903, "MERGED", [("assignee", "aswinsuryan")], merged=old),
            pr(bgp, 99904, "CLOSED", [("assignee", "aswinsuryan")]),
            pr(bgp, 99905, roles=[("review-requested", "aswinsuryan")]),
            pr(bgp, 99906, roles=[("assignee", "aswinsuryan")], merged=old),
            pr(release, 84226, roles=[("review-requested", "pedjak")]),
            pr("openshift/enhancements", 2153, "MERGED", [("review-requested", "Miciah")]),
            pr("openshift/api", 99907, roles=[("reviewed-by", "Miciah")]),
            pr(bgp, 99908, "MERGED", [("review-requested", "aswinsuryan")]),
        ]
        existing = {"id": "EXISTING", "edits": {}, "content": {
            "type": "PullRequest", "repository": bgp, "number": 125,
            "title": "Existing team PR", "url": prs[2]["url"]}}
        state = cls.root / "state.json"
        state.write_text(json.dumps({"prs": prs, "items": [existing], "added": []}))
        bin_dir = cls.root / "bin"
        bin_dir.mkdir()
        for name in ("gh", "acli"):
            path = bin_dir / name
            path.write_text(f"#!{sys.executable}\n" + FAKE_CLI)
            path.chmod(0o755)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("JIRA_") and k not in ("GH_TOKEN", "GITHUB_TOKEN")}
        env.update(PATH=str(bin_dir) + os.pathsep + os.environ["PATH"],
                   NID_TEST_STATE=str(state))
        cls.result = subprocess.run(
            [os.environ.get("NID_TEST_BASH", "/bin/bash"), str(SCRIPT)],
            cwd=cls.root, env=env, text=True, capture_output=True, timeout=90)
        if cls.result.returncode:
            raise AssertionError(cls.result.stdout + cls.result.stderr)
        cls.state = json.loads(state.read_text())
        if cls.state.get("unhandled"):
            raise AssertionError(cls.state["unhandled"])

    def test_discovers_external_authors_assigned_to_the_team(self):
        self.assertIn("https://github.com/openshift/bgp-cloud-connector/pull/187",
                      self.state["added"])
        self.assertIn("https://github.com/openshift/release/pull/87291",
                      self.state["added"])

    def test_sync_runs_ordering_for_the_configured_project(self):
        self.assertEqual(self.state["ordering_project"], self.constants["PROJECT_ID"])

    def test_preserves_authors_and_finds_actual_reviewers(self):
        for repo, number in (("bgp-cloud-connector", 126), ("release", 99901),
                             ("bgp-cloud-connector", 99906)):
            with self.subTest(number=number):
                self.assertIn(f"https://github.com/openshift/{repo}/pull/{number}",
                              self.state["added"])

    def test_excludes_unrelated_closed_and_old_merged_prs(self):
        for number in (99902, 99903, 99904):
            self.assertNotIn(f"https://github.com/openshift/bgp-cloud-connector/pull/{number}",
                             self.state["added"])

    def test_existing_items_and_multiple_team_members_do_not_duplicate_prs(self):
        self.assertNotIn("https://github.com/openshift/bgp-cloud-connector/pull/125",
                         self.state["added"])
        self.assertEqual(len(self.state["added"]), len(set(self.state["added"])))

    def test_recently_merged_prs_are_done_and_authors_remain_external(self):
        for item in self.state["items"]:
            if item["content"]["number"] in (187, 87291):
                with self.subTest(number=item["content"]["number"]):
                    edits = item["edits"]
                    self.assertEqual(edits[self.constants["FIELD_STATUS"]],
                                     self.constants["STATUS_DONE"])
                    self.assertEqual(edits[self.constants["FIELD_AUTHOR_TYPE"]],
                                     self.constants["AUTHOR_TYPE_EXTERNAL"])

    def test_bgp_repo_gets_its_dedicated_area(self):
        item = next(item for item in self.state["items"]
                    if item["content"]["number"] == 187)
        self.assertEqual(item["edits"][self.constants["FIELD_AREA"]],
                         self.constants["AREA_BGP"])

    def test_review_requests_never_qualify_open_or_merged_prs(self):
        for repo, number in (("release", 84226), ("enhancements", 2153),
                             ("bgp-cloud-connector", 99905), ("bgp-cloud-connector", 99908)):
            with self.subTest(repo=repo, number=number):
                self.assertNotIn(f"https://github.com/openshift/{repo}/pull/{number}",
                                 self.state["added"])

    def test_actual_reviews_qualify_without_component_evidence(self):
        self.assertIn("https://github.com/openshift/api/pull/99907", self.state["added"])


class HeadlessOAuthDashboardTest(unittest.TestCase):
    """Exercise headless OAuth 2.0 Jira REST + GitHub App token execution without acli."""

    CLOUD_ID = "2b9e35e3-6bd3-4cec-b838-f4249ee02432"

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="nid-headless-test-")
        cls.root = Path(cls.temp.name)
        cls.addClassCleanup(cls.temp.cleanup)
        cls.constants = dict(re.findall(
            r'^([A-Z_]+)="([^"\n]+)"$',
            (PLUGIN / "scripts/pr-dashboard/config.sh").read_text(), re.MULTILINE))

        cls.oauth_calls = 0
        cls.issues = {
            "OCPBUGS-86709": {"key": "OCPBUGS-86709", "fields": {"labels": []}},
            "OCPBUGS-70002": {
                "key": "OCPBUGS-70002",
                "fields": {
                    "labels": ["ocp-sustaining"],
                    "priority": {"name": "Normal"},
                    "issuetype": {"name": "Bug"},
                    "parent": None,
                    "customfield_10847": {"value": "Approved"},
                },
            },
            "NE-4001": {
                "key": "NE-4001",
                "fields": {
                    "labels": [],
                    "priority": {"name": "Undefined"},
                    "issuetype": {"name": "Story"},
                    "parent": {"key": "NE-4000"},
                    "customfield_10847": None,
                },
            },
            "NE-4000": {
                "key": "NE-4000",
                "fields": {
                    "labels": [],
                    "priority": {"name": "Major"},
                    "issuetype": {"name": "Feature"},
                    "parent": None,
                },
            },
        }

        class JiraStubHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _send(self, code, payload):
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                if self.path == "/oauth/token":
                    length = int(self.headers.get("Content-Length", "0"))
                    form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
                    if (form.get("grant_type") == ["client_credentials"]
                            and form.get("client_id") == ["cid-123"]
                            and form.get("client_secret") == ["csec-456"]):
                        cls.oauth_calls += 1
                        self._send(200, {"access_token": "tok-ok", "expires_in": 3600})
                    else:
                        self._send(401, {"error": "invalid_client"})
                    return
                self._send(404, {})

            def do_GET(self):
                auth = self.headers.get("Authorization", "")
                expected_basic = "Basic " + json.loads(
                    json.dumps(__import__("base64").b64encode(b"bot@example.com:scoped-tok").decode("ascii"))
                )
                if auth not in ("Bearer tok-ok", expected_basic):
                    self._send(401, {})
                    return
                parsed = urllib.parse.urlparse(self.path)
                prefix = f"/{cls.CLOUD_ID}/rest/api/3/"
                if not parsed.path.startswith(prefix):
                    self._send(404, {})
                    return
                rel = parsed.path[len(prefix):]
                if rel.startswith("issue/"):
                    key = rel.split("/", 1)[1]
                    if key in cls.issues:
                        self._send(200, cls.issues[key])
                    else:
                        self._send(404, {})
                elif rel == "search/jql":
                    qs = urllib.parse.parse_qs(parsed.query)
                    jql = qs.get("jql", [""])[0]
                    page_tok = qs.get("nextPageToken", [""])[0]
                    if jql == "filter = 23465":
                        if not page_tok:
                            # Exercise empty mid-stream page handling before final page
                            self._send(200, {
                                "issues": [],
                                "nextPageToken": "page2",
                                "isLast": False,
                            })
                        elif page_tok == "page2":
                            self._send(200, {
                                "issues": [{"key": "OCPBUGS-70001"}, {"key": "OCPBUGS-70002"}],
                                "isLast": True,
                            })
                        else:
                            self._send(400, {})
                    elif "project = OSDOCS" in jql:
                        self._send(200, {"issues": [{"key": "OSDOCS-901"}], "isLast": True})
                    else:
                        self._send(200, {"issues": [], "isLast": True})
                else:
                    self._send(404, {})

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), JiraStubHandler)
        cls.addClassCleanup(cls.server.server_close)
        thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(cls.server.shutdown)
        port = cls.server.server_port
        cls.base_http = f"http://127.0.0.1:{port}"

        prs = [
            {
                "repo": "openshift/origin",
                "number": 5001,
                "state": "OPEN",
                "title": "OCPBUGS-70002: Fix ingress regression",
                "url": "https://github.com/openshift/origin/pull/5001",
                "roles": [],
                "merged": "",
                "author": "sustaining-contributor",
            },
            {
                "repo": "openshift/openshift-docs",
                "number": 6001,
                "state": "OPEN",
                "title": "OSDOCS-901: Document gateway TLS option",
                "url": "https://github.com/openshift/openshift-docs/pull/6001",
                "roles": [],
                "merged": "",
                "author": "docs-writer",
            },
            {
                "repo": "openshift/cluster-ingress-operator",
                "number": 7001,
                "state": "OPEN",
                "title": "NE-4001: Add feature controller",
                "url": "https://github.com/openshift/cluster-ingress-operator/pull/7001",
                "roles": [],
                "merged": "",
                "author": "bentito",
            },
        ]
        existing = {
            "id": "ITEM_NE",
            "edits": {},
            "content": {
                "type": "PullRequest",
                "repository": "openshift/cluster-ingress-operator",
                "number": 7001,
                "title": "NE-4001: Add feature controller",
                "url": prs[2]["url"],
            },
        }
        state = cls.root / "state.json"
        state.write_text(json.dumps({
            "prs": prs,
            "items": [existing],
            "added": [],
            "forbid_gh_auth_status": True,
        }))

        bin_dir = cls.root / "bin"
        bin_dir.mkdir()
        gh_path = bin_dir / "gh"
        gh_path.write_text(f"#!{sys.executable}\n" + FAKE_CLI)
        gh_path.chmod(0o755)
        # Poison acli so any accidental invocation in headless mode fails loudly
        acli_poison = bin_dir / "acli"
        acli_poison.write_text("#!/bin/sh\necho 'acli must not run in headless mode' >&2\nexit 99\n")
        acli_poison.chmod(0o755)

        cls.env = {k: v for k, v in os.environ.items()
                   if not k.startswith("JIRA_") and k not in ("GH_TOKEN", "GITHUB_TOKEN")}
        cls.env.update(
            PATH=str(bin_dir) + os.pathsep + os.environ["PATH"],
            NID_TEST_STATE=str(state),
            GH_TOKEN="ghs_simulated_app_installation_token",
            JIRA_CLIENT_ID="cid-123",
            JIRA_CLIENT_SECRET="csec-456",
            JIRA_CLOUD_ID=cls.CLOUD_ID,
            NID_JIRA_OAUTH_TOKEN_URL=f"{cls.base_http}/oauth/token",
            NID_JIRA_OAUTH_GATEWAY_URL=cls.base_http,
        )
        cls.result = subprocess.run(
            [os.environ.get("NID_TEST_BASH", "/bin/bash"), str(SCRIPT)],
            cwd=cls.root, env=cls.env, text=True, capture_output=True, timeout=90)
        if cls.result.returncode:
            raise AssertionError(cls.result.stdout + cls.result.stderr)
        cls.state = json.loads(state.read_text())

    def test_discovers_paginated_bug_and_docs_prs_without_acli(self):
        self.assertIn("https://github.com/openshift/origin/pull/5001", self.state["added"])
        self.assertIn("https://github.com/openshift/openshift-docs/pull/6001", self.state["added"])

    def test_classifies_sustaining_blocker_and_ne_feature_priority(self):
        bug_item = next(i for i in self.state["items"] if i["content"]["number"] == 5001)
        self.assertEqual(bug_item["edits"][self.constants["FIELD_AUTHOR_TYPE"]],
                         self.constants["AUTHOR_TYPE_SUSTAINING"])
        self.assertEqual(bug_item["edits"][self.constants["FIELD_JIRA_PRIORITY"]],
                         self.constants["JIRA_PRIORITY_URGENT"])

        ne_item = next(i for i in self.state["items"] if i["content"]["number"] == 7001)
        self.assertEqual(ne_item["edits"][self.constants["FIELD_JIRA_PRIORITY"]],
                         self.constants["JIRA_PRIORITY_HIGH"])

    def test_reuses_cached_oauth_token_across_sync(self):
        self.assertEqual(self.oauth_calls, 1)

    def test_incomplete_oauth_env_fails_preflight_without_acli_fallback(self):
        bad_env = dict(self.env)
        bad_env.pop("JIRA_CLIENT_SECRET", None)
        res = subprocess.run(
            [os.environ.get("NID_TEST_BASH", "/bin/bash"), str(SCRIPT)],
            cwd=self.root, env=bad_env, text=True, capture_output=True, timeout=30)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("JIRA_CLIENT_SECRET", res.stderr)

    def test_scoped_api_token_uses_atlassian_gateway_when_cloud_id_set(self):
        helper = PLUGIN / "scripts/pr-dashboard/jira_helper.py"
        scoped_env = {k: v for k, v in self.env.items()
                      if k not in ("JIRA_CLIENT_ID", "JIRA_CLIENT_SECRET")}
        scoped_env.update(
            JIRA_USERNAME="bot@example.com",
            JIRA_API_TOKEN="scoped-tok",
            JIRA_CLOUD_ID=self.CLOUD_ID,
        )
        res = subprocess.run(
            [sys.executable, str(helper), "preflight"],
            cwd=self.root, env=scoped_env, text=True, capture_output=True, timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
