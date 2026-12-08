import hashlib
import json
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
            "<!-- gigachad-codex:begin -->\npackage\n<!-- gigachad-codex:end -->", encoding="utf-8")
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


if __name__ == "__main__":
    unittest.main()
