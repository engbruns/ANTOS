import argparse
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import antos
import antos_core
import antos_integrations
import antos_research
import antos_web


class IntegrationContracts(unittest.TestCase):
    def test_nightmare_does_not_implicitly_start_a_second_executor(self):
        parser = argparse.ArgumentParser()
        antos.approval_flags(parser)
        job = {'mode': 'nightmare'}
        antos.apply_approval(job, parser.parse_args([]))
        self.assertFalse(job['auto_resume'])
        antos.apply_approval(job, parser.parse_args(['--auto-resume']))
        self.assertTrue(job['auto_resume'])

    def test_automatic_selection_excludes_model_and_arbitrary_input(self):
        job = {'id': 'research', 'tasks': [{'id': 'first', 'research': {'paths': ['tool.py']}}]}
        actual = antos_core.validate_job(job)
        self.assertEqual(actual['tasks'][0]['research_provider'], 'Graphify')
        self.assertEqual(actual['tasks'][0]['routes'], [{'provider': 'tool', 'operation': 'research'}])
        job['tasks'][0]['prompt'] = 'Send arbitrary source'
        with self.assertRaisesRegex(ValueError, 'typed inputs'):
            antos_core.validate_job(job)

    def test_public_web_dispatch_requires_explicit_approval(self):
        task = {'research_provider': 'Scrapling', 'research': {'url': 'https://example.com', 'selector': 'h1'}}
        with patch('antos_research.web_process') as worker:
            result = antos_research.execute({}, task, {}, Path.cwd())
        self.assertEqual(result['fault'], 'public_research_approval_required')
        worker.assert_not_called()

    def test_report_requires_and_retains_every_verified_predecessor(self):
        graph = {'provider':'Graphify', 'tests':['tools/test_project.py'],
                 'executed_tests':[{'file':'tools/test_project.py','exit':0,'executed':1}]}
        pages = {'provider':'Scrapling', 'pages':[{'items':['public item'],'rendering':'static'}], 'item_count':1}
        docs = {'provider':'Context7', 'version_confirmed':True,'version_requested':'1.2.3','library':'/org/lib',
                'text_untrusted':'t' * 12000}
        with self.assertRaisesRegex(ValueError, 'combined_report_missing_verified_inputs'):
            antos_research.create_report({'graph':graph,'pages':pages}, ['graph','pages','docs'])
        result = antos_research.create_report({'graph':graph,'pages':pages,'docs':docs}, ['graph','pages','docs'])
        self.assertEqual(result['verified_versioned_docs'], 1)
        self.assertEqual(result['documentation']['docs']['version'], '1.2.3')
        self.assertEqual(result['executed_tests'], graph['executed_tests'])

    def test_explicit_expected_is_preserved_for_a_typed_tool(self):
        job = antos_core.validate_job({'id':'explicit-result','tasks':[{'id':'work','research':{'paths':['code.py']},
                                      'expected':{'provider':'Graphify','tests':[]}}]})
        self.assertEqual(job['tasks'][0]['expected'], {'provider':'Graphify','tests':[]})

    def test_context7_waits_after_429_and_never_relabels_a_version(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch('antos_integrations.context7_get', side_effect=antos_integrations.IntegrationBlocked(
                    'context7_http_429', retry_after_seconds=720)) as read:
                with self.assertRaisesRegex(ValueError, 'context7_http_429'):
                    antos_integrations.docs('/pallets/flask', '3.1.2', 'testing', folder, approved=True)
                with self.assertRaisesRegex(ValueError, 'context7_rate_limit_wait'):
                    antos_integrations.docs('/pallets/flask', '3.1.2', 'testing', folder, approved=True)
                self.assertEqual(read.call_count, 1)
            with patch('antos_integrations.context7_get', return_value=(b'Source: https://host.invalid/v4.0.0/docs', None)):
                result = antos_integrations.docs('/pallets/flask', '3.1.2', 'testing', folder, approved=True,
                                                 key='ctx7sk-test-stub')
                self.assertFalse(result['version_confirmed'])

    def test_public_navigation_rejects_private_or_other_origins_and_secrets(self):
        for url in ('http://example.com', 'https://127.0.0.1/', 'https://subject.example/?auth=data',
                    'https://example.test@private.test/', 'https://other.test/next'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                antos_web.checked_url(url, 'subject.example')
        self.assertEqual(antos_web.checked_url('https://subject.example/page/2/', 'subject.example').hostname,
                         'subject.example')
