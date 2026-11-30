import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import common
import fetch_bug
import find_prs
import md_adf
import publish
import suggest_owners
import triage_queue

BOT = "bot-account"
GROUP = "Red Hat Employee"
CONFIG = {
    "base_jql": "Project = OCPBUGS AND Status = NEW",
    "done_label": "opnet-ai-triaged",
    "visibility_group": GROUP,
    "components": [{"name": "Networking / On-Prem DNS"}, {"name": 'Odd "name"'}],
    "people": {"known": {"jira_account_id": "acc-1"}},
}
FP = "0123456789abcdef"
VIS = {"type": "group", "value": GROUP}


def adf(text):
    return {"type": "doc", "version": 1, "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": text}]}]}


def comment(cid, author, text, visibility=None):
    c = {"id": cid, "author": {"accountId": author}, "body": adf(text), "updated": "t" + cid}
    if visibility:
        c["visibility"] = visibility
    return c


class FakeJira:
    """Records writes; serves one issue with its comments."""

    def __init__(self, comments=(), eligible=True, keep_visibility=True):
        self.stored = list(comments)
        self.eligible = eligible
        self.keep_visibility = keep_visibility
        self.calls = []

    def account_id(self):
        return BOT

    def search(self, jql, fields, limit=None):
        self.calls.append(("SEARCH", jql))
        return [{"key": "OCPBUGS-1", "fields": {"description": adf("d"), "attachment": []}}] if self.eligible else []

    def comments(self, key):
        return list(self.stored)

    def request(self, method, path, body=None, raw=False):
        self.calls.append((method, path, body))
        if method == "POST":
            new = {"id": "99", "author": {"accountId": BOT}, "body": body["body"]}
            if self.keep_visibility:
                new["visibility"] = body["visibility"]
            self.stored.append(new)
            return {"id": "99"}
        if method == "GET" and "/comment/" in path:
            cid = path.rsplit("/", 1)[1]
            return next(c for c in self.stored if c["id"] == cid)
        if method == "DELETE":
            cid = path.rsplit("/", 1)[1]
            self.stored = [c for c in self.stored if c["id"] != cid]
        return None

    def writes(self):
        return [c[0] for c in self.calls if c[0] in ("POST", "PUT", "DELETE")]


class TransportErrorTests(unittest.TestCase):
    def test_read_failures_become_triage_errors(self):
        import http.client
        from unittest import mock

        class Auth:
            def url(self, path):
                return "https://jira.example" + path

            def authorization(self):
                return "Bearer x"
        jira = common.Jira(Auth())
        for exc in (TimeoutError("t"), http.client.IncompleteRead(b"")):
            with mock.patch("urllib.request.urlopen", side_effect=exc):
                with self.assertRaises(common.TriageError):
                    jira.request("GET", "/rest/api/3/issue/OCPBUGS-1/comment/1")

    def test_failed_read_back_still_deletes(self):
        class Flaky(FakeJira):
            def request(self, method, path, body=None, raw=False):
                if method == "GET" and "/comment/" in path:
                    self.calls.append((method, path, body))
                    raise common.TriageError("Jira GET failed: TimeoutError")
                return super().request(method, path, body, raw)
        jira = Flaky()
        with self.assertRaises(publish.VisibilityError):
            publish.publish(jira, CONFIG, "OCPBUGS-1", "complete", "x", [], FP)
        self.assertEqual(jira.writes(), ["POST", "DELETE"])


class ErrorDetailTests(unittest.TestCase):
    def test_write_error_shows_jira_messages(self):
        import io
        import urllib.error
        body = b'{"errorMessages": ["bad"], "errors": {"commentLevel": "not a member"}}'
        err = urllib.error.HTTPError("u", 400, "Bad Request", {}, io.BytesIO(body))
        self.assertEqual(common._write_error_detail(err), " (bad; commentLevel: not a member)")


class ConfigTests(unittest.TestCase):
    def load(self, **overrides):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "team.json")
            config = {k: v for k, v in dict(CONFIG, **overrides).items() if v is not None}
            with open(path, "w") as f:
                json.dump(config, f)
            return common.load_config(path)

    def test_visibility_defaults_to_restricted_and_is_validated(self):
        self.assertTrue(common.is_restricted(self.load()))
        self.assertFalse(common.is_restricted(self.load(comment_visibility="public", visibility_group=None)))
        for bad in ({"comment_visibility": "everyone"}, {"visibility_group": None}):
            with self.assertRaises(common.TriageError):
                self.load(**bad)


class JqlTests(unittest.TestCase):
    def test_filter_is_narrowed_to_components_and_unfinished_bugs(self):
        jql = common.build_jql(CONFIG)
        self.assertTrue(jql.startswith('(Project = OCPBUGS AND Status = NEW) AND issuetype in ("Bug")'))
        self.assertIn('issuetype in ("Bug", "Vulnerability")', common.build_jql(dict(CONFIG, issue_types=["Bug", "Vulnerability"])))
        self.assertIn('component in ("Networking / On-Prem DNS", "Odd \\"name\\"")', jql)
        self.assertIn('(labels is EMPTY OR labels != "opnet-ai-triaged")', jql)

    def test_single_issue_check(self):
        self.assertTrue(common.build_jql(CONFIG, "OCPBUGS-1").startswith("key = OCPBUGS-1 AND ("))

    def test_shipped_config_loads(self):
        config = common.load_config()
        self.assertEqual(config["done_label"], "opnet-ai-triaged")
        self.assertFalse(common.is_restricted(config))
        self.assertEqual(len(config["components"]), 7)


class MarkerTests(unittest.TestCase):
    def test_latest_bot_marker_wins_and_humans_cannot_forge_it(self):
        comments = [
            comment("1", BOT, common.marker("waiting", FP)),
            comment("2", "human", common.marker("complete", FP)),
        ]
        self.assertEqual(common.bot_marker(comments, BOT), ("waiting", FP, "1"))
        self.assertIsNone(common.bot_marker(comments[1:], BOT))

    def test_footer_marker_wins_over_one_quoted_in_the_analysis(self):
        quoted = comment("1", BOT, common.marker("complete", FP) + " ... " + common.marker("waiting", FP))
        self.assertEqual(common.bot_marker([quoted], BOT), ("waiting", FP, "1"))

    def test_fingerprint_ignores_bot_comments_and_tracks_human_input(self):
        fields = {"description": adf("d"), "attachment": [{"id": "7"}]}
        base = common.fingerprint(fields, [comment("1", "human", "x")], BOT)
        self.assertEqual(base, common.fingerprint(
            fields, [comment("1", "human", "x"), comment("2", BOT, "y")], BOT))
        self.assertNotEqual(base, common.fingerprint(
            fields, [comment("1", "human", "x"), comment("3", "human", "new")], BOT))
        self.assertNotEqual(base, common.fingerprint(
            dict(fields, attachment=[{"id": "7"}, {"id": "8"}]), [comment("1", "human", "x")], BOT))
        self.assertNotEqual(base, common.fingerprint(
            dict(fields, environment=adf("bare metal, 4.18")), [comment("1", "human", "x")], BOT))


class QueueTests(unittest.TestCase):
    def test_decide(self):
        self.assertEqual(triage_queue.decide(None, FP), "analyze")
        self.assertEqual(triage_queue.decide(("complete", FP, "1"), FP), "repair-label")
        self.assertEqual(triage_queue.decide(("waiting", FP, "1"), FP), "skip-waiting")
        self.assertEqual(triage_queue.decide(("waiting", "f" * 16, "1"), FP), "analyze")

    def test_every_matching_bug_is_queued(self):
        class Two(FakeJira):
            def search(self, jql, fields, limit=None):
                return [{"key": "OCPBUGS-%d" % n, "fields": {}} for n in (1, 2)]
        inventory = triage_queue.build_inventory(Two(), CONFIG)
        self.assertEqual([e["action"] for e in inventory], ["analyze", "analyze"])
        self.assertEqual(set(inventory[0]), {"key", "action", "fingerprint"})

    def test_missing_issue_is_explained(self):
        class Hidden(FakeJira):
            def request(self, method, path, body=None, raw=False):
                raise common.TriageError("Jira GET /rest/api/3/issue/OCPBUGS-1 failed: HTTP 404")
        self.assertIn("not visible", triage_queue.explain_missing(Hidden(), CONFIG, "OCPBUGS-1"))
        self.assertIn("excluded by: the combined filter", triage_queue.explain_missing(FakeJira(), CONFIG, "OCPBUGS-1"))
        names = [n for n, _ in triage_queue.filter_clauses(CONFIG)]
        self.assertEqual(names, ["Status = NEW", "component in team components", "not labelled opnet-ai-triaged"])
        self.assertIn("type is not one of: Bug", triage_queue.explain_missing(FakeJira(eligible=False), CONFIG, "OCPBUGS-1"))

    def test_single_issue_narrows_the_query(self):
        jira = FakeJira()
        triage_queue.build_inventory(jira, CONFIG, issue_key="OCPBUGS-1")
        self.assertTrue(jira.calls[0][1].startswith("key = OCPBUGS-1 AND ("))


class MarkdownTests(unittest.TestCase):
    def test_blocks(self):
        blocks = md_adf.convert(
            "## Root cause\n\nIt is `nil` in **x**, see [doc](https://e.com/a).\ncontinued\n\n"
            "- one\n- two\n  more\n\n1. first\n\n```go\nfunc a() {}\n\n# not a heading\n```\n---\n")
        self.assertEqual([b["type"] for b in blocks],
                         ["heading", "paragraph", "bulletList", "orderedList", "codeBlock", "rule"])
        self.assertEqual(blocks[0]["attrs"]["level"], 2)
        marks = [n.get("marks", [{}])[0].get("type") for n in blocks[1]["content"]]
        self.assertEqual(marks, [None, "code", None, "strong", None, "link", None])
        self.assertEqual(blocks[2]["content"][1]["content"][0]["content"][0]["text"], "two more")
        self.assertEqual(blocks[4]["content"][0]["text"], "func a() {}\n\n# not a heading")
        self.assertEqual(blocks[4]["attrs"]["language"], "go")

    def test_fence_with_trailing_text_does_not_close(self):
        blocks = md_adf.convert("```text\nbefore\n```not-a-close\nafter\n```\n## Root cause\nfinding")
        self.assertEqual([b["type"] for b in blocks], ["codeBlock", "heading", "paragraph"])
        self.assertEqual(blocks[0]["content"][0]["text"], "before\n```not-a-close\nafter")

    def test_fence_with_info_string(self):
        blocks = md_adf.convert("```go title=main.go\nfunc a() {}\n```\n## Suggested owner\nx")
        self.assertEqual([b["type"] for b in blocks], ["codeBlock", "heading", "paragraph"])
        self.assertEqual(blocks[0]["attrs"]["language"], "go")

    def test_empty_code_block_has_no_text_node(self):
        self.assertEqual(md_adf.convert("```\n\n```")[0]["content"], [])

    def test_lists_split_on_marker_kind_and_keep_numbering(self):
        blocks = md_adf.convert("- evidence\n1. collect logs\n2. retry\n\n3. report")
        self.assertEqual([b["type"] for b in blocks], ["bulletList", "orderedList", "orderedList"])
        self.assertEqual(len(blocks[1]["content"]), 2)
        self.assertEqual([b.get("attrs") for b in blocks], [None, {"order": 1}, {"order": 3}])

    def test_non_http_links_stay_text(self):
        block = md_adf.convert("[x](javascript:alert(1))")[0]
        self.assertNotIn("marks", block["content"][0])


class PublishTests(unittest.TestCase):
    def run_publish(self, jira, state="complete", candidates=()):
        return publish.publish(jira, CONFIG, "OCPBUGS-1", state, "## Finding\n\ntext", candidates, FP)

    def test_complete_posts_restricted_comment_then_label(self):
        jira = FakeJira()
        self.assertEqual(self.run_publish(jira, candidates=["known"]), "commented+labelled")
        self.assertEqual(jira.writes(), ["POST", "PUT"])
        post = next(c for c in jira.calls if c[0] == "POST")[2]
        self.assertEqual(post["visibility"], {"type": "group", "value": GROUP})
        self.assertEqual(common.bot_marker(jira.stored, BOT)[:2], ("complete", FP))
        self.assertIn({"type": "mention", "attrs": {"id": "acc-1"}}, post["body"]["content"][1]["content"])
        put = next(c for c in jira.calls if c[0] == "PUT")
        self.assertEqual(put[2], {"update": {"labels": [{"add": "opnet-ai-triaged"}]}})

    def test_visibility_uses_group_id_alone_when_configured(self):
        payload = publish.build_comment(dict(CONFIG, visibility_group_id="gid"), "complete", "x", [], FP)
        self.assertEqual(payload["visibility"], {"type": "group", "identifier": "gid"})
        self.assertTrue(publish.restricted({"visibility": {"type": "group", "identifier": "gid", "value": GROUP}},
                                           dict(CONFIG, visibility_group_id="gid")))

    def test_public_mode_posts_without_visibility_and_skips_the_check(self):
        config = dict(CONFIG, comment_visibility="public")
        jira = FakeJira(keep_visibility=False)
        self.assertEqual(publish.publish(jira, config, "OCPBUGS-1", "complete", "x", [], FP), "commented+labelled")
        self.assertEqual(jira.writes(), ["POST", "PUT"])
        self.assertNotIn("visibility", next(c for c in jira.calls if c[0] == "POST")[2])

    def test_waiting_comments_without_label(self):
        jira = FakeJira()
        self.assertEqual(self.run_publish(jira, state="waiting"), "commented")
        self.assertEqual(jira.writes(), ["POST"])

    def test_unknown_owner_is_named_but_not_mentioned(self):
        jira = FakeJira()
        self.run_publish(jira, candidates=["stranger", "other"])
        body = json.dumps(next(c for c in jira.calls if c[0] == "POST")[2])
        self.assertNotIn('"mention"', body)
        self.assertIn("GitHub stranger (no Jira account on file, not notified)", body)

    def test_ineligible_issue_is_not_written(self):
        jira = FakeJira(eligible=False)
        self.assertEqual(self.run_publish(jira), "skipped-ineligible")
        self.assertEqual(jira.writes(), [])

    def test_rerun_after_crash_only_adds_the_label(self):
        jira = FakeJira([comment("5", BOT, common.marker("complete", FP), VIS)])
        self.assertEqual(self.run_publish(jira), "comment-exists+labelled")
        self.assertEqual(jira.writes(), ["PUT"])

    def test_unrestricted_existing_comment_is_deleted_not_labelled(self):
        for run in (self.run_publish, lambda j: publish.publish(j, CONFIG, "OCPBUGS-1")):
            jira = FakeJira([comment("5", BOT, common.marker("complete", FP))])
            with self.assertRaises(publish.VisibilityError):
                run(jira)
            self.assertEqual(jira.writes(), ["DELETE"])

    def test_unconfirmed_restriction_deletes_and_never_labels(self):
        jira = FakeJira(keep_visibility=False)
        with self.assertRaises(publish.VisibilityError):
            self.run_publish(jira)
        self.assertEqual(jira.writes(), ["POST", "DELETE"])

    def test_repair_label_needs_a_complete_comment(self):
        jira = FakeJira([comment("5", BOT, common.marker("complete", FP), VIS)])
        self.assertEqual(publish.publish(jira, CONFIG, "OCPBUGS-1"), "labelled")
        with self.assertRaises(common.TriageError):
            publish.publish(FakeJira([comment("5", BOT, common.marker("waiting", FP))]), CONFIG, "OCPBUGS-1")

    def test_result_validation(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "result.json")

            def load(result):
                with open(path, "w") as f:
                    json.dump(result, f)
                return publish.load_result(path, "OCPBUGS-1")

            self.assertEqual(load({"issue": "OCPBUGS-1", "state": "waiting"}), ("waiting", []))
            for bad in ({"issue": "OCPBUGS-2", "state": "complete"},
                        {"issue": "OCPBUGS-1", "state": "done"},
                        {"issue": "OCPBUGS-1", "state": "complete", "owner_candidates": ["a b"]}):
                with self.assertRaises(common.TriageError):
                    load(bad)

    def test_structured_analysis_fits_the_jira_limit(self):
        analysis = "\n".join("- `item %d` with **bold** and [a link](https://e.com/%d)" % (n, n) for n in range(2000))
        payload = publish.build_comment(CONFIG, "complete", analysis, [], FP)
        self.assertLessEqual(len(json.dumps(payload["body"])), publish.MAX_BODY_JSON_CHARS)
        self.assertIn("truncated", json.dumps(payload))

    def test_long_analysis_is_truncated(self):
        payload = publish.build_comment(CONFIG, "complete", "x" * 40000, [], FP)
        self.assertLess(len(json.dumps(payload)), 32000)
        self.assertIn("truncated", json.dumps(payload))


class FetchTests(unittest.TestCase):
    def test_render_and_filenames(self):
        issue = {"key": "OCPBUGS-1", "fields": {
            "summary": "keepalived VIP flaps", "description": adf("it flaps"),
            "components": [{"name": "Networking / On-Prem Load Balancer"}], "status": {"name": "New"},
            "issuelinks": [{"type": {"outward": "blocks"}, "outwardIssue": {
                "key": "OCPBUGS-2", "fields": {"summary": "other", "status": {"name": "POST"}}}}]}}
        text = fetch_bug.render_issue(issue, [comment("1", "human", "hello", {"type": "group", "value": GROUP})])
        self.assertIn("# OCPBUGS-1: keepalived VIP flaps", text)
        self.assertIn("- blocks OCPBUGS-2 (POST): other", text)
        self.assertIn("(restricted to Red Hat Employee)", text)
        self.assertEqual(fetch_bug.safe_filename({"id": "7", "filename": "../../.ssh/a b.log"}), "7-a_b.log")
        self.assertIn('summary ~ "keepalived OR flaps"', fetch_bug.similar_jql(issue))

    def test_public_mode_leaves_restricted_comments_out(self):
        class WithComments(FakeJira):
            def comments(self, key):
                return [comment("1", "human", "open"), comment("2", "human", "secret", {"type": "group", "value": GROUP})]

            def request(self, method, path, body=None, raw=False):
                return {"key": "OCPBUGS-1", "fields": {"summary": "s"}}
        with tempfile.TemporaryDirectory() as out:
            fetch_bug.fetch(WithComments(), "OCPBUGS-1", out, 1, include_restricted=False)
            with open(os.path.join(out, "bug.md")) as f:
                text = f.read()
            with open(os.path.join(out, "issue.json")) as f:
                raw = f.read()
        self.assertIn("open", text)
        self.assertNotIn("secret", text + raw)

    def test_failed_linked_and_similar_fetches_are_recorded(self):
        class Failing(FakeJira):
            def request(self, method, path, body=None, raw=False):
                if "OCPBUGS-2" in path:
                    raise common.TriageError("Jira GET failed: HTTP 403")
                return {"key": "OCPBUGS-1", "fields": {
                    "summary": "keepalived flaps", "components": [{"name": "c"}],
                    "issuelinks": [{"type": {"outward": "blocks"}, "outwardIssue": {"key": "OCPBUGS-2", "fields": {}}}]}}

            def search(self, jql, fields, limit=None):
                raise common.TriageError("Jira POST failed: HTTP 400")
        with tempfile.TemporaryDirectory() as out:
            fetch_bug.fetch(Failing(), "OCPBUGS-1", out, 1)
            with open(os.path.join(out, "linked", "OCPBUGS-2.md")) as f:
                self.assertIn("Not fetched: Jira GET failed: HTTP 403", f.read())
            with open(os.path.join(out, "similar.md")) as f:
                self.assertIn("The search failed", f.read())

    def test_refetch_removes_stale_files(self):
        class Bare(FakeJira):
            def request(self, method, path, body=None, raw=False):
                return {"key": "OCPBUGS-1", "fields": {"summary": "s"}}
        with tempfile.TemporaryDirectory() as out:
            for sub in ("attachments", "linked"):
                os.makedirs(os.path.join(out, sub))
                open(os.path.join(out, sub, "old"), "w").close()
            fetch_bug.fetch(Bare(), "OCPBUGS-1", out, 1)
            self.assertEqual(os.listdir(os.path.join(out, "attachments")), [])
            self.assertEqual(os.listdir(os.path.join(out, "linked")), [])


class FindPrsTests(unittest.TestCase):
    def test_arguments_are_validated_before_any_request(self):
        self.assertEqual(find_prs.main(["--repo", "not-a-repo", "grpc"]), 2)
        self.assertEqual(find_prs.main(["--repo", "openshift/x", "customer said;", "rm -rf"]), 2)

    def test_query_and_output(self):
        seen = {}

        def fake_get(url):
            seen["url"] = url
            return {"items": [{"number": 7, "state": "open", "updated_at": "2026-12-01T00:00:00Z",
                               "title": "t", "html_url": "https://github.com/o/r/pull/7", "pull_request": {}}]}
        old_get, old_base = find_prs._get, find_prs.base_branch
        find_prs._get, find_prs.base_branch = fake_get, lambda repo, n: "main"
        try:
            import io
            from contextlib import redirect_stdout
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(find_prs.main(["--repo", "openshift/kube-vip", "grpc", "go.mod"]), 0)
        finally:
            find_prs._get, find_prs.base_branch = old_get, old_base
        self.assertIn("q=repo%3Aopenshift%2Fkube-vip+is%3Apr+grpc+go.mod+is%3Aopen", seen["url"])
        self.assertEqual(out.getvalue().strip().split("\t")[:3], ["#7", "open", "main"])


class OwnersTests(unittest.TestCase):
    def test_nearest_owners_first_with_aliases(self):
        with tempfile.TemporaryDirectory() as repo:
            os.makedirs(os.path.join(repo, "templates", "on-prem"))
            files = {
                "OWNERS": "approvers:\n- root-approver\n",
                "OWNERS_ALIASES": "aliases:\n  on-prem:\n  - alice\n  - bob  # comment\n",
                "templates/on-prem/OWNERS": "approvers:\n  - on-prem\nreviewers:\n  - carol\n  - alice\n",
                "templates/on-prem/keepalived.conf": "x\n",
            }
            for name, content in files.items():
                with open(os.path.join(repo, name), "w") as f:
                    f.write(content)
            git = ["git", "-C", repo, "-c", "user.name=Dev One", "-c", "user.email=d@example.com"]
            subprocess.run(["git", "-C", repo, "init", "-q"], check=True)
            subprocess.run(git + ["add", "."], check=True)
            subprocess.run(git + ["commit", "-q", "-m", "init"], check=True)
            result = suggest_owners.suggest(repo, ["templates/on-prem/keepalived.conf"])
        self.assertEqual([c["github"] for c in result["candidates"]], ["alice", "bob", "carol", "root-approver"])
        self.assertEqual(result["candidates"][0]["owners_file"], "templates/on-prem/OWNERS")
        self.assertEqual(result["recent_authors"][0]["name"], "Dev One")

    def test_nested_owners_blocks_are_ignored(self):
        parsed = suggest_owners.parse_owners(
            "approvers:\n- bob\nfilters:\n  \".*\":\n    approvers:\n    - alice\n")
        self.assertEqual(parsed["approvers"], ["bob"])

    def test_relative_repo_case_insensitive_aliases_and_no_parent_owners(self):
        with tempfile.TemporaryDirectory() as repo:
            os.makedirs(os.path.join(repo, "pkg"))
            files = {
                "OWNERS": "approvers:\n- root-approver\n",
                "OWNERS_ALIASES": "aliases:\n  net-team:\n  - alice\n",
                "pkg/OWNERS": "options:\n  no_parent_owners: true\napprovers:\n- NET-TEAM\n- Bob\n",
            }
            for name, content in files.items():
                with open(os.path.join(repo, name), "w") as f:
                    f.write(content)
            cwd = os.getcwd()
            os.chdir(repo)
            try:
                found = suggest_owners.owners_for(".", "pkg/file.go", suggest_owners.load_aliases("."))
            finally:
                os.chdir(cwd)
        self.assertEqual([login for _, login in found], ["alice", "Bob"])


if __name__ == "__main__":
    unittest.main()
