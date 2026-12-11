"""Synthetic document review preparation with local Git and read-only PR fixtures."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import review_document as review
import collect_review_work as intake


UPSTREAM = "example/project"
FORK = "example-fork/project"
LOGIN = "example-review[bot]"
PATH = "docs/syn-41-plan.md"
DOCUMENT = "# Implementation plan\n\nDocument the migration.\n"
REVISION = "# Implementation plan\n\nDocument the migration in two stages.\n"
CANDIDATE = {
    "type": "review_comment", "id": 18, "author": "reviewer", "created_at": "2026-01-01",
    "body": "Clarify the migration stages.", "thread_id": "example", "thread_root_id": 17,
}
RESULT = {
    "document": REVISION,
    "replies": [dict(type="review_comment", id=18, disposition="fixed", draft="untrusted worker draft")],
}


class DocumentReviewTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.repo_git(self.source, "init", "-b", "main")
        (self.source / "README").write_text("Synthetic project.\n")
        self.base_sha = self.commit("base")
        self.repo_git(self.source, "checkout", "-b", "planning")
        plan = self.source / PATH
        plan.parent.mkdir()
        plan.write_text(DOCUMENT)
        self.head_sha = self.commit("plan")
        self.repo = self.root / "pr.git"
        self.repo_git(self.source, "clone", "--bare", ".", str(self.repo))
        self.request = {
            "target": {
                "repo": UPSTREAM, "number": 12, "author": LOGIN, "head_repo": FORK, "head_ref": "planning",
                "head_sha": self.head_sha, "base_ref": "main", "base_sha": self.base_sha, "path": PATH,
                "reply_author": LOGIN, "no_new_em_dashes": True,
            },
            "issues": {"parent": self.issue("SYN-41", "Parent summary"),
                       "planning": self.issue("SYN-42", "Planning summary", "SYN-41")},
        }
        gh = patch.object(review, "run_gh", side_effect=self.github)
        gh.start()
        self.addCleanup(gh.stop)
        intake = patch.object(review, "review_comments", return_value={"comment_candidates": [CANDIDATE]})
        self.mock_comments = intake.start()
        self.addCleanup(intake.stop)

    def repo_git(self, directory, *args, data=None):
        return subprocess.run(
            ["git", "-C", str(directory), "-c", "user.name=Fixture", "-c",
             "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", *args],
            input=data, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def commit(self, message):
        self.repo_git(self.source, "add", ".")
        self.repo_git(self.source, "commit", "-m", message)
        return self.repo_git(self.source, "rev-parse", "HEAD")

    def update_fixture_head(self):
        self.repo_git(self.repo, "fetch", str(self.source), "planning:planning")
        self.head_sha = self.repo_git(self.repo, "rev-parse", "planning")
        self.request["target"]["head_sha"] = self.head_sha

    @staticmethod
    def issue(key, summary, parent=None):
        fields = {
            "summary": summary, "description": "Public context\nhttps://example.invalid/excluded",
            "security": None, "issuetype": {"subtask": parent is not None},
            "comment": {"comments": [{"body": "excluded Jira comment"}]},
        }
        if parent:
            fields["parent"] = {"key": parent}
        return {"key": key, "self": "https://issues.example.invalid/rest/api/2/issue/" + key, "fields": fields}

    def pr(self):
        return {
            "number": 12, "state": "open", "merged": False, "user": {"login": LOGIN},
            "html_url": f"https://github.com/{UPSTREAM}/pull/12",
            "base": {"repo": {"full_name": UPSTREAM, "private": False}, "sha": self.base_sha, "ref": "main"},
            "head": {"repo": {"full_name": FORK, "fork": True, "private": False, "default_branch": "main"},
                     "sha": self.head_sha, "ref": "planning"},
        }

    def github(self, args):
        self.assertEqual(args, ["api", f"repos/{UPSTREAM}/pulls/12"])
        return self.pr()

    def test_local_patch_and_draft_bind_to_the_same_review_input(self):
        self.request["issues"]["parent"]["fields"]["summary"] = "Renamed issue summary"
        initial = review.review_input(self.repo, self.request)
        self.assertEqual(initial["target"]["head_sha"], self.head_sha)
        self.assertEqual(initial["model_input"]["path"], PATH)
        self.assertEqual(initial["model_input"]["issues"], {
            "parent": {"key": "SYN-41", "summary": "Renamed issue summary", "description": "Public context"},
            "planning": {"key": "SYN-42", "summary": "Planning summary", "description": "Public context"},
        })
        handoff = review.prepare(self.repo, self.request, initial, RESULT)
        self.mock_comments.assert_called_with(UPSTREAM, 12, LOGIN, exact_replies=True, include_approved=True)
        self.assertEqual(handoff["status"], "prepared")
        self.assertEqual(handoff["target"], initial["target"])
        self.repo_git(self.source, "apply", "--index", "-", data=handoff["patch"])
        self.assertEqual((self.source / PATH).read_text(), REVISION)
        self.assertEqual(self.repo_git(self.source, "diff", "--cached", "--name-only"), PATH)
        self.assertEqual(self.repo_git(self.repo, "rev-parse", "planning"), self.head_sha)
        self.assertFalse((self.repo / "index").exists())
        (draft,) = handoff["reply_drafts"]
        self.assertEqual(draft["thread_root_id"], 17)
        (target,) = draft["targets"]
        self.assertEqual((target["type"], target["id"]), ("review_comment", 18))
        self.assertRegex(target["feedback_sha256"], r"^[a-f0-9]{64}$")
        self.assertIn("<!-- trt-plan-review: review_comment 18 -->", draft["body"])
        self.assertNotIn("untrusted worker draft", json.dumps(handoff))

    def test_document_intake_includes_only_eligible_approval_feedback(self):
        approval = {"id": 21, "state": "APPROVED", "body": "Clarify the timeline.",
                    "user": {"login": "reviewer"}, "submitted_at": "2026-01-01T10:00:00Z"}
        reviews = [approval, dict(approval, id=22, state="PENDING"),
                   dict(approval, id=23, user={"login": "outsider"}), dict(approval, id=24)]
        reply = {"id": 30, "user": {"login": LOGIN},
                 "body": "Done.\n<!-- trt-plan-review: review 24 -->"}
        self.mock_comments.side_effect = intake.review_comments
        with patch.object(intake, "paginated_items", side_effect=[[], reviews, [reply]]), \
             patch.object(intake, "fetch_threads", return_value={}), \
             patch.object(intake, "Authorizer", return_value=lambda login: login == "reviewer"):
            initial = review.review_input(self.repo, self.request)
        self.assertEqual(initial["model_input"]["comments"], [{
            "type": "review", "id": 21, "body": approval["body"],
            "author": "reviewer", "created_at": approval["submitted_at"],
        }])

    def test_parent_relationship_and_public_context_fail_closed(self):
        fields = self.request["issues"]["planning"]["fields"]
        fields["parent"]["key"] = "SYN-99"
        with self.assertRaisesRegex(review.Stop, "relationship"):
            review.review_input(self.repo, self.request)
        fields["parent"]["key"] = "SYN-41"
        fields["security"] = {"name": "restricted"}
        with self.assertRaisesRegex(review.Stop, "restricted"):
            review.review_input(self.repo, self.request)
        self.mock_comments.assert_not_called()

    def test_full_diff_rejects_extra_file_from_earlier_commit(self):
        (self.source / "extra.txt").write_text("Unsupported file.\n")
        self.commit("add another file")
        (self.source / PATH).write_text(REVISION)
        self.commit("change only the plan in the last commit")
        self.update_fixture_head()
        with self.assertRaisesRegex(review.Stop, "exactly one"):
            review.review_input(self.repo, self.request)

    def test_full_diff_rejects_a_link_as_the_document(self):
        plan = self.source / PATH
        plan.unlink()
        plan.symlink_to("../README")
        self.commit("replace file with a link")
        self.update_fixture_head()
        with self.assertRaisesRegex(review.Stop, "regular Markdown"):
            review.review_input(self.repo, self.request)

    def test_full_diff_rejects_an_extra_gitlink_despite_diff_config(self):
        self.repo_git(self.source, "update-index", "--add", "--cacheinfo", f"160000,{self.base_sha},extra")
        self.repo_git(self.source, "commit", "-m", "add gitlink")
        self.update_fixture_head()
        self.repo_git(self.repo, "config", "diff.ignoreSubmodules", "all")
        with self.assertRaisesRegex(review.Stop, "exactly one"):
            review.review_input(self.repo, self.request)

    def test_pinned_path_must_match_even_when_diff_is_one_file(self):
        self.request["target"]["path"] = "docs/other.md"
        with self.assertRaisesRegex(review.Stop, "pinned document"):
            review.review_input(self.repo, self.request)

    def test_stale_head_and_changed_feedback_reject_preparation(self):
        initial = review.review_input(self.repo, self.request)
        pr = self.pr()
        pr["head"]["sha"] = "a" * 40
        with patch.object(review, "run_gh", return_value=pr):
            with self.assertRaisesRegex(review.Stop, "head changed"):
                review.prepare(self.repo, self.request, initial, RESULT)
        self.mock_comments.return_value = {"comment_candidates": [dict(CANDIDATE, body="Edited feedback.")]}
        with self.assertRaisesRegex(review.Stop, "feedback changed"):
            review.prepare(self.repo, self.request, initial, RESULT)

    def test_urls_and_docs_checks(self):
        ordinary = "See notes.txt and [project](https://example.invalid/docs)."
        self.assertEqual(list(review.external_urls(ordinary)), ["https://example.invalid/docs"])
        links = ("//host.example.invalid/page", "&#47;&#47;host.example.invalid/page",
                 "https%3A%2F%2Fhost.example.invalid/page", "git+ssh://host.example.invalid/source",
                 "www.host.example.invalid", "mailto:fixture@example.invalid")
        for link in links:
            with self.subTest(link=link), self.assertRaisesRegex(review.Stop, "external URL"):
                review.validate_document(DOCUMENT, REVISION + f"[reference]({link})\n", True)
        review.validate_document(DOCUMENT + ordinary, REVISION + ordinary + "\n", True)
        initial = review.review_input(self.repo, self.request)
        with self.assertRaisesRegex(review.Stop, "em dash"):
            review.prepare(self.repo, self.request, initial, dict(RESULT, document=REVISION + "A — B.\n"))
        with self.assertRaisesRegex(review.Stop, "git diff --check"):
            review.prepare(self.repo, self.request, initial, dict(RESULT, document=REVISION + "Trailing  \n"))

    def test_multiple_fixed_ids_share_inline_thread_and_other_dispositions_do_not(self):
        candidates = [CANDIDATE, dict(CANDIDATE, id=19), dict(CANDIDATE, id=20)]
        (draft,) = review.fixed_drafts(candidates, {("review_comment", 18), ("review_comment", 20)})
        self.assertEqual([target["id"] for target in draft["targets"]], [18, 20])
        self.assertEqual(draft["body"].splitlines()[-2:], [
            "<!-- trt-plan-review: review_comment 18 -->",
            "<!-- trt-plan-review: review_comment 20 -->",
        ])

    def test_no_change_is_explicit_and_cannot_claim_a_fix(self):
        initial = review.review_input(self.repo, self.request)
        result = {"document": None, "replies": [dict(RESULT["replies"][0], disposition="explanation")]}
        handoff = review.prepare(self.repo, self.request, initial, result)
        self.assertEqual(handoff["status"], "no_change")
        self.assertIsNone(handoff["patch"])
        self.assertEqual(handoff["reply_drafts"], [])
        self.assertEqual(handoff["dispositions"], {"explanation": 1})
        with self.assertRaisesRegex(review.Stop, "without a document revision"):
            review.prepare(self.repo, self.request, initial, dict(RESULT, document=None))
        with self.assertRaisesRegex(review.Stop, "unknown or duplicate"):
            review.prepare(self.repo, self.request, initial,
                           dict(RESULT, replies=[dict(RESULT["replies"][0], id=99)]))

    def test_prompt_uses_shared_rules_and_only_tool_free_output_instructions(self):
        stdout = io.StringIO()
        with patch.object(sys, "argv", ["review_document.py", "--prompt"]), redirect_stdout(stdout):
            self.assertEqual(review.main(), 0)
        guidelines = (review.SKILL / "references/review-guidance.md").read_text()
        self.assertIn(guidelines, stdout.getvalue())
        self.assertIn("Work without tools or confirmation", stdout.getvalue())
        self.assertIn("Return only a JSON object", stdout.getvalue())
        self.assertNotIn("Step 2", stdout.getvalue())
        self.assertNotIn("gh api", stdout.getvalue())

    def test_cli_requires_verified_input_and_writes_private_handoffs(self):
        request, input_file, result, output = [self.root / name for name in ("request", "input", "result", "output")]
        request.write_text(json.dumps(self.request))
        result.write_text(json.dumps(RESULT))
        common = ["--request", str(request), "--git-dir", str(self.repo)]
        intake = ["review_document.py", "input", *common, "--output", str(input_file)]
        prepare = ["review_document.py", "prepare", *common, "--input", str(input_file),
                   "--result", str(result), "--output", str(output)]
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            with patch.object(sys, "argv", prepare):
                self.assertEqual(review.main(), 1)
                self.assertFalse(output.exists())
            with patch.object(sys, "argv", intake):
                self.assertEqual(review.main(), 0)
            with patch.object(sys, "argv", prepare):
                self.assertEqual(review.main(), 0)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(json.loads(output.read_text())["status"], "prepared")
        for file in (input_file, output):
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
