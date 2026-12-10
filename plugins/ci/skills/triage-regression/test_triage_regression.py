#!/usr/bin/env python3
"""Tests for triage_regression payload building."""
import io
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import triage_regression as tr  # noqa: E402


class TestResolvedForwarding(unittest.TestCase):

    def test_resolved_time_uses_offset_not_z(self):
        mgr = tr.TriageManager([33639], "token", "https://redhat.atlassian.net/browse/OCPBUGS-1",
                               "product", None, 456)
        mgr._resolved = {"Time": "2026-10-07T18:07:00Z", "Valid": True}
        mgr._resolution_reason = "jira-progression"
        payload = mgr._build_payload()
        self.assertEqual(payload["resolved"]["Time"], "2026-10-07T18:07:00+00:00")
        self.assertIs(payload["resolved"]["Valid"], True)
        self.assertEqual(payload["resolution_reason"], "jira-progression")

    def test_resolved_none_passthrough(self):
        mgr = tr.TriageManager([33639], "token", "https://redhat.atlassian.net/browse/OCPBUGS-1",
                               "product", None, 456)
        mgr._resolved = None
        payload = mgr._build_payload()
        self.assertNotIn("resolved", payload)
        self.assertIsNone(tr.normalize_resolved(None))

    def test_normalize_leaves_offset_form_alone(self):
        original = {"Time": "2026-10-07T18:07:00+00:00", "Valid": True}
        result = tr.normalize_resolved(original)
        self.assertEqual(result, original)
        self.assertIsNot(result, original)


COMPONENTS = {
    1: "Etcd",
    2: "Networking / ovn-kubernetes",
    3: "Networking / router",
    4: None,  # lookup failed
}
URL = "https://redhat.atlassian.net/browse/OCPBUGS-1"


class GuardedManager(tr.TriageManager):
    """TriageManager with the network replaced by in-memory fakes."""

    def __init__(self, *args, existing=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.existing = existing
        self.sent = []
        self.lookups = []

    def _fetch_regression_component(self, regression_id):
        self.lookups.append(regression_id)
        return COMPONENTS[regression_id]

    def _fetch_existing_triage(self):
        return self.existing

    def _send(self, req, operation):
        self.sent.append(req)
        return {'success': True, 'operation': operation, 'regression_ids': self.regression_ids,
                'added_regression_ids': self._added_ids}


def existing_triage(ids):
    return {'url': URL, 'type': 'product', 'description': 'd', 'regressions': [{'id': i} for i in ids]}


class TestExcludedComponents(unittest.TestCase):

    def run_quiet(self, fn):
        with redirect_stderr(io.StringIO()):
            return fn()

    def test_parse_merges_and_deduplicates(self):
        self.assertEqual(tr.parse_excluded_components(None, ""), [])
        self.assertEqual(
            tr.parse_excluded_components(" ovn-kubernetes, Networking / router ,", "OVN-Kubernetes,Etcd"),
            ["ovn-kubernetes", "Networking / router", "Etcd"])

    def test_no_exclusions_means_no_lookups(self):
        mgr = GuardedManager([2], "token", URL, "product")
        self.assertTrue(mgr.create()['success'])
        self.assertEqual(mgr.lookups, [])
        self.assertEqual(len(mgr.sent), 1)

    def test_create_refuses_whole_write_for_excluded_regression(self):
        mgr = GuardedManager([1, 2], "token", URL, "product", excluded_components=["ovn-kubernetes"])
        result = mgr.create()
        self.assertFalse(result['success'])
        self.assertIn("2 (Networking / ovn-kubernetes)", result['error'])
        self.assertNotIn("1 (", result['error'])
        self.assertEqual(mgr.sent, [])

    def test_create_allows_other_components(self):
        mgr = GuardedManager([1, 3], "token", URL, "product", excluded_components=["ovn-kubernetes"])
        result = mgr.create()
        self.assertTrue(result['success'])
        self.assertEqual(result['added_regression_ids'], [1, 3])

    def test_segment_filter_covers_every_subcomponent(self):
        mgr = GuardedManager([3], "token", URL, "product", excluded_components=["networking"])
        self.assertFalse(mgr.create()['success'])

    def test_failed_lookup_fails_closed(self):
        mgr = GuardedManager([4], "token", URL, "product", excluded_components=["ovn-kubernetes"])
        result = mgr.create()
        self.assertFalse(result['success'])
        self.assertIn("4 (component unknown)", result['error'])
        self.assertEqual(mgr.sent, [])

    def test_update_checks_only_added_ids_and_keeps_existing_members(self):
        mgr = GuardedManager([1, 2], "token", triage_id=7, excluded_components=["ovn-kubernetes"],
                             existing=existing_triage([2, 3]))
        result = mgr.update()
        self.assertTrue(result['success'])
        self.assertEqual(mgr.lookups, [1])
        self.assertEqual(result['regression_ids'], [1, 2, 3])
        self.assertEqual(result['added_regression_ids'], [1])

    def test_update_refuses_adding_excluded_regression(self):
        mgr = GuardedManager([1, 2], "token", triage_id=7, excluded_components=["ovn-kubernetes"],
                             existing=existing_triage([3]))
        result = mgr.update()
        self.assertFalse(result['success'])
        self.assertEqual(mgr.sent, [])

    def test_lookup_reads_component_from_public_api(self):
        mgr = tr.TriageManager([2], "token", URL, "product", excluded_components=["ovn-kubernetes"])
        body = io.BytesIO(b'{"id": 2, "component": "Networking / ovn-kubernetes"}')
        body.__enter__ = lambda *a: body
        body.__exit__ = lambda *a: False
        with mock.patch.object(tr.urllib.request, 'urlopen', return_value=body) as urlopen:
            self.assertEqual(mgr._fetch_regression_component(2), "Networking / ovn-kubernetes")
        req = urlopen.call_args[0][0]
        self.assertTrue(req.full_url.endswith("/regressions/2"))
        self.assertIsNone(req.get_header("Authorization"))

    def test_lookup_treats_blank_component_as_unknown(self):
        mgr = tr.TriageManager([2], "token", URL, "product", excluded_components=["x"])
        for payload in (b'{"component": ""}', b'{"error": "nope"}', b'[]'):
            body = io.BytesIO(payload)
            body.__enter__ = lambda *a, b=body: b
            body.__exit__ = lambda *a: False
            with mock.patch.object(tr.urllib.request, 'urlopen', return_value=body):
                self.assertIsNone(self.run_quiet(lambda: mgr._fetch_regression_component(2)))


class TestCommandLine(unittest.TestCase):

    def run_main(self, argv, env=None):
        out = io.StringIO()
        with mock.patch.object(sys, 'argv', ['triage_regression.py'] + argv), \
                mock.patch.dict(os.environ, env or {}, clear=False), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = tr.main()
        return rc, out.getvalue()

    def test_capabilities_needs_no_token(self):
        rc, out = self.run_main(['--capabilities'])
        self.assertEqual(rc, 0)
        self.assertIn('"exclude_components": true', out)

    def test_flag_adds_to_environment_list(self):
        captured = {}

        class Recorder(GuardedManager):
            def __init__(self, *args, **kwargs):
                captured['excluded'] = args[6]
                super().__init__(*args, **kwargs)

        with mock.patch.object(tr, 'TriageManager', Recorder):
            rc, _ = self.run_main(['2', '--token', 't', '--url', URL, '--type', 'product',
                                   '--exclude-components', 'Etcd'],
                                  env={tr.EXCLUDE_COMPONENTS_ENV: 'ovn-kubernetes'})
        self.assertEqual(captured['excluded'], ['ovn-kubernetes', 'Etcd'])
        self.assertEqual(rc, 1)


if __name__ == '__main__':
    unittest.main()
