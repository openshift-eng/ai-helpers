"""Planning review contract checks with fake Jira, GitHub and model responses."""

from argparse import Namespace
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import plan_review as review


UPSTREAM = "openshift/sippy"
FORK = "example/sippy"
LOGIN = "example-planner[bot]"
PARENT = "SYN-41"
PLANNING = "SYN-42"
JIRA = "https://issues.example.invalid"
PATH = "docs/plans/syn-41-stable-title-plan.md"
DOCUMENT = "# Implementation plan\n\nDocument the migration.\n"
REVISION = "# Implementation plan\n\nDocument the migration in two stages.\n"
CANDIDATE = {
    "type": "review_comment", "id": 18, "author": "reviewer", "created_at": "2026-01-01",
    "body": "Clarify the migration stages.", "thread_id": "example", "thread_root_id": 17,
}
RESULT = {
    "document": REVISION,
    "replies": [dict(type="review_comment", id=18, disposition="fixed", draft="private draft")],
}


class PlanReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.shared = self.root / "shared"
        self.shared.mkdir()
        self.source = self.root / "source"
        self.source.mkdir()
        self.repo_git(self.source, "init", "-b", "main")
        (self.source / "README").write_text("Synthetic project.\n")
        self.base_sha = self.commit("base")
        self.repo_git(self.source, "checkout", "-b", "planning")
        plan = self.source / PATH
        plan.parent.mkdir(parents=True)
        plan.write_text(DOCUMENT)
        self.head_sha = self.commit("plan")
        self.fork = self.root / "fork.git"
        self.repo_git(self.source, "clone", "--bare", ".", str(self.fork))
        self.write_issue("jira-issue", PARENT, "Parent summary")
        self.write_issue("planning-issue", PLANNING, "Planning summary", parent=PARENT)
        (self.shared / "gh-app-bot-login").write_text(LOGIN)
        self.explicit = Namespace(action="select", pr="12")
        self.response = Namespace(action="respond", model="claude-example")
        self.enterContext(patch.dict(os.environ, {
            "SHARED_DIR": str(self.shared), "UPSTREAM_REPO": UPSTREAM, "FORK_REPO": FORK,
        }))
        self.enterContext(patch.object(review, "repository_url", side_effect=lambda repo: str(
            self.source if repo == UPSTREAM else self.fork
        )))
        self.mock_gh = self.enterContext(patch.object(review, "run_gh", side_effect=self.github))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))

    def repo_git(self, directory, *args):
        return subprocess.run(
            ["git", "-C", str(directory), "-c", "user.name=Fixture", "-c",
             "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", *args],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    def commit(self, message):
        self.repo_git(self.source, "add", ".")
        self.repo_git(self.source, "commit", "-m", message)
        return self.repo_git(self.source, "rev-parse", "HEAD")

    def write_issue(self, filename, key, summary, parent=None, security=None):
        fields = {
            "summary": summary, "description": "Public context\nhttps://example.invalid/private",
            "security": security, "issuetype": {"subtask": parent is not None},
            "comment": {"comments": [{"body": "not a model input"}]},
        }
        if parent:
            fields["parent"] = {"key": parent}
        (self.shared / f"{filename}-key").write_text(key)
        (self.shared / f"{filename}.json").write_text(json.dumps({
            "key": key, "self": JIRA + "/rest/api/2/issue/" + key, "fields": fields,
        }))

    def pr(self):
        return {
            "number": 12, "title": f"{PLANNING}: plan for: Original summary",
            "body": f"[{PLANNING}]({JIRA}/browse/{PLANNING}) plans [{PARENT}]({JIRA}/browse/{PARENT}).",
            "state": "open", "merged": False, "user": {"login": LOGIN},
            "html_url": f"https://github.com/{UPSTREAM}/pull/12",
            "base": {"repo": {"full_name": UPSTREAM}, "sha": self.base_sha, "ref": "main"},
            "head": {"repo": {"full_name": FORK, "fork": True, "private": False,
                             "default_branch": "main"},
                     "sha": self.repo_git(self.fork, "rev-parse", "refs/heads/planning"),
                     "ref": "planning"},
        }

    def github(self, args):
        if args == ["api", f"repos/{UPSTREAM}"]:
            return {"visibility": "public", "full_name": UPSTREAM}
        if args == ["api", f"repos/{UPSTREAM}/pulls/12"]:
            return self.pr()
        if args == ["api", f"repos/{UPSTREAM}/pulls?state=open", "--paginate", "--slurp"]:
            return [[{"number": 2, "title": f"{PARENT}: implement the feature"}],
                    [{"number": 12, "title": self.pr()["title"]}]]
        if args[:3] == ["api", "--method", "POST"]:
            self.assertEqual(self.pr()["head"]["sha"], self.published_sha)
            self.assertEqual(args[3], f"repos/{UPSTREAM}/pulls/12/comments/17/replies")
            self.assertNotIn(RESULT["replies"][0]["draft"], args[5])
            return {"id": 20}
        self.fail(f"Unexpected GitHub call: {args}")

    def snapshot(self, *args):
        head = self.pr()["head"]["sha"]
        return {"head_ref_oid": head, "comment_candidates": [dict(CANDIDATE, line=14 if head
                == self.head_sha else None)], "failing_checks": [{"name": "verify"}]}

    def test_disambiguation_and_missing_explicit_pr_never_fall_back(self):
        review.run(Namespace(action="select", pr=""))
        self.assertEqual(json.loads((self.shared / review.STATE).read_text())["pr"], 12)
        both = [{"number": 12, "title": self.pr()["title"]},
                {"number": 13, "title": self.pr()["title"]}]
        with patch.object(review, "paginated_items", return_value=both):
            with self.assertRaisesRegex(review.Stop, "Expected one planning PR"):
                review.run(Namespace(action="select", pr=""))
        self.mock_gh.reset_mock()
        with patch.object(review, "pr_metadata", side_effect=RuntimeError("unavailable")):
            with self.assertRaises(RuntimeError):
                review.run(Namespace(action="select", pr="13"))
        self.mock_gh.assert_called_once_with(["api", f"repos/{UPSTREAM}"])

    def test_parent_relationship_and_private_context_fail_closed(self):
        for parent, security, message in (("SYN-99", None, "relationship"),
                                          (PARENT, {"name": "restricted"}, "restricted")):
            with self.subTest(message=message):
                self.write_issue("planning-issue", PLANNING, "Planning summary", parent, security)
                with self.assertRaisesRegex(review.Stop, message):
                    review.run(self.explicit)
        self.mock_gh.assert_not_called()

    def test_fallback_body_is_accepted_but_conflicting_fixes_line_is_rejected(self):
        pr = self.pr()
        pr["body"] = (f"Planning subtask: {JIRA}/browse/{PLANNING}\n"
                      f"Fixes: {JIRA}/browse/{PLANNING}\nParent: {JIRA}/browse/{PARENT}\n")
        with patch.object(review, "pr_metadata", return_value=pr):
            review.run(self.explicit)
            pr["body"] += f"Fixes: {JIRA}/browse/{PARENT}\n"
            with self.assertRaisesRegex(review.Stop, "conflicting markers"):
                review.run(self.explicit)

    def test_full_diff_rejects_extra_paths_from_earlier_commits(self):
        (self.source / "extra.txt").write_text("Unsupported file.\n")
        self.commit("add another file")
        (self.source / PATH).write_text(REVISION)
        self.commit("only change the plan in the latest commit")
        self.repo_git(self.source, "push", str(self.fork), "planning")
        with self.assertRaisesRegex(review.Stop, "exactly one"):
            review.run(self.explicit)

    def test_full_diff_rejects_hidden_gitlink_change(self):
        self.repo_git(self.source, "update-index", "--add", "--cacheinfo",
                      f"160000,{self.base_sha},extra")
        self.repo_git(self.source, "commit", "-m", "extra gitlink")
        self.repo_git(self.source, "push", str(self.fork), "planning")
        with patch.dict(os.environ, {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "diff.ignoreSubmodules",
            "GIT_CONFIG_VALUE_0": "all",
        }):
            with self.assertRaisesRegex(review.Stop, "exactly one"):
                review.run(self.explicit)

    def test_document_guard_detects_non_absolute_and_escaped_external_links(self):
        for link in ("//host.example.invalid/page", "&#47;&#47;host.example.invalid/page",
                     "https%3A%2F%2Fhost.example.invalid/page"):
            with self.subTest(link=link), self.assertRaisesRegex(review.Stop, "external URL"):
                review.validate_document(UPSTREAM, DOCUMENT, REVISION + f"[reference]({link})\n")

    def test_url_scanners_preserve_supported_link_forms_and_boundaries(self):
        text = (
            "See notes.txt and the [project](https://example.invalid/project). "
            "Use git+ssh://example.invalid/source, www.example.invalid, "
            "or <mailto:fixture@example.invalid>. The [guide](//example.invalid/help) is available."
        )
        common = [
            "https://example.invalid/project",
            "git+ssh://example.invalid/source,",
            "www.example.invalid,",
        ]
        self.assertEqual(list(review.urls(text)), common)
        self.assertEqual(list(review.external_urls(text)),
                         common + ["mailto:fixture@example.invalid", "//example.invalid/help"])

    def test_retry_rejects_a_changed_path_even_when_the_full_diff_is_one_file(self):
        review.run(self.explicit)
        (self.source / PATH).rename(self.source / "docs/plans/syn-41-different-slug-plan.md")
        self.commit("rename plan")
        self.repo_git(self.source, "push", str(self.fork), "planning")
        with self.assertRaisesRegex(review.Stop, "stable document path"):
            review.run(self.explicit)

    def test_retry_uses_pinned_path_and_publishes_before_replies(self):
        review.run(self.explicit)
        self.write_issue("jira-issue", PARENT, "New parent summary")
        self.write_issue("planning-issue", PLANNING, "New planning summary", parent=PARENT)

        def model(inputs, name):
            self.assertEqual(inputs["path"], PATH)
            self.assertEqual(inputs["issues"]["parent"], {
                "key": PARENT, "summary": "New parent summary", "description": "Public context",
            })
            self.assertEqual(inputs["issues"]["planning"]["summary"], "New planning summary")
            self.assertEqual(inputs["issues"]["planning"]["key"], PLANNING)
            return RESULT

        def observe_push(directory, *args, **kwargs):
            value = original_git(directory, *args, **kwargs)
            if args[0] == "push":
                self.published_sha = args[-1].split(":", 1)[0]
            return value

        original_git = review.git
        with patch.object(review, "review_snapshot", side_effect=self.snapshot), \
             patch.object(review, "model_result", side_effect=model), \
             patch.object(review, "git", side_effect=observe_push):
            review.run(self.response)

        self.assertEqual(self.repo_git(self.fork, "show", f"planning:{PATH}"), REVISION.rstrip())
        self.assertEqual(self.repo_git(self.fork, "rev-parse", "planning^"), self.head_sha)
        self.assertIn("Required CI", self.output.getvalue())
        self.assertNotIn("private draft", self.output.getvalue())
        posts = [call for call in self.mock_gh.call_args_list if "POST" in call.args[0]]
        self.assertEqual(len(posts), 1)

    def test_invalid_docs_or_rejected_publication_never_posts(self):
        review.run(self.explicit)
        with patch.object(review, "review_snapshot", side_effect=self.snapshot), \
             patch.object(review, "model_result", return_value=dict(RESULT, document=REVISION + "bad  \n")):
            with self.assertRaisesRegex(review.Stop, "git diff --check"):
                review.run(self.response)

        original_git = review.git

        def reject_push(directory, *args, **kwargs):
            if args[0] == "push":
                # Advance the fork after the final PR metadata read. The real
                # lease must reject the attempt to publish against the old head.
                (self.source / PATH).write_text(DOCUMENT + "Concurrent edit.\n")
                advanced = self.commit("concurrent edit")
                self.repo_git(self.source, "push", str(self.fork), f"{advanced}:refs/heads/planning")
            return original_git(directory, *args, **kwargs)

        with patch.object(review, "review_snapshot", side_effect=self.snapshot), \
             patch.object(review, "model_result", return_value=RESULT), \
             patch.object(review, "git", side_effect=reject_push):
            with self.assertRaisesRegex(review.Stop, "push was rejected"):
                review.run(self.response)
        self.assertFalse(any("POST" in call.args[0] for call in self.mock_gh.call_args_list))

    def test_model_process_only_gets_vertex_credentials_and_has_no_tools(self):
        env = {
            "CLAUDE_CODE_USE_VERTEX": "1", "CLOUD_ML_REGION": "global",
            "ANTHROPIC_VERTEX_PROJECT_ID": "fixture",
            "GOOGLE_APPLICATION_CREDENTIALS": "/fixture/vertex",
            "GH_TOKEN": "synthetic", "GH_FORK_TOKEN": "synthetic",
            "SHARED_DIR": "/fixture/shared",
        }
        with patch.dict(os.environ, env), \
             patch.object(review, "command", return_value=json.dumps(RESULT).encode()) as command:
            self.assertEqual(review.model_result({"document": DOCUMENT}, "claude-example"), RESULT)
        flags = command.call_args.args[0]
        self.assertEqual(flags[flags.index("--tools") + 1], "")
        self.assertIn("--strict-mcp-config", flags)
        self.assertIn("--no-session-persistence", flags)
        instructions = flags[flags.index("--system-prompt") + 1]
        self.assertIn("Triage the supplied feedback without tools or confirmation", instructions)
        self.assertIn("Return JSON only", instructions)
        self.assertNotIn("### Step 2:", instructions)
        self.assertNotIn("is_slash_command_only.py", instructions)
        self.assertTrue({"GH_TOKEN", "GH_FORK_TOKEN", "SHARED_DIR"}.isdisjoint(command.call_args.kwargs["env"]))

    def test_one_thread_reply_lists_each_fixed_target(self):
        original = {"upstream": UPSTREAM, "pr": 12, "head_ref": "planning", "head_sha": self.head_sha,
                    "fork": FORK}
        candidate_sha = "a" * 40
        candidates = [CANDIDATE, dict(CANDIDATE, id=19), dict(CANDIDATE, id=20)]
        fixed = [("review_comment", 18), ("review_comment", 20)]
        snapshots = [
            {"head_ref_oid": sha, "comment_candidates": candidates} for sha in (self.head_sha, candidate_sha)
        ]
        refreshes = iter((original, dict(original, head_sha=candidate_sha)))
        with patch.object(review, "review_snapshot", side_effect=snapshots), \
             patch.object(review, "git"), patch.object(review, "run_gh") as gh:
            review.publish(self.root, original, candidate_sha, fixed, candidates,
                           lambda: next(refreshes), LOGIN, original)
        gh.assert_called_once()
        request = gh.call_args.args[0]
        self.assertEqual(request[3], f"repos/{UPSTREAM}/pulls/12/comments/17/replies")
        self.assertEqual(request[-1].splitlines()[-2:], [
            "<!-- trt-plan-review: review_comment 18 -->",
            "<!-- trt-plan-review: review_comment 20 -->",
        ])


if __name__ == "__main__":
    unittest.main()
