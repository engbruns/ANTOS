import unittest
import tempfile
from pathlib import Path
from runtime import *
class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.db=connect(Path(self.tmp.name)/'db')
    def tearDown(self): self.db.close(); self.tmp.cleanup()
    def test_unknown_tokens(self):
        record(self.db,'x','code',1); self.assertIsNone(report(self.db)[0]['input_tokens'])
    def test_memory(self):
        remember(self.db,'a','k','contract alpha'); remember(self.db,'b','k','contract beta'); self.assertEqual(len(search(self.db,'a','contract')),1); self.assertEqual(search(self.db,'a','beta'),[])
    def test_index(self):
        p=Path(self.tmp.name); (p/'a.py').write_text('x'); (p/'.secret.py').write_text('x'); self.assertEqual(index(p)['files'],[{'path':'a.py','bytes':1}])
