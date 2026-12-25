#!/usr/bin/env python3
"""Tests for lint_work_items.py.

The accepted and rejected summaries mirror the worked example in
references/work-item-rubric.md, so the rubric and the lint cannot drift apart
silently.
"""

import contextlib
import io
import json
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import lint_work_items as lint

DESCRIPTION = """Allow the direct 4.22 to 5.2 upgrade required by OCPSTRAT-3967.

## Scope
- Plan scenarios: TC-FUNC-001 — 4.22 → 5.2 (distance 3) is allowed (IDs as of plan revision abc123)
- Target: `openshift/microshift`: `pkg/admin/prerun/version_test.go` (modify)

## Acceptance criteria
- checkVersionCompatibility(5.2, 4.22) returns nil

## Source
Test plan: https://github.com/openshift/microshift/blob/abc123/test-plan.md @ abc123
"""


def draft(**overrides):
    item = {
        "slug": "skew-unit-tests",
        "summary": "Allow 4.22 → 5.2 in version compatibility unit tests",
        "description": DESCRIPTION,
        "acceptance_criteria": [
            "checkVersionCompatibility(5.2, 4.22) returns nil",
            "checkVersionCompatibility(5.3, 4.22) returns a distance error",
        ],
        "target_paths": ["openshift/microshift:pkg/admin/prerun/version_test.go"],
        "plan_refs": ["TC-FUNC-001", "TC-FUNC-002"],
    }
    item.update(overrides)
    return item


def rules(findings, severity="error"):
    return {f["rule"] for f in findings if f["severity"] == severity}


class AcceptedSummaries(unittest.TestCase):
    """Specific summaries from the rubric's worked example must pass."""

    ACCEPTED = [
        "Allow 4.22 → 5.2 in version compatibility unit tests",
        "Add 4.22 y-3 upgrade source to CI version plumbing",
        "Build RHEL 9.10 and 10.4 MicroShift 5.2 test images",
        "Add bootc 4.22 → 5.2 upgrade scenarios for RHEL 9.10 and 10.4",
        "Add RPM 4.22 → 5.2 upgrade release scenario on RHEL 9.10",
        "Test greenboot rollback from 5.2 to 4.22 on bootc",
        "Add greenboot rollback tests for OCPSTRAT-3967 on bootc",
    ]

    def test_accepted(self):
        for i, summary in enumerate(self.ACCEPTED):
            with self.subTest(summary=summary):
                findings = lint.lint_item(draft(slug=f"item-{i}", summary=summary))
                self.assertEqual(rules(findings), set(), findings)


class RejectedSummaries(unittest.TestCase):
    """Generic summaries, including the earlier skill's template, must fail."""

    REJECTED = {
        "Functional validation test coverage — openshift/origin": "category-heading",
        "Upgrade/rollback test coverage — openshift/microshift": "category-heading",
        "Deployment/topology test coverage — openshift/microshift": "category-heading",
        "Implement test plan for OCPSTRAT-3967": "whole-plan",
        "Add e2e tests": "bare-test-verb",
        "Tests for OCPSTRAT-3967": "whole-plan",
        "Add e2e tests for OCPSTRAT-3967": "whole-plan",
    }

    def test_rejected_patterns(self):
        for summary, rule in self.REJECTED.items():
            with self.subTest(summary=summary):
                findings = lint.lint_item(draft(summary=summary))
                self.assertIn(rule, rules(findings), findings)

    def test_no_anchor(self):
        findings = lint.lint_item(draft(summary="Add upgrade and rollback test scenarios for openshift/microshift"))
        self.assertIn("summary-no-anchor", rules(findings))

    def test_anchor_tokens_ignore_repo_and_generic(self):
        self.assertEqual(lint.anchor_tokens("Add e2e tests for openshift/origin"), [])
        self.assertIn("greenboot", lint.anchor_tokens("Test greenboot rollback"))

    def test_user_story_summary(self):
        findings = lint.lint_item(draft(summary="As an admin I want direct 4.22 upgrades to work"))
        self.assertIn("summary-user-story", rules(findings))

    def test_scenario_id_in_summary(self):
        findings = lint.lint_item(draft(summary="Automate TC-UPGRD-001 greenboot rollback on bootc"))
        self.assertIn("summary-scenario-id", rules(findings))

    def test_length(self):
        long = "Add " + " ".join(f"word{i}" for i in range(15))
        self.assertIn("summary-length", rules(lint.lint_item(draft(summary=long))))
        self.assertIn("summary-length", rules(lint.lint_item(draft(summary="Greenboot rollback"))))


class FieldChecks(unittest.TestCase):
    def test_tautological_criteria(self):
        for criterion in ["Tests are written", "All tests pass", "E2E tests are added.",
                          "Upgrade works as expected", "Coverage is added"]:
            with self.subTest(criterion=criterion):
                findings = lint.lint_item(draft(acceptance_criteria=[criterion]))
                self.assertIn("criterion-tautological", rules(findings))

    def test_observable_criterion_passes(self):
        findings = lint.lint_item(draft(acceptance_criteria=[
            "Exactly one reboot occurs between upgrade start and MicroShift healthy at 5.2",
        ]))
        self.assertNotIn("criterion-tautological", rules(findings))

    def test_missing_fields(self):
        findings = lint.lint_item(draft(target_paths=[], plan_refs=[], acceptance_criteria=[], description=""))
        self.assertTrue({"target-paths", "plan-refs", "acceptance-criteria", "description-empty"} <= rules(findings))

    def test_tbd_target_is_warning_only(self):
        findings = lint.lint_item(draft(target_paths=["TBD — requires implementation PR"]))
        self.assertIn("target-paths-tbd", rules(findings, "warning"))
        self.assertNotIn("target-paths", rules(findings))

    def test_description_needs_criteria_and_source(self):
        findings = lint.lint_item(draft(description="Some text without sections."))
        self.assertTrue({"description-criteria", "description-source"} <= rules(findings))

    def test_list_fields_must_be_string_lists(self):
        for field in ("acceptance_criteria", "target_paths", "plan_refs"):
            for bad in ("Tests are written", 5, [1, 2]):
                with self.subTest(field=field, value=bad):
                    findings = lint.lint_item(draft(**{field: bad}))
                    self.assertIn(f"{field.replace('_', '-')}-type", rules(findings))

    def test_tautological_criterion_in_description(self):
        description = DESCRIPTION.replace(
            "- checkVersionCompatibility(5.2, 4.22) returns nil",
            "- checkVersionCompatibility(5.2, 4.22) returns nil\n- Tests are written",
        )
        findings = lint.lint_item(draft(description=description))
        self.assertIn("description-criterion-tautological", rules(findings))

    def test_description_criteria_reads_only_its_section(self):
        text = "## Scope\n- Tests are written\n## Acceptance criteria\n- A returns nil\n1. B errors\n## Source\n- x"
        self.assertEqual(lint.description_criteria(text), ["A returns nil", "B errors"])

    def test_bad_slug(self):
        self.assertIn("slug", rules(lint.lint_item(draft(slug="Skew Unit Tests"))))


class CrossItemChecks(unittest.TestCase):
    def test_duplicates(self):
        report = lint.lint_items([draft(), draft()])
        found = {f["rule"] for f in report["findings"]}
        self.assertTrue({"duplicate-slug", "duplicate-summary", "duplicate-criteria"} <= found)
        self.assertFalse(report["ok"])

    def test_clean_set(self):
        report = lint.lint_items([
            draft(),
            draft(slug="bootc-cross-version-rollback",
                  summary="Test greenboot rollback from 5.2 to 4.22 on bootc",
                  acceptance_criteria=["Host returns to the 4.22 deployment with MicroShift healthy"]),
        ])
        self.assertTrue(report["ok"], report)


class Cli(unittest.TestCase):
    def run_cli(self, payload):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "drafts.json")
            path.write_text(payload if isinstance(payload, str) else json.dumps(payload))
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = lint.main([str(path)])
            return code, out.getvalue()

    def test_exit_codes(self):
        self.assertEqual(self.run_cli([draft()])[0], 0)
        code, out = self.run_cli([draft(summary="Add e2e tests")])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])
        self.assertEqual(self.run_cli("not json")[0], 2)
        self.assertEqual(self.run_cli({"not": "a list"})[0], 2)

    def test_undecodable_file_is_unreadable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "drafts.json")
            path.write_bytes(b"\xff\xfe[")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(lint.main([str(path)]), 2)

    def test_reads_utf8_regardless_of_locale(self):
        # 99 chars as UTF-8; 101 if "→" were decoded with a cp1252 locale default.
        summary = "Add checkVersionCompatibility assertions for direct 4.22 → 5.2 upgrades and bootc rollback handling"
        self.assertEqual(len(summary), 99)
        original = Path.read_text

        def cp1252_default(self, encoding=None, errors=None):
            return original(self, encoding=encoding or "cp1252", errors=errors)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "drafts.json")
            path.write_bytes(json.dumps([draft(summary=summary)], ensure_ascii=False).encode("utf-8"))
            out = io.StringIO()
            with unittest.mock.patch.object(Path, "read_text", cp1252_default), contextlib.redirect_stdout(out):
                code = lint.main([str(path)])
        self.assertEqual(code, 0, out.getvalue())

    def test_cross_item_check_tolerates_bad_types(self):
        report = lint.lint_items([draft(acceptance_criteria=5), draft(slug="other", acceptance_criteria="x")])
        self.assertFalse(report["ok"])


if __name__ == "__main__":
    unittest.main()
