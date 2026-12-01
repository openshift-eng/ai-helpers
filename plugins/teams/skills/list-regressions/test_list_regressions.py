#!/usr/bin/env python3
"""Tests for list_regressions component exclusion."""
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import list_regressions as lr  # noqa: E402


def reg(rid, component, closed=None, triages=None):
    return {'id': rid, 'component': component, 'closed': closed, 'triages': triages or []}


def api_reg(rid, component, active=True, triages=None):
    closed = {'Time': '0001-01-01T00:00:00Z', 'Valid': False} if active else {'Time': '2026-01-05T00:00:00Z', 'Valid': True}
    return {
        'id': rid, 'component': component, 'test_name': 'test %d' % rid,
        'opened': '2026-01-01T00:00:00Z', 'closed': closed, 'triages': triages or [],
        'views': [{'view_name': '5.1-main', 'opened_at': '2026-01-01T00:00:00Z', 'closed_at': closed, 'active': active}],
    }


class TestExcludeComponents(unittest.TestCase):

    def run_filter(self, data, excluded):
        with redirect_stderr(io.StringIO()):
            return lr.exclude_components(data, excluded)

    def test_no_exclusions_is_a_noop(self):
        data = [reg(1, 'Etcd')]
        self.assertEqual(self.run_filter(data, None), (data, {}))
        self.assertEqual(self.run_filter(data, []), (data, {}))

    def test_segment_and_full_name_match_case_insensitively(self):
        data = [reg(1, 'Networking / ovn-kubernetes'), reg(2, 'Networking / router'), reg(3, 'Etcd')]
        retained, _ = self.run_filter(data, ['OVN-Kubernetes'])
        self.assertEqual([r['id'] for r in retained], [2, 3])
        retained, _ = self.run_filter(data, ['networking / router'])
        self.assertEqual([r['id'] for r in retained], [1, 3])
        retained, _ = self.run_filter(data, ['Networking'])
        self.assertEqual([r['id'] for r in retained], [3])

    def test_counts_per_filter(self):
        data = [
            reg(1, 'Networking / ovn-kubernetes'),
            reg(2, 'Networking / ovn-kubernetes', triages=[{'id': 9}]),
            reg(3, 'Networking / ovn-kubernetes', closed='2026-01-01T00:00:00Z'),
            reg(4, 'Etcd'),
        ]
        retained, counts = self.run_filter(data, ['ovn-kubernetes', 'Networking', 'Nope'])
        self.assertEqual([r['id'] for r in retained], [4])
        expected = {'total': 3, 'open': 2, 'open_untriaged': 1}
        self.assertEqual(counts['ovn-kubernetes'], expected)
        self.assertEqual(counts['Networking'], expected)
        self.assertEqual(counts['Nope'], {'total': 0, 'open': 0, 'open_untriaged': 0})


class TestMain(unittest.TestCase):

    def run_main(self, argv, api_data):
        out = io.StringIO()
        with mock.patch.object(lr, 'fetch_regressions', return_value=api_data), \
                mock.patch.object(sys, 'argv', ['list_regressions.py'] + argv), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = lr.main()
        return rc, out.getvalue()

    def test_exclusion_wins_over_include_and_summaries_use_retained_rows(self):
        api_data = [
            api_reg(1, 'Networking / ovn-kubernetes'),
            api_reg(2, 'Networking / router'),
            api_reg(3, 'Networking / ovn-kubernetes', active=False),
            api_reg(4, 'Etcd'),
        ]
        rc, out = self.run_main(['--view', '5.1-main', '--components', 'Networking',
                                 '--exclude-components', 'ovn-kubernetes'], api_data)
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(list(data['components']), ['Networking / router'])
        self.assertEqual(data['summary']['total'], 1)
        self.assertEqual(data['excluded_components'],
                         {'ovn-kubernetes': {'total': 2, 'open': 1, 'open_untriaged': 1}})

    def test_output_unchanged_without_the_flag(self):
        rc, out = self.run_main(['--view', '5.1-main'], [api_reg(1, 'Etcd')])
        self.assertEqual(rc, 0)
        self.assertNotIn('excluded_components', json.loads(out))

    def test_error_payload_is_not_an_empty_inventory(self):
        rc, out = self.run_main(['--view', '5.1-main', '--exclude-components', 'Etcd'], {'error': 'boom'})
        self.assertEqual(rc, 1)
        self.assertEqual(out, '')


if __name__ == '__main__':
    unittest.main()
