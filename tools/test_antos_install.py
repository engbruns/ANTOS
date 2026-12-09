import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import install


class AntosMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        (self.source / "skills/antos").mkdir(parents=True)
        (self.source / "skills/antos/SKILL.md").write_bytes(b"new antos skill\n")
        (self.source / "agents").mkdir()
        (self.source / "tools").mkdir()
        (self.source / "AGENTS.fragment.md").write_text(
            "<!-- antos:begin -->\npackage\n<!-- antos:end -->", encoding="utf-8")
        self.user = self.root / "user"
        self.codex = self.root / "codex"
        self.legacy = self.user / ".agents/skills/gigachad-codex/SKILL.md"
        self.legacy.parent.mkdir(parents=True)
        self.legacy.write_bytes(b"managed old skill\n")
        package = self.codex / "gigachad-codex"
        package.mkdir(parents=True)
        digest = hashlib.sha256(self.legacy.read_bytes()).hexdigest()
        (package / "deployment.json").write_text(json.dumps({"owned": {str(self.legacy): digest}}))
        self.source_patch = patch.object(install, "SOURCE", self.source)
        self.source_patch.start()

    def tearDown(self):
        self.source_patch.stop()
        self.temp.cleanup()

    def test_migrate_managed_legacy_skill(self):
        install.install(self.user, self.codex, False)
        self.assertFalse(self.legacy.exists())
        self.assertEqual((self.user / ".agents/skills/antos/SKILL.md").read_bytes(), b"new antos skill\n")
        install.restore_latest(self.codex, self.user)
        self.assertEqual(self.legacy.read_bytes(), b"managed old skill\n")
        self.assertFalse((self.user / ".agents/skills/antos/SKILL.md").exists())

    def test_rollback_restores_legacy_skill(self):
        original_atomic = install.atomic_write

        def fail_manifest(path, data):
            if path.name == "deployment.json":
                raise OSError("injected manifest failure")
            return original_atomic(path, data)

        with patch.object(install, "atomic_write", side_effect=fail_manifest):
            with self.assertRaises(OSError):
                install.install(self.user, self.codex, False)
        self.assertEqual(self.legacy.read_bytes(), b"managed old skill\n")
        self.assertFalse((self.user / ".agents/skills/antos/SKILL.md").exists())

    def test_historical_manifest_preserves_wal_state_and_new_progress_on_rollback(self):
        old = self.codex / 'gigachad-codex'
        data = json.loads((old/'deployment.json').read_bytes())
        (old/'deployment.json').unlink()
        (old/'manifest.json').write_text(json.dumps({'files':[
            {'path':name,'sha256':sha} for name,sha in data['owned'].items()]}))
        (old/'state').mkdir()
        config = self.codex / 'config.toml'
        custom = 'https://example.invalid/gigachad-codex/v1'
        config.write_text('[agents.gigachad_worker]\nconfig_file = "gigachad-codex/routine.toml"\n[model_providers.test]\nbase_url = "'+custom+'"\n')
        database = old/'state/antos.sqlite3'
        db = sqlite3.connect(database)
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('CREATE TABLE jobs(id TEXT PRIMARY KEY,status TEXT, approved INTEGER)')
        db.executemany('INSERT INTO jobs VALUES(?,?,?)',[('old-done','completed',1),('resumable','waiting_for_quota',1)])
        db.commit()
        copied = old/'state/memory.json'
        copied.write_bytes(b'{"project":"synthetic"}')
        install.install(self.user, self.codex, False, dry_run=True)
        self.assertFalse((self.codex/'antos').exists())
        db.close()
        install.install(self.user,self.codex,False)
        self.assertFalse(old.exists())
        self.assertIn('[agents.antos_worker]',config.read_text())
        self.assertIn('[model_providers.test]',config.read_text())
        self.assertIn(custom,config.read_text())
        current = self.codex/'antos/state'
        with sqlite3.connect(current/'antos.sqlite3') as migrated:
            self.assertEqual(migrated.execute('SELECT * FROM jobs ORDER BY id').fetchall(),
                             [('old-done','completed',1),('resumable','waiting_for_quota',1)])
            migrated.execute("UPDATE jobs SET status='completed' WHERE id='resumable'")
        migrated.close()
        self.assertEqual((current/'memory.json').read_bytes(),b'{"project":"synthetic"}')
        install.restore_latest(self.codex,self.user)
        self.assertFalse(current.exists())
        self.assertIn('[agents.gigachad_worker]',config.read_text())
        with sqlite3.connect(database) as restored:
            self.assertEqual(restored.execute('SELECT status FROM jobs ORDER BY id').fetchall(),[('completed',),('completed',)])
        restored.close()

    def test_two_state_roots_stop_before_modifying_profile(self):
        (self.codex/'antos/state').mkdir(parents=True)
        with self.assertRaisesRegex(ValueError,'Two installations'):
            install.install(self.user,self.codex,False)
        self.assertTrue(self.legacy.is_file())

    def test_project_memory_move_can_be_dry_run_and_reversed(self):
        project = self.root/'project'
        old = project/install.migration.PREVIOUS_MEMORY
        old.mkdir(parents=True)
        (old/'STATE.md').write_bytes(b'saved project decision')
        self.assertTrue(install.migration.project_memory(project,reverse=False,dry_run=True))
        self.assertTrue(old.exists())
        self.assertTrue(install.migration.project_memory(project,reverse=False,dry_run=False))
        self.assertEqual((project/'.antos/STATE.md').read_bytes(),b'saved project decision')
        self.assertTrue(install.migration.project_memory(project,reverse=True,dry_run=False))
        self.assertEqual((old/'STATE.md').read_bytes(),b'saved project decision')

    def test_invalid_integration_settings_never_strand_rollback_state(self):
        install.install(self.user,self.codex,False)
        active = self.codex/'antos'
        state = active/'state'
        state.mkdir()
        (state/'headroom.json').write_bytes(b'{')
        with self.assertRaises(json.JSONDecodeError):
            install.restore_latest(self.codex,self.user)
        self.assertTrue((active/'deployment.json').is_file())
        self.assertEqual((state/'headroom.json').read_bytes(),b'{')
        self.assertFalse(install.migration.old_root(self.codex).exists())

    @unittest.skipUnless(os.name=='nt','Windows startup contract')
    def test_cross_namespace_startup_conflict_fails_closed(self):
        import winreg
        migration = install.migration
        before = migration.old_root(self.codex)
        after = self.codex/'antos'
        command = f'python.exe -B "{before}/tools/antos.py" watch --until-idle'
        records = {migration.STARTUP_TASK:(command,winreg.REG_SZ)}
        task = f'<Task><Actions><Exec><Command>python.exe</Command><Arguments>-B "{after}/tools/antos.py" watch --until-idle</Arguments></Exec></Actions></Task>'
        with patch.object(migration,'registry_values',side_effect=lambda key: records if key==migration.RUN_KEY else {}):
            with patch.object(migration.subprocess,'run',return_value=subprocess.CompletedProcess([],0,task.encode())):
                with self.assertRaisesRegex(ValueError,'Multiple restart registrations'):
                    migration.windows_changes(Path.home().resolve(),self.codex,before,after)


if __name__ == "__main__":
    unittest.main()
