from pathlib import Path
import json
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import antos as controller
import antos_alarm as alarm
import antos_core as core
import antos_gate as gate
import antos_unlazy as unlazy


@unittest.skipUnless(shutil.which('ssh-keygen'), 'OpenSSH is required for the real signing integration tests')
class GateTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve()
        self.evidence=self.root/'evidence'; self.evidence.mkdir()
        self.result=self.root/'result.py'; self.result.write_text('answer = 42\n')
        self.key=self.make_key('auditor')
        public=' '.join(self.key.with_suffix('.pub').read_text().split()[:2])
        self.registry={'reviewer':'independent','executor':'executor','public_key':public,'requirements':[
            {'id':'N','source':'Provide the correct value','criterion':'Match reference value 42','required':True,
             'method':'metric','paths':['result.py'],'expected':42,'tolerance':0.01}]}
        self.connection=core.database(self.root/'state.sqlite3'); self.db=self.connection.__enter__()
        self.addCleanup(self.connection.__exit__,None,None,None)
        with self.db:
            gate.trust(self.db,'independent',public)

    def make_key(self,name):
        key=self.root/name
        cmd=['ssh-keygen','-q','-t','ed25519','-N','','-f',str(key)]
        subprocess.run(cmd,check=True,capture_output=True,timeout=15)
        return key

    def register(self,job='job',registry=None):
        with self.db:
            gate.register(self.db,job,registry or self.registry,self.root,self.evidence)
            gate.approve_scope(self.db,job,b'Correct value',{'N':['L1']})
        unlazy.activate(self.db,job)

    def sign(self,body,key=None):
        review=self.evidence/'review.json'
        sig=review.with_suffix('.json.sig'); sig.unlink(missing_ok=True)
        raw=gate.encode(body).encode(); review.write_bytes(raw)
        subprocess.run(['ssh-keygen','-Y','sign','-f',str(key or self.key),'-n',gate.NAMESPACE,str(review)],
                       check=True,capture_output=True,timeout=15)
        return raw,sig.read_bytes()

    def proof(self,value=42,job='job'):
        (self.evidence/'metric.json').write_text(gate.encode({'value':value}))
        return gate.collect(self.db,job,'N',{'actual':'metric.json'})

    def verdict(self,status='PASS',job='job'):
        snap=gate.snapshot(self.db,job)
        hashes=[a['sha256'] for a in snap['items'][0]['proof']['artifacts'].values()]
        return gate.review_template(self.db,job) | {'verdicts':{'N':{'status':status,'finding':'Independent fixture replay','artifacts':hashes}}}

    def arm(self):
        alarm.refresh(self.db,'job',100,lambda:{'hours':{'usedPercent':1,'resetsAt':1000},'week':{'usedPercent':3,'resetsAt':5000}})

    def test_fast_success_requires_valid_independent_signature_then_closes_alarm_atomically(self):
        self.register(); self.arm(); self.proof()
        with self.db:
            self.assertNotEqual(gate.complete_in_transaction(self.db,'job',101),'PASS')
        self.assertEqual(alarm.read(self.db,'job')['state'],'armed')
        gate.import_review(self.db,'job',*self.sign(self.verdict()))
        with self.db:
            self.assertEqual(gate.complete_in_transaction(self.db,'job',102),'PASS')
        self.assertEqual(alarm.read(self.db,'job')['state'],'closed')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM gate_terminal').fetchone()[0],1)

    def test_owner_trust_not_taken_from_job_and_signature_cannot_cross_job(self):
        imposter=self.make_key('imposter')
        bad=self.registry | {'public_key':' '.join(imposter.with_suffix('.pub').read_text().split()[:2])}
        with self.assertRaisesRegex(ValueError,'not independently trusted'):
            self.register(registry=bad)
        self.register(); self.proof()
        with self.assertRaisesRegex(ValueError,'Untrusted'):
            gate.import_review(self.db,'job',*self.sign(self.verdict(),imposter))
        payload=self.sign(self.verdict())
        self.register('other'); self.proof(job='other')
        with self.assertRaisesRegex(ValueError,'different job'):
            gate.import_review(self.db,'other',*payload)

    def test_false_success_stale_bytes_wrong_reference_and_signed_fail(self):
        self.register(); self.arm(); self.proof(41)
        with self.assertRaisesRegex(ValueError,'current evidence'):
            gate.import_review(self.db,'job',*self.sign(self.verdict()))
        gate.import_review(self.db,'job',*self.sign(self.verdict('FAIL')))
        with self.db:
            self.assertEqual(gate.complete_in_transaction(self.db,'job',101),'FAIL')
        self.assertEqual(alarm.read(self.db,'job')['state'],'armed')
        self.result.write_text('answer = 42 # fix\n'); self.proof()
        gate.import_review(self.db,'job',*self.sign(self.verdict()))
        self.result.write_text('answer = 99\n')
        self.assertEqual(gate.inspect(self.db,'job')['result'],'NOT_TESTED')
        with self.db:
            self.assertNotEqual(gate.complete_in_transaction(self.db,'job',102),'PASS')

    def test_missing_scope_and_unavailable_unlazy_do_not_yield_pass(self):
        with self.db:
            gate.register(self.db,'job',self.registry,self.root,self.evidence)
            with self.assertRaisesRegex(ValueError,'Uncovered'):
                gate.approve_scope(self.db,'job',b'Line one\nLine two',{'N':['L1']})
        self.assertFalse(unlazy.activate(self.db,'job')['available'])
        with patch('antos_unlazy.shutil.which',return_value=None):
            self.register()
        self.proof(); gate.import_review(self.db,'job',*self.sign(self.verdict()))
        with self.db:
            self.assertEqual(gate.complete_in_transaction(self.db,'job',110),'BLOCKED')

    def test_visual_absent_is_not_tested_and_requires_real_png_inputs(self):
        req=self.registry['requirements'][0] | {'method':'visual','screens':['before','after']}
        self.register(registry=self.registry | {'requirements':[req]})
        self.assertEqual(gate.inspect(self.db,'job')['result'],'NOT_TESTED')
        (self.evidence/'pretend.png').write_text('Not a screen')
        with self.assertRaisesRegex(ValueError,'PNG'):
            gate.collect(self.db,'job','N',{'before':'pretend.png','after':'pretend.png'})

    @unittest.skipUnless(shutil.which('node'), 'Node is needed for the pinned upstream checker')
    def test_depth_checker_reverifies_transitive_outcomes_after_a_signed_failure(self):
        sequence = ('contract', 'implementation', 'acceptance')
        for key in sequence:
            (self.root/f'{key}.txt').write_text(key, encoding='utf-8')
        tasks = [{'id': name, 'depends_on': list(sequence[i-1:i]) if i else [],
                  'routes': [{'provider':'tool','operation':'count'}], 'expected': i}
                 for i, name in enumerate(sequence)]
        rows = [{'id': name, 'source': name, 'criterion': 'Verify ' + name, 'required': True,
                 'method': 'review', 'task': name, 'paths':[f'{name}.txt']} for name in sequence]
        specification = {'id':'depth', 'mode':'nightmare', 'project':str(self.root), 'tasks':tasks,
                         'evidence_root':str(self.evidence), 'acceptance':self.registry | {'requirements':rows}}
        core.submit(self.db, core.validate_job(specification), approved_scope=(b'Check contract first',
                    {key:['L1'] for key in sequence}))

        def sign_current():
            verdicts = {}
            for item in gate.snapshot(self.db, 'depth')['items']:
                proof = item['proof']
                verdicts[item['requirement']['id']] = {'status':'PASS' if proof else 'FAIL',
                    'finding':'Current fixture artifact checked' if proof else 'Prerequisite evidence missing',
                    'artifacts':[v['sha256'] for v in proof['artifacts'].values()] if proof else []}
            gate.import_review(self.db, 'depth', *self.sign(gate.review_template(self.db, 'depth') | {'verdicts':verdicts}))

        for name in ('implementation', 'acceptance'):
            (self.evidence/f'{name}.txt').write_text(name, encoding='utf-8')
            gate.collect(self.db, 'depth', name, {'proof':f'{name}.txt'})
        sign_current()
        missing = unlazy.check_depth(self.db, 'depth')
        self.assertEqual(missing['exit'], 1)
        self.assertIn('acceptance: acceptance, contract, implementation', missing['tree'])
        (self.evidence/'contract.txt').write_text('Verified first prerequisite', encoding='utf-8')
        gate.collect(self.db, 'depth', 'contract', {'proof':'contract.txt'})
        sign_current()
        self.assertTrue(unlazy.check_depth(self.db, 'depth')['available'])


if __name__=='__main__':
    unittest.main()
