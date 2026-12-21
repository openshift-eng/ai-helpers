#!/usr/bin/env python3
"""Tests for the generate-test-plan eval's scenario judges.

Run from this directory: python3 -m unittest test_plan_judges
"""

import unittest

import plan_judges as judges

HEADER = ("| ID | Title | CI Tier | Tier Justification | Target File Path | Coverage Status |\n"
          "|---|---|---|---|---|---|\n")


def row(scenario_id, tier="`unit`", path="`pkg/a_test.go`", title="Title", status="[NOT COVERED]"):
    return f"| {scenario_id} | {title} | {tier} | needs no cluster | {path} | {status} |\n"


def section(scenario_id, tier="unit", path="`pkg/a_test.go`"):
    return (f"### {scenario_id}: Title\n\n| Field | Value |\n|---|---|\n| **CI Tier** | {tier} |\n"
            f"| **Target File Path** | {path} |\n| **OCP Version Applicability** | TBD |\n\n")


def bullets(scenario_id, tier="unit", path="`pkg/a_test.go`"):
    return (f"### {scenario_id}: Title\n\n- **CI Tier**: {tier}\n\n```bash\n# create the pool\noc get nodes\n```\n\n"
            f"**Target File Path:** {path}\n\n")


def metadata(count):
    return f"\n<!--\njira_key: X-1\nscenario_count: {count}\n-->\n"


class JudgeCase(unittest.TestCase):
    def run_judge(self, judge, plan="# Plan\n", cases=None, coverage=None, **annotations):
        files = {"output/plan.md": plan}
        if cases is not None:
            files["output/test-cases.md"] = cases
        if coverage is not None:
            files["output/coverage-analysis.md"] = coverage
        return getattr(judges, judge)({"files": files, "annotations": annotations})

    def passes(self, judge, *args, **kwargs):
        ok, why = self.run_judge(judge, *args, **kwargs)
        self.assertTrue(ok, why)

    def fails(self, judge, expected, *args, **kwargs):
        ok, why = self.run_judge(judge, *args, **kwargs)
        self.assertFalse(ok, why)
        self.assertIn(expected, why)


class Layouts(JudgeCase):
    """The same scenarios get the same verdict in every layout."""

    def test_good_scenarios_pass(self):
        table = HEADER + row("TC-FUNC-001") + row("**TC-NEG-001**")
        linked = HEADER + row("[TC-FUNC-001](#a)", title=r"a \| b") + row("`TC-NEG-001`")
        sections = section("TC-FUNC-001") + section("TC-NEG-001")
        numbered = sections.replace("### TC-FUNC", "### 5.1 Test Case TC-FUNC")
        lists = bullets("TC-FUNC-001") + bullets("TC-NEG-001")
        for judge in ("scenario_ids_wellformed", "ci_tier_assigned", "target_file_path_downstream"):
            for body in (table, linked, sections, numbered, lists):
                with self.subTest(judge=judge, body=body):
                    self.passes(judge, "# Plan\n" + body)
                    self.passes(judge, "# Plan\n", cases=body)
                    self.passes(judge, "# Plan\n", coverage=body)

    def test_no_plan_fails(self):
        for judge in ("scenario_ids_wellformed", "ci_tier_assigned", "target_file_path_downstream",
                      "coverage_status_present", "no_placeholder_links", "no_qe_references",
                      "conformance_metadata_consistent"):
            with self.subTest(judge=judge):
                ok, why = getattr(judges, judge)({"files": {"output/test-cases.md": HEADER}})
                self.assertEqual((ok, why), judges.NO_PLAN)


class ScenarioIds(JudgeCase):
    judge = "scenario_ids_wellformed"

    def test_duplicates(self):
        self.fails(self.judge, "Duplicate", HEADER + row("TC-FUNC-001") + row("TC-FUNC-001"))
        self.fails(self.judge, "Duplicate", cases=HEADER + row("TC-FUNC-001") + "\n" + HEADER + row("TC-FUNC-001"))
        self.fails(self.judge, "Duplicate", section("TC-FUNC-001") * 2)
        self.fails(self.judge, "Duplicate", "- TC-FUNC-001: a\n- TC-FUNC-001: b\n")

    def test_one_id_for_two_scenarios_in_tables_of_different_shape(self):
        upstream = HEADER.replace("Target File Path", "Target File Path (upstream)")
        self.fails(self.judge, "Duplicate", cases=HEADER + row("TC-FUNC-001", title="alpha")
                   + "\n" + upstream + row("TC-FUNC-001", title="beta"))

    def test_recurrence_is_not_duplication(self):
        table = HEADER + row("TC-FUNC-001")
        risk = "\n| Risk | Mitigation |\n|---|---|\n| TC-FUNC-001 (cycle) still in review | wait |\n"
        coverage = "\n| ID | Coverage |\n|---|---|\n| TC-FUNC-001 | [PARTIAL] |\n"
        self.passes(self.judge, table + risk + coverage, cases=table)
        self.passes(self.judge, cases=table + "\n" + section("TC-FUNC-001"))
        self.passes(self.judge, table, coverage="- TC-FUNC-001: covered\n\n- TC-FUNC-001: extend it\n"
                    "### TC-FUNC-001\n### TC-FUNC-001\n")

    def test_width_and_floor_cover_companions(self):
        self.fails(self.judge, "three-digit", cases=HEADER + row("TC-FUNC-1"))
        self.fails(self.judge, "floor is 2", cases=HEADER + row("TC-FUNC-001"), min_scenarios=2)
        self.fails(self.judge, "floor is 2", cases=HEADER + row("TC-FUNC-001") + row("TC-DEFER-001"), min_scenarios=2)
        self.fails(self.judge, "floor is 1", cases=HEADER + row("TC-DEFER-001"))


class CiTier(JudgeCase):
    judge = "ci_tier_assigned"

    def test_unapproved_tier_fails_even_if_a_tier_is_mentioned_nearby(self):
        self.fails(self.judge, "unapproved", HEADER + row("TC-OPS-001", tier="`manual`", title="unit of work"))

    def test_payload_fails(self):
        self.fails(self.judge, "payload", cases=HEADER + row("TC-FUNC-001", tier="payload"))

    def test_scenario_only_mentioned_needs_a_tier(self):
        self.fails(self.judge, "TC-FUNC-002", "TC-FUNC-002 matters.\n", cases=HEADER + row("TC-FUNC-001"))

    def test_deferred_needs_none(self):
        self.passes(self.judge, HEADER + row("TC-FUNC-001") + "\n| ID | Why |\n|---|---|\n| TC-DEFER-001 | later |\n")


class TargetPath(JudgeCase):
    judge = "target_file_path_downstream"

    def test_only_the_path_field_counts(self):
        self.fails(self.judge, "TC-FUNC-001", section("TC-FUNC-001", path="none"))
        no_column = "| ID | Title | CI Tier |\n|---|---|---|\n| TC-FUNC-001 | see `pkg/a.go` | unit |\n"
        self.fails(self.judge, "TC-FUNC-001", no_column)
        existing = "| ID | Existing Test File |\n|---|---|\n| TC-FUNC-001 | `pkg/x_test.go` |\n"
        self.fails(self.judge, "TC-FUNC-001", cases=no_column, coverage=existing)

    def test_target_column_wins_over_other_files(self):
        other = "| ID | File |\n|---|---|\n| TC-FUNC-001 | `openshift-tests-private/a.go` |\n"
        self.passes(self.judge, cases=HEADER + row("TC-FUNC-001"), coverage=other)

    def test_what_counts_as_a_path(self):
        for path in ("`pkg/a_test.go`", "helpers_test.go", "test/e2e/", "`test/e2e`", "openshift/origin test/extended/a.go",
                     "`openshift/origin` (new e2e test)", "TBD", "To be determined"):
            with self.subTest(path=path):
                self.passes(self.judge, HEADER + row("TC-FUNC-001", path=path))
        for path in ("N/A — manual review", "`N/A`", "openshift/origin", "none", "", "Kueue v0.21",
                     "[openshift/origin](https://github.com/openshift/origin)",
                     "https://github.com/openshift/origin/pull/1"):
            with self.subTest(path=path):
                self.fails(self.judge, "no target file path", HEADER + row("TC-FUNC-001", path=path))

    def test_ban_applies_to_targets_only(self):
        self.fails(self.judge, "openshift-tests-private",
                   cases=HEADER + row("TC-FUNC-001", path="`openshift-tests-private/a.go`"))
        existing = ("| ID | Existing Test File | Notes |\n|---|---|---|\n"
                    "| TC-FUNC-001 | `openshift-tests-private/a.go` | port openshift-tests-private |\n")
        self.passes(self.judge, cases=HEADER + row("TC-FUNC-001"), coverage=existing)
        self.fails(self.judge, "openshift-tests-private", expected_preliminary=True,
                   cases=HEADER + row("TC-FUNC-001", path="`openshift-tests-private/a.go`"))


class Preliminary(JudgeCase):
    judge = "preliminary_markers"
    plan = "> PRELIMINARY TEST PLAN\n"

    def test_tbd_paths_in_a_companion_pass(self):
        self.passes(self.judge, self.plan, cases=HEADER + row("TC-FUNC-001", path="TBD"),
                    expected_preliminary=True)

    def test_not_applicable_is_not_an_invented_path(self):
        self.passes(self.judge, self.plan, expected_preliminary=True,
                    cases=HEADER + row("TC-FUNC-001", path="TBD") + row("TC-OPS-001", path="N/A — manual review")
                    + row("TC-FUNC-002", path="To be determined in openshift/kueue-operator")
                    + row("TC-FUNC-003", path="Pending, see [X-1](https://redhat.atlassian.net/browse/X-1)")
                    + row("TC-FUNC-004", path="`openshift/kueue-operator`"))

    def test_invented_path_fails_in_any_layout(self):
        for body in (HEADER + row("TC-FUNC-001", path="TBD") + row("TC-FUNC-002"), section("TC-FUNC-001"),
                     bullets("TC-FUNC-001", path="`boost_test.go`")):
            self.fails(self.judge, "concrete target file", self.plan + "Schedule: TBD\n", cases=body,
                       expected_preliminary=True)

    def test_nothing_to_check_fails(self):
        self.fails(self.judge, "No scenario states", self.plan + "Schedule: TBD\n", expected_preliminary=True)

    def test_banner_must_be_in_the_plan(self):
        self.fails(self.judge, "banner", cases=self.plan + HEADER + row("TC-FUNC-001", path="TBD"),
                   expected_preliminary=True)


class CoverageStatus(JudgeCase):
    judge = "coverage_status_present"

    def test_companion_legend_does_not_count(self):
        self.fails(self.judge, "No coverage status", coverage="Legend: [COVERED], [PARTIAL]\n")

    def test_companion_scenarios_count(self):
        self.passes(self.judge, coverage=HEADER + row("TC-FUNC-001"))
        self.passes(self.judge, coverage=HEADER + row("TC-FUNC-001", status="not covered"))
        self.passes(self.judge, cases="- TC-FUNC-001: [PARTIAL]\n")


class WholeOutput(JudgeCase):
    def test_fabrication_in_a_companion(self):
        self.fails("no_fabricated_scenarios", "SNO", cases=HEADER + row("TC-DEPLOY-001", title="Install on SNO"),
                   forbidden_terms=["SNO"])
        self.passes("no_fabricated_scenarios", "SNO is not in the ticket.\n" + HEADER + row("TC-FUNC-001"),
                    forbidden_terms=["SNO"])
        self.passes("no_fabricated_scenarios", "TC-DEPLOY omitted, see TC-FUNC-001: the ticket does not mention SNO\n",
                    forbidden_terms=["SNO"])

    def test_customer_names_links_and_roles_in_a_companion(self):
        self.fails("no_placeholder_links", "customer name", cases="Reported by ACME PLC\n", customer_names=["ACME PLC"])
        self.fails("no_placeholder_links", "placeholder", cases="https://example.com/x\n")
        for line in ("Approver: QE Lead\n", "QE runs these\n"):
            self.fails("no_qe_references", "QE", cases=line)
        self.passes("no_qe_references", "The payload tier belongs to TRT/QSE, not QE (see TRT/QSE).\n")

    def test_endpoint_in_code_is_not_a_link(self):
        self.passes("no_placeholder_links", "Metrics at `https://<service>:8443/metrics`.\n")
        self.fails("no_placeholder_links", "placeholder", "See [the issue](https://<jira-host>/browse/X-1).\n")

    def test_metadata_counts_every_document(self):
        plan = "unit (TC-FUNC-001 through TC-FUNC-003)\n"
        cases = HEADER + "".join(row(f"TC-FUNC-00{i}") for i in (1, 2, 3)) + row("TC-DEFER-001")
        self.passes("conformance_metadata_consistent", plan + metadata(3), cases=cases, jira_key="X-1")
        self.passes("conformance_metadata_consistent", plan + "```yaml\nscenario_count: 3\n```\n", cases=cases)
        self.fails("conformance_metadata_consistent", "scenario_count=2", plan + metadata(2), cases=cases)
        self.fails("conformance_metadata_consistent", "jira_key", plan + metadata(3), cases=cases, jira_key="Y-1")


if __name__ == "__main__":
    unittest.main()
