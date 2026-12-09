import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import job_cron_scheduler as jcs


def write_yaml(tmpdir, name, content):
    path = os.path.join(tmpdir, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


class TestJobToCron(unittest.TestCase):
    def test_deterministic(self):
        self.assertEqual(
            jcs.job_to_cron("e2e-aws-ovn", "file.yaml"),
            jcs.job_to_cron("e2e-aws-ovn", "file.yaml"),
        )

    def test_requires_job_name(self):
        with self.assertRaises(ValueError):
            jcs.job_to_cron("")


class TestProcessYamlFile(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def test_simple_update(self):
        cron_before = "0 12 * * 1"
        path = write_yaml(
            self.tmpdir,
            "simple.yaml",
            "tests:\n"
            "- as: e2e-aws-ovn\n"
            f"  cron: '{cron_before}'\n",
        )
        expected_new = jcs.job_to_cron("e2e-aws-ovn", "simple.yaml")
        updates = jcs.process_yaml_file(path, "aws", dry_run=False)

        with open(path, encoding="utf-8") as f:
            content = f.read()

        if expected_new == cron_before:
            self.assertEqual(updates, 0)
            self.assertIn(cron_before, content)
        else:
            self.assertEqual(updates, 1)
            self.assertIn(expected_new, content)
            self.assertNotIn(cron_before, content)

    def test_anchor_merge_inheritance_is_rejected_on_dry_run(self):
        # Reproduces the PR review bug: editing an anchored job's cron also
        # changes jobs that inherit it via `<<: *base`, even when those jobs
        # are skipped (certificate/rotation, here) or do not match the
        # requested pattern (gcp-weekly, here). This must be caught before
        # anything is written, including under --dry-run.
        path = write_yaml(
            self.tmpdir,
            "anchors.yaml",
            "tests:\n"
            "- &base\n"
            "  as: aws-weekly\n"
            "  cron: '0 12 * * 1'\n"
            "- <<: *base\n"
            "  as: aws-cert-rotation\n"
            "- <<: *base\n"
            "  as: gcp-weekly\n",
        )

        with self.assertRaises(RuntimeError):
            jcs.process_yaml_file(path, "aws", dry_run=True)

        with open(path, encoding="utf-8") as f:
            content = f.read()
        self.assertIn("0 12 * * 1", content)

    def test_anchor_merge_inheritance_is_rejected_on_apply(self):
        path = write_yaml(
            self.tmpdir,
            "anchors2.yaml",
            "tests:\n"
            "- &base\n"
            "  as: aws-weekly\n"
            "  cron: '0 12 * * 1'\n"
            "- <<: *base\n"
            "  as: gcp-weekly\n",
        )

        with self.assertRaises(RuntimeError):
            jcs.process_yaml_file(path, "aws", dry_run=False)

        with open(path, encoding="utf-8") as f:
            content = f.read()
        self.assertIn("0 12 * * 1", content)


if __name__ == "__main__":
    unittest.main()
