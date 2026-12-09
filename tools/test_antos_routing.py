import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

import antos
import antos_core as core
import antos_diagnostics as diagnostics
import antos_models
import runtime
import sqlite3


class RoutingTests(unittest.TestCase):
    def test_profiles_use_the_controller_model_contract(self):
        for name, expected in antos_models.MODELS.items():
            path = Path(__file__).resolve().parents[1] / 'agents' / (name + '.toml')
            config = tomllib.loads(path.read_text(encoding='utf-8'))
            self.assertEqual((config['model'],config['model_reasoning_effort']),expected)

    def test_nightmare_escalation_does_not_inherit_or_skip_justification(self):
        route = {'provider':'codex','role':'sol-xhigh'}
        task = {'id':'expensive','complexity':3}
        self.assertFalse(core.permitted({'mode':'nightmare'},task,route,[]))
        task['escalation_reason'] = 'Complex conflict between concurrent writes'
        self.assertTrue(core.permitted({'mode':'nightmare'},task,route,[]))
        self.assertEqual(antos_models.choice(task,route)['requested_effort'],'xhigh')

    def test_unavailable_selection_never_dispatches(self):
        route = {'provider':'codex','model':'gpt-6-luna','effort':'ultra'}
        with patch('antos.native_capture.model_catalog',return_value={'gpt-6-luna':{'low','medium'}}):
            with patch('antos.operations.dispatch') as dispatch:
                result = antos.execute({}, {}, route, {})
        self.assertEqual(result['fault'],'model_unavailable')
        self.assertTrue(result['metrics']['confirmed_no_dispatch'])
        dispatch.assert_not_called()

    def test_context_retains_project_isolation(self):
        with sqlite3.connect(':memory:') as db:
            db.execute('CREATE TABLE memory(project TEXT,key TEXT,body TEXT,source TEXT,updated_at TEXT,PRIMARY KEY(project,key))')
            runtime.remember(db,'one','contract','public context')
            runtime.remember(db,'two','contract','other project')
            result = diagnostics.context(db,'one','contract')
            self.assertIn('public context',result)
            self.assertNotIn('other project',result)
