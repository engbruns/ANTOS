import unittest, sys, tempfile
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
# Installed test suite has no installer in its parent; source-only tests skip there.
try: import install
except ImportError: install=None
@unittest.skipIf(install is None,'source installer required')
class InstallerTests(unittest.TestCase):
    def test_config(self): self.assertIn(b'model = "custom"',install.merge_config(b'model = "custom"\n'))
    def test_bad_config(self):
        with self.assertRaises(ValueError): install.merge_config(b'broken = [')
    def test_dry_run(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d); install.install(p,p/'.codex',False,True); self.assertFalse((p/'.codex').exists())
    def test_install_repeat_conflict(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d); c=p/'.codex'; install.install(p,c,False); m=c/'gigachad-codex/deployment.json'; before=m.read_bytes(); install.install(p,c,False); self.assertEqual(before,m.read_bytes()); f=c/'agents/gigachad_worker.toml'; f.write_text('changed');
            with self.assertRaises(FileExistsError): install.install(p,c,False)

    def test_restore(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory)
            codex_home = profile / ".codex"
            install.install(profile, codex_home, False)
            state = codex_home / "gigachad-codex/state"
            state.mkdir()
            marker = state / "keep.txt"
            marker.write_text("unchanged", encoding="utf-8")
            install.restore_latest(codex_home, profile)
            self.assertFalse((codex_home / "gigachad-codex/deployment.json").exists())
            self.assertEqual(marker.read_text(encoding="utf-8"), "unchanged")
