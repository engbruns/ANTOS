from datetime import datetime, timezone
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import antos
import antos_core as core
import antos_graphify
import antos_native


def quota(hours_reset, *, measured="2026-12-01T00:00:00+00:00"):
    return {"hours": {"usedPercent": 5, "windowDurationMins": 300, "resetsAt": hours_reset},
            "week": {"usedPercent": 30, "windowDurationMins": 10080, "resetsAt": 50000},
            "measured_at": measured}


class ReleaseCandidateTests(unittest.TestCase):
    def test_reset_gate_requires_grace_and_a_reported_new_window(self):
        job = {"cap_pp": 10, "week_cap_pp": 3, "max_windows": 2, "reserve_pp": 1,
               "policy": "multi_window", "after_window_reset": 1000, "reset_grace_seconds": 300}
        budget = core.budget([])
        self.assertEqual(core.gate(job, budget, quota(1000), 2, 900, weekly_upper=1),
                         ("waiting_for_quota", "waiting_for_window_reset", 1300))
        self.assertEqual(core.gate(job, budget, quota(2500, measured=None), 2, 1300, weekly_upper=1)[1],
                         "quota_unknown")
        self.assertEqual(core.gate(job, budget, quota(2500), 2, 1300, weekly_upper=1)[0], "ready")
        self.assertEqual(core.gate(job, budget | {"windows": {1000, 2500}}, quota(4000), 2, 2600,
                                   weekly_upper=1)[1], "approved_windows_exhausted")

    def test_deadline_never_starts_an_executor(self):
        with tempfile.TemporaryDirectory() as tmp, core.database(Path(tmp) / 'jobs.sqlite3') as db:
            raw = {"id": "expiry", "project": tmp, "not_before": 90, "expires_at": 120,
                   "tasks": [{"id": "count", "input": [1, 2], "expected": 2,
                              "routes": [{"provider": "tool", "operation": "count"}]}]}
            core.submit(db, core.validate_job(raw))
            executor = Mock()
            result = antos.tick(db, 'expiry', now=120, executor=executor)
            self.assertEqual(result['reason'], 'approved_time_exhausted')
            executor.assert_not_called()

    def test_small_reset_revision_inside_same_window_does_not_spend_a_window(self):
        at = lambda stamp: datetime.fromtimestamp(stamp, timezone.utc).isoformat()
        before = quota(19000, measured=at(1000))
        after = quota(19006, measured=at(1006))
        self.assertEqual(core.account_delta(before, after), {'hours': 0, 'week': 0})
        self.assertIsNone(core.account_delta(before, quota(19006, measured=at(19002))))
        with tempfile.TemporaryDirectory() as tmp, core.database(Path(tmp) / 'jobs.sqlite3') as db:
            core.tracked_budget(db, 'one', [], before, 1000)
            budget = core.tracked_budget(db, 'one', [], after, 1006)
            self.assertEqual(budget['windows'], {19000})
            self.assertEqual(budget['current_hours_window'], 19000)

    def test_live_metadata_must_include_a_fresh_timestamp(self):
        wrapper = lambda: {"codex": {"buckets": {"codex": {"primary": {}, "secondary": {}}}}}
        self.assertIsNone(antos.take_snapshot(wrapper, require_timestamp=True))
        value = wrapper() | {'measured_at': datetime.fromtimestamp(100, timezone.utc).isoformat()}
        self.assertIsNone(antos.take_snapshot(lambda: value, now=221, require_timestamp=True))
        self.assertIsNotNone(antos.take_snapshot(lambda: value, now=205, require_timestamp=True))

    def test_scoring_uses_evidence_and_keeps_deterministic_operations_first(self):
        with tempfile.TemporaryDirectory() as tmp, core.database(Path(tmp) / 'jobs.sqlite3') as db:
            job = {'profile': 'test', 'features': {'recruitment': True, 'memory': True}}
            task = {'complexity': 1, 'group': 'data'}
            local = {'provider': 'ollama', 'model': 'small'}
            codex = {'provider': 'codex', 'role': 'sol'}
            deterministic = {'provider': 'tool', 'operation': 'count'}
            def score(route):
                return antos.priority(db, job, task, route, 100)
            self.assertLess(score(local), score(codex))
            for i in range(6):
                for route, reward in ((local, 0), (codex, 1)):
                    key = core.route_key(route)
                    evidence = hashlib.sha256(f'{i}-{key}'.encode()).hexdigest()
                    db.execute('INSERT INTO outcomes VALUES (?,?,?,?,?,?)', ('test', key, 'data', evidence, 100, reward))
            self.assertLess(score(codex), score(local))
            self.assertLess(score(deterministic), score(codex))

    def test_windows_command_uses_the_server_default_output_cap(self):
        root = Path.cwd()
        client = Mock()
        with patch.object(antos_native.os, 'name', 'nt'):
            antos_native.sandbox_command(client, root, ['python', '-V'], 3000, 1024)
        name, options = client.request.call_args.args
        self.assertEqual(name, 'command/exec')
        self.assertNotIn('outputBytesCap', options)
        self.assertFalse(options['sandboxPolicy']['networkAccess'])

    def test_graphify_reports_only_cross_file_edges_in_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = {'nodes': [{'id': 1, 'source_file': str(root / 'a.py')}, {'id': 2, 'source_file': 'b.py'},
                              {'id': 3, 'source_file': 'outside.py'}],
                    'links': [{'source': 1, 'target': 2}, {'source': 2, 'target': 1},
                              {'source': 3, 'target': 2}]}
            report = antos_graphify.summarize(data, root, {'a.py', 'b.py'}, ['a.py'])
            self.assertEqual(report['cross_file_relationships'], 1)
            self.assertEqual(report['focus']['a.py']['neighbors'], ['b.py'])
            self.assertEqual(report['files_in_graph'], 2)


if __name__ == '__main__':
    unittest.main()
