import unittest,tempfile
from pathlib import Path
import engine,runtime
class EngineTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); self.db=runtime.connect(Path(self.tmp.name,'db'))
 def tearDown(self): self.db.close(); self.tmp.cleanup()
 def test_fallback(self):
  def dispatch(db,role,*args): return {'success':True,'answer':'bad' if role.endswith('worker') else 'ok'}
  r=engine.execute(self.db,'task',[runtime.ROLES['worker'],runtime.ROLES['engineer']],kind='routine',expected='ok',dispatch=dispatch,max_calls=2)
  self.assertEqual(r['status'],'verified'); self.assertEqual(len(r['trace']),2)
 def test_no_model(self): self.assertEqual(engine.execute(self.db,'task',[])['status'],'blocked')
 def test_context(self):
  runtime.remember(self.db,'a','code','reference'); runtime.remember(self.db,'b','code','secret'); r=engine.context(self.db,'a','code'); self.assertIn('reference',r); self.assertNotIn('secret',r)
 def test_advisor_budget(self):
  def dispatch(db,role,*args): return {'success':True,'answer':'ok'}
  r=engine.execute(self.db,'math',[runtime.ROLES['advisor'],runtime.ROLES['high']],complexity=3,dispatch=dispatch,max_calls=1); self.assertEqual(r['status'],'unverified'); self.assertEqual(r['trace'][0]['role'],runtime.ROLES['high']); self.assertEqual(len(r['trace']),1)
 def test_graph(self):
  Path(self.tmp.name,'x.py').write_text('def f(): pass'); self.assertEqual(engine.graph(self.tmp.name)['symbols'][0]['name'],'f')
