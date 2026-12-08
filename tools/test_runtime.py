import unittest
import tempfile
from pathlib import Path
from runtime import *
class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.db=connect(Path(self.tmp.name)/'db')
    def tearDown(self): self.db.close(); self.tmp.cleanup()
    def test_direct(self): self.assertEqual(plan(self.db,'routine',0,'balanced')['executor'],'direct')
    def test_unavailable(self): self.assertEqual(plan(self.db,'code',3,'high',True)['executor'],'direct')
    def test_advisor(self):
        for mode,expected in [('economy',None),('balanced',ROLES['advisor'])]: self.assertEqual(plan(self.db,'math',3,mode,available=ROLES.values())['advisor'],expected)
    def test_budget(self): self.assertIsNone(plan(self.db,'math',3,'audit',available=ROLES.values(),advisor_calls=2)['advisor'])
    def test_feedback(self):
        for _ in range(5): record(self.db,ROLES['worker'],'routine',1,verified=0)
        self.assertEqual(plan(self.db,'routine',2,'balanced',True,available=ROLES.values())['executor'],ROLES['engineer'])
    def test_low_cost_routes(self):
        for mode, complexity in (("economy", 3), ("balanced", 1)):
            with self.subTest(mode=mode):
                result = plan(self.db, "routine", complexity, mode, independent=True,
                              critical=True, available=ROLES.values())
                self.assertEqual(result["executor"], "direct")
                self.assertIsNone(result["advisor"])
        result = plan(self.db, "architecture", 3, "balanced", critical=True,
                      advisor_calls=1, available=ROLES.values())
        self.assertIsNone(result["advisor"])

    def test_unknown_tokens(self):
        record(self.db,'x','code',1); self.assertIsNone(report(self.db)[0]['input_tokens'])
    def test_memory(self):
        remember(self.db,'a','k','contract alpha'); remember(self.db,'b','k','contract beta'); self.assertEqual(len(search(self.db,'a','contract')),1); self.assertEqual(search(self.db,'a','beta'),[])
    def test_index(self):
        p=Path(self.tmp.name); (p/'a.py').write_text('x'); (p/'.secret.py').write_text('x'); self.assertEqual(index(p)['files'],[{'path':'a.py','bytes':1}])
