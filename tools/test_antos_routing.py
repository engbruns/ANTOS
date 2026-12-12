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

    def test_family_resolution_preserves_effort_and_avoids_latest_by_default(self):
        catalog = {'gpt-6-sol': {'medium'}, 'gpt-6.1-sol': {'medium'},
                   'gpt-6.2-sol': {'medium','high'}, 'gpt-6-luna': {'medium'},
                   'gpt-7-sol': {'medium'}}
        route = {'provider':'codex','role':'sol'}
        resolved = antos_models.resolve_route(route, catalog)
        self.assertEqual(antos_models.selection(resolved), ('gpt-6-sol','medium'))
        self.assertFalse(antos_models.costly(resolved))
        self.assertNotEqual(core.cohort({'group':'analysis','complexity':1,'depends_on':[]}, resolved),
                            core.cohort({'group':'analysis','complexity':1,'depends_on':[]}, route))
        strong = antos_models.resolve_route(route, catalog, lambda model, effort: .9 if model == 'gpt-6.1-sol' else .5)
        self.assertEqual(antos_models.selection(strong), ('gpt-6.1-sol','medium'))
        self.assertEqual(antos_models.selection(antos_models.resolve_route({'provider':'codex','role':'sol-high'}, catalog)),
                         ('gpt-6.2-sol','high'))
        with self.assertRaisesRegex(ValueError, 'model_family_unavailable'):
            antos_models.resolve_route({'provider':'codex','role':'sol-xhigh'}, catalog)

    def test_explicit_version_and_adaptive_guidance(self):
        explicit = {'provider':'codex','model':'gpt-6.2-sol','effort':'medium'}
        self.assertEqual(antos_models.resolve_route(explicit, {'gpt-6-sol':{'medium'},'gpt-6.2-sol':{'medium'}}), explicit)
        self.assertEqual(antos_models.guidance({'provider':'codex','role':'astra-high'}), '')
        self.assertLess(len(antos_models.guidance({'provider':'codex','role':'sol'})),
                        len(antos_models.guidance({'provider':'codex','role':'luna'})))
        self.assertEqual(antos_models.guidance({'provider':'nvidia'}), '')
        self.assertTrue(antos_models.costly({'provider':'codex','model':'gpt-6-astra','effort':'low'}))

    def test_resolved_version_is_explicit_in_controller_dispatch(self):
        with patch('antos.native_capture.model_catalog', return_value={'gpt-6-sol':{'medium'}}), \
                patch('antos.runtime.connect', return_value=sqlite3.connect(':memory:')), \
                patch('antos.operations.dispatch', return_value={'success':True,'answer':'OK'}) as dispatch:
            result = antos.execute({'model_policy':'family','guidance_policy':'adaptive','project':'.'},
                                   {'prompt':'Return OK','group':'analysis','complexity':1},
                                   {'provider':'codex','role':'sol','timeout':30}, {})
        self.assertEqual(result['answer'], 'OK')
        self.assertEqual(dispatch.call_args.kwargs['selection'], ('gpt-6-sol','medium'))
        self.assertEqual(result['metrics']['guidance_level'], 'balanced')

    def test_runtime_resolution_cannot_be_forged_in_job(self):
        with self.assertRaisesRegex(ValueError, 'Runtime model resolution'):
            core.validate_job({'id':'sample','tasks':[{'id':'a','expected':'OK',
                'routes':[{'provider':'codex','role':'luna','_resolved_model':'gpt-6.2-astra','_resolved_effort':'high'}]}]})


    def test_version_evidence_uses_exclusive_quota_when_available(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder, core.database(Path(folder) / "routes.sqlite3") as db:
            task = {"id":"stage","group":"analysis","complexity":1}
            route = {"provider":"codex","role":"sol"}
            for index, (model, cost) in enumerate((("gpt-6-sol", 20), ("gpt-6.1-sol", .1))):
                selected = antos_models.resolve_route(route, {model:{"medium"}})
                job = {"id":"job-"+str(index),"profile":"test"}
                core.reinforce(db,job,task,"codex:sol",True,1000,1,
                               {"actual_model":model,"actual_effort":"medium",
                                "exclusive_account_delta_pp":{"hours":cost},
                                "usage":{"input_tokens":100,"output_tokens":20}},
                               selected_route=selected)
            rows = {r["route"]:r["reward"] for r in db.execute(
                "SELECT route,reward FROM outcomes WHERE route LIKE 'codex:version:%'")}
            self.assertGreater(rows["codex:version:sol:gpt-6.1-sol:medium"],
                               rows["codex:version:sol:gpt-6-sol:medium"])
            self.assertEqual(len(rows),2)
