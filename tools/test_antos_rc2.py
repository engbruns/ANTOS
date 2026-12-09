from datetime import datetime, timezone
import base64
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import antos
import antos_alarm as alarm
import antos_core as core
import antos_graphify as graphs
import antos_gate as gate


def quota(now, *, reset=1000, used=5, week=12, stale=False):
    return {'codex': {'buckets': {'codex': {
        'primary': {'usedPercent': used, 'resetsAt': reset, 'windowDurationMins': 300},
        'secondary': {'usedPercent': week, 'resetsAt': 5000, 'windowDurationMins': 10080}}}},
        'measured_at': datetime.fromtimestamp(now - (180 if stale else 0), timezone.utc).isoformat()}


class NightmareTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dbpath = Path(self.tmp.name) / 'jobs.sqlite3'
        self.connection = core.database(self.dbpath)
        self.db = self.connection.__enter__()
        self.addCleanup(self.connection.__exit__, None, None, None)

    def submit(self, **kwargs):
        spec = core.validate_job({'id': 'test', 'project': self.tmp.name, 'mode': 'nightmare',
            'tasks': [{'id': 'answer', 'prompt': 'Return OK', 'expected': 'OK', 'escalation_reason': 'Exercise the bounded test route',
                       'routes': [{'provider': 'codex', 'model': 'gpt-example', 'effort': 'ultra'}]}]} | kwargs)
        spec.update(codex_approved=True, auto_resume=True)
        key='ssh-ed25519 ' + base64.b64encode(b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20' + bytes(range(32))).decode()
        (Path(self.tmp.name)/'result.txt').write_text('fixture',encoding='utf-8')
        spec['acceptance']={'reviewer':'reviewer','executor':'implementer','public_key':key,'requirements':[
            {'id':'C1','source':'Return expected answer','criterion':'Verify result independently','method':'task',
             'task':'answer','required':True,'paths':['result.txt']}]}
        with self.db:
            gate.trust(self.db,'reviewer',key)
        core.submit(self.db,spec,approved_scope=(b'Return expected answer',{'C1':['L1']}))
        return spec

    def test_alarm_armed_before_first_dispatch_and_closed_on_success(self):
        spec = self.submit()
        self.assertIsNone(spec['max_windows'])
        self.assertIsNone(spec['total_cap_pp'])
        path = self.dbpath
        def execute(job, task, route, deps):
            # Read through a separate connection to prove the alarm is durable.
            with alarm.database(path) as independent:
                self.assertEqual(alarm.read(independent, 'test')['due'], 1300)
            self.assertEqual(route['effort'], 'ultra')
            return {'answer': 'OK'}
        result = antos.tick(self.db, 'test', get_quota=lambda: quota(100), executor=execute, now=100)
        self.assertEqual(result['status'], 'in_review')
        self.assertEqual(result['alarm']['state'], 'armed')
        self.assertEqual(result['alarm']['due'], 1300)

    def test_restart_and_rearm_before_resumed_dispatch(self):
        self.submit()
        worker = Mock()
        waiting = antos.tick(self.db, 'test', get_quota=lambda: quota(100, used=100), executor=worker, now=100)
        self.assertEqual(waiting['status'], 'waiting_for_quota')
        worker.assert_not_called()
        self.assertEqual(waiting['alarm']['due'], 1300)
        with core.database(self.dbpath) as restarted:
            def execute(job, task, route, deps):
                with alarm.database(self.dbpath) as independent:
                    self.assertEqual(alarm.read(independent, 'test')['due'], 3300)
                return {'answer': 'OK'}
            done = antos.tick(restarted, 'test', get_quota=lambda: quota(1300, reset=3000), executor=execute, now=1300)
            self.assertEqual(done['status'], 'in_review')
            self.assertEqual(done['alarm']['generation'], 2)
        states = [r['kind'] for r in self.db.execute('SELECT kind FROM alarm_events ORDER BY id')]
        self.assertEqual(states, ['armed', 'rearmed'])

    def test_already_completed_skips_quota_and_does_not_arm(self):
        self.submit()
        with self.db:
            self.db.execute("UPDATE tasks SET status='done', verified=1 WHERE job='test'")
        read = Mock()
        result = antos.tick(self.db, 'test', get_quota=read, executor=Mock(), now=100)
        self.assertEqual(result['status'], 'in_review')
        read.assert_not_called()
        self.assertIsNone(result['alarm'])

    def test_duplicate_wakeup_and_shift_only_update_one_record(self):
        def sample():
            return {'hours': {'usedPercent': 0, 'resetsAt': 1000}, 'week': {'usedPercent': 0, 'resetsAt': 5000}}
        alarm.refresh(self.db, 'test', 100, sample)
        with alarm.database(self.dbpath) as other:
            def crossed():
                alarm.refresh(other, 'test', 1300, lambda: sample() | {'hours': {'usedPercent': 0, 'resetsAt': 2000}})
                return sample() | {'hours': {'usedPercent': 0, 'resetsAt': 2010}}
            result, changed = alarm.refresh(self.db, 'test', 1300, crossed)
        self.assertFalse(changed)
        self.assertEqual(result['generation'], 2)
        self.assertEqual(result['due'], 2300)

    def test_unavailable_quota_backoff_is_bounded(self):
        self.submit()
        run = Mock()
        at = 100
        for _ in range(5):
            record = antos.tick(self.db, 'test', get_quota=lambda: quota(at, reset=20000, stale=True), executor=run, now=at)
            at = record['next_check'] or at
        self.assertEqual(record['status'], 'blocked')
        self.assertIsNone(record['alarm']['due'])
        run.assert_not_called()

    def test_weekly_near_limit_defers_until_week_reset_and_cancels(self):
        self.submit()
        run = Mock()
        result = antos.tick(self.db, 'test', get_quota=lambda: quota(100, week=99), executor=run, now=100)
        self.assertEqual(result['reason'], 'weekly_window_exhausted')
        self.assertEqual(result['alarm']['due'], 5300)
        antos.status(self.db, 'test', 'cancelled', 'requested', now=101)
        result = antos.tick(self.db, 'test', get_quota=Mock(), executor=run, now=5300)
        self.assertEqual(result['alarm']['state'], 'closed')
        run.assert_not_called()

    def test_explicit_windows_and_other_modes_keep_their_limits(self):
        result = self.submit(max_windows=46, total_cap_pp=120)
        self.assertEqual(result['max_windows'], 46)
        for mode in ('low', 'medium', 'high'):
            with self.assertRaises(ValueError):
                core.validate_job(result | {'mode': mode, 'max_windows': 1, 'total_cap_pp': 1})


class GraphifyRc2Tests(unittest.TestCase):
    def test_cache_reuses_graph_and_invalidates_on_content_only_edit(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            files = {'a.py': b'import b', 'b.py': b'1', 'tests/test_a.py': b'import a'}
            def extraction(python, data):
                adjacent = ['b.py', 'tests/test_a.py'] if data['a.py'] == b'import b' else ['tests/test_a.py']
                return {'focus': {'a.py': {'neighbor_count': len(adjacent), 'neighbors': adjacent},
                                  'b.py': {'neighbor_count': 0, 'neighbors': []},
                                  'tests/test_a.py': {'neighbor_count': 0, 'neighbors': []}}}
            with patch.object(graphs, 'source_snapshot', return_value=files), patch.object(graphs, 'extract', side_effect=extraction) as installed:
                one = graphs.inspect(root, sys.executable, ['a.py'], cache=root / 'cache')
                two = graphs.inspect(root, sys.executable, ['a.py'], cache=root / 'cache')
                files['a.py'] = b'x=123456'
                three = graphs.inspect(root, sys.executable, ['a.py'], cache=root / 'cache')
            self.assertEqual((one['cache'], two['cache'], three['cache']), ('rebuilt', 'hit', 'rebuilt'))
            self.assertEqual(one['tests'], ['tests/test_a.py'])
            self.assertIn('b.py', one['direct'])
            self.assertNotIn('b.py', three['direct'])
            self.assertEqual(installed.call_count, 2)

    def test_graph_conflicts_are_conservative_and_missing_dependency_degrades(self):
        first = {'writes': ['a.py'], 'graph_context': {'neighbor_paths': ['b.py']}}
        self.assertTrue(core.conflict(first, {'writes': ['b.py']}))
        self.assertFalse(core.conflict(first, {'writes': ['c.py']}))
        with patch.object(graphs, 'scope_for_tasks', side_effect=FileNotFoundError):
            self.assertEqual(antos.graph_scout({}, 'missing', 'cache')['action'], 'ordinary_scout')


if __name__ == '__main__':
    unittest.main()
