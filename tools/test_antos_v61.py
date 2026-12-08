"""Regressions for the 6.1 budget, checkpoints and onboarding paths."""
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch

import antos
import antos_core as core
import antos_project as project
import antos_registry as registry
from test_antos import NOW, snapshot, task, SOL, BOLT, SUM

class V61(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.dbpath = self.root / "test.db"

    def tearDown(self):
        self.tmp.cleanup()

    def job(self, *tasks, **config):
        job = core.validate_job({"id": "job", "tasks": list(tasks), "week_cap_pp": 5, **config}, self.root)
        return job | {"codex_approved": True, "project_write_approved": True, "external_approved": True,
                      "auto_resume": True}

    def route(self, hours, week=0.5):
        return SOL | {"estimate_pp": [0.1, hours], "estimate_week_pp": [0.1, week]}

    def step(self, db, read=snapshot, now=NOW, executor=lambda *_: {"answer": 3}):
        return antos.tick(db, "job", now=now, get_quota=read, executor=executor, automatic=True)

    def test_high_90_plus_20_in_two_of_three_windows(self):
        job = self.job(task("first", self.route(90)), task("second", self.route(20), depends_on=["first"]),
                       mode="high", policy="multi_window", max_windows=3, total_cap_pp=125)
        self.assertFalse(core.scout(job)["needs_larger_budget"])
        with core.database(self.dbpath) as db:
            core.submit(db, job)
            self.assertEqual(self.step(db)["verified_tasks"], 1)
            self.assertEqual(self.step(db)["reason"], "task_window_cap_exhausted")
        with core.database(self.dbpath) as db:
            row = self.step(db, read=lambda: snapshot(end=NOW+18010), now=NOW+11)
        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["resources"]["total_reserved_hours_pp"], 110)
        self.assertEqual(row["resources"]["reserved_week_pp_by_window"], {NOW + 604800: 1.0})

    def test_weekly_is_independent_of_five_hour_account_margin(self):
        job = self.job(task("first", self.route(10, 2)), mode="medium")
        with core.database(self.dbpath) as db:
            core.submit(db, job)
            row = self.step(db, read=lambda: snapshot(used=12, week=97))
        self.assertEqual(row["reason"], "weekly_window_exhausted")
        self.assertEqual(len(row["attempts"]), 0)

    def test_crossing_reset_reserves_both_windows_without_double_total(self):
        job = self.job(task("first", self.route(30)), task("next", self.route(30), depends_on=["first"]),
                       mode="medium", policy="multi_window", max_windows=2, total_cap_pp=80)
        states = iter([snapshot(end=NOW+10), snapshot(end=NOW+18010)])
        with core.database(self.dbpath) as db:
            core.submit(db, job)
            row = self.step(db, read=lambda: next(states))
            self.assertEqual(row["resources"]["reserved_hours_pp_by_window"], {NOW+10: 30, NOW+18010: 30})
            self.assertEqual(row["resources"]["total_reserved_hours_pp"], 30)
            self.assertIsNone(row["attempts"][0]["metrics"]["account_delta_pp"])
            row = self.step(db, read=lambda: snapshot(end=NOW+18010), now=NOW+11)
            self.assertEqual(row["reason"], "task_window_cap_exhausted")

    def test_unknown_quota_and_backoff_have_no_attempts(self):
        job = self.job(task("a", SOL))
        with core.database(self.dbpath) as db:
            core.submit(db, job)
            row = self.step(db, read=lambda: {})
            self.assertEqual(row["next_check"], NOW+300)
            row = self.step(db, read=lambda: {}, now=NOW+300)
            self.assertEqual(row["next_check"], NOW+900)
            self.assertEqual(row["attempts"], [])

    def test_unattributed_account_increase_stops_future_expensive_calls(self):
        job = self.job(task("a", SOL), task("b", SOL, depends_on=["a"]), mode="medium")
        states = iter([snapshot(), snapshot(used=20)])
        with core.database(self.dbpath) as db:
            core.submit(db, job)
            row = self.step(db, read=lambda: next(states))
            self.assertEqual(row["reason"], "observed_account_drop_exceeded_estimate")
            self.assertNotIn("exclusive_account_delta_pp", row["attempts"][0]["metrics"])
            self.assertEqual(row["verified_tasks"], 1)

    def test_legacy_weekly_estimate_is_not_inferred(self):
        job = self.job(task("a", {"provider": "codex", "role": "sol", "estimate_pp": [1,2]}))
        with core.database(self.dbpath) as db:
            core.submit(db, job)
            row = self.step(db)
        self.assertEqual(row["reason"], "weekly_estimate_required")
        self.assertEqual(row["attempts"], [])

    def file_job(self):
        return self.job(task("edit", {"provider":"tool","operation":"replace"},
            edit={"path":"sample.py","syntax":"python","required_text":"count = 2",
                  "replace":{"old":"count = 1","new":"count = 2"}}))

    def test_project_write_approval_and_syntax(self):
        p = self.root / "sample.py"
        p.write_bytes(b"count = 1\n")
        job = self.file_job() | {"project_write_approved": False}
        with core.database(self.dbpath) as db:
            core.submit(db, job)
            self.assertEqual(antos.tick(db, "job")["reason"], "project_write_approval_required")
        self.assertEqual(p.read_bytes(), b"count = 1\n")
        with self.assertRaises(SyntaxError):
            edit = job["tasks"][0]["edit"]
            project.checked(edit, {"before_sha256":"x","text":"count = 2\n+?"})

    def interrupt(self, db, job):
        core.submit(db, job)
        item = job["tasks"][0]
        with db:
            attempt = db.execute("INSERT INTO attempts(job,task,route,status,started) VALUES (?,?,?,?,?)",
                                 ("job", "edit", "tool:replace", "running", NOW)).lastrowid
        project.prepare(db, job, item, attempt, project.replacement(job, item["edit"]))
        return db.execute("SELECT * FROM project_edits").fetchone()

    def test_file_replace_is_idempotent_if_process_lost_final_commit(self):
        p = self.root / "sample.py"
        p.write_bytes(b"count = 1\n")
        job = self.file_job()
        with core.database(self.dbpath) as db:
            row = self.interrupt(db, job)
            project.apply_prepared(job, row)
        with core.database(self.dbpath) as db:
            result = antos.tick(db, "job", executor=lambda *_: self.fail("A recovered edit was replayed"))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(result["attempts"]), 1)
        self.assertEqual(p.read_bytes(), b"count = 2\n")
        self.assertEqual(result["project_edits"][0]["state"], "applied")

    def test_user_change_after_checkpoint_is_preserved(self):
        p = self.root / "sample.py"
        p.write_bytes(b"count = 1\n")
        with core.database(self.dbpath) as db:
            self.interrupt(db, self.file_job())
        p.write_bytes(b"count = 99\n")
        with core.database(self.dbpath) as db:
            row = antos.tick(db, "job")
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["project_edits"][0]["state"], "conflict")
        self.assertEqual(p.read_bytes(), b"count = 99\n")

    def test_skill_catalog_only_reads_frontmatter_for_discovery(self):
        (self.root / "one").mkdir()
        (self.root / "two").mkdir()
        (self.root / "one/SKILL.md").write_text("---\nname: one\ndescription: Verify tests\n---\nPRIVATE-BODY", encoding="utf-8")
        (self.root / "two/SKILL.md").write_text("---\nname: two\ndescription: Draw graphics\n---\n", encoding="utf-8")
        results = registry.catalog([self.root], "verify")
        self.assertEqual([row["id"] for row in results], ["one"])
        self.assertNotIn("PRIVATE-BODY", json.dumps(results))

    def test_cost_aware_reward_and_circuit(self):
        job = self.job(task("a", SOL, BOLT), task("b", SOL, BOLT), task("c", SOL, BOLT))
        with core.database(self.dbpath) as db:
            for item in job["tasks"]:
                core.reinforce(db, job, item, "nvidia:expensive", True, NOW, 1,
                               {"usage":{"cost":2,"prompt_tokens":8000,"completion_tokens":8000}})
                core.reinforce(db, job, item, "nvidia:free", True, NOW, 1,
                               {"usage":{"cost":0,"prompt_tokens":8,"completion_tokens":8}})
            self.assertGreater(core.reputation(db, "local", "nvidia:free", "analysis", NOW),
                               core.reputation(db, "local", "nvidia:expensive", "analysis", NOW))
            registry.observe(db, "local", "nvidia:bolt", "provider_quota", NOW)
            registry.observe(db, "local", "nvidia:bolt", "provider_quota", NOW+1)
            self.assertGreater(registry.cooldown(db, "local", "nvidia:bolt", NOW+2), NOW+2)

    def test_no_zero_cost_without_basis(self):
        route = {key: value for key, value in BOLT.items() if key != "pricing_source"}
        job = self.job(task("a", route, classification="synthetic"))
        self.assertFalse(core.permitted(job, job["tasks"][0], route, []))

    def test_adaptive_split_keeps_parent_and_child_dependencies(self):
        job = self.job(task("sum", SUM, input=[1]*8192, expected=8192, adaptive_split=True),
                       task("use", SUM, depends_on=["sum"], expected=8192), parallel=2)
        with core.database(self.dbpath) as db:
            core.submit(db, job)
            row = antos.tick(db,"job")
            self.assertEqual(row["graph_revision"], 1)
            self.assertEqual(row["graph"]["use"], ["sum"])
            self.assertEqual(len(row["graph"]["sum"]), 2)
            self.assertTrue(all(item["metrics"]["fused_local_batch"] for item in row["attempts"]))
            self.assertEqual(antos.tick(db,"job")["verified_tasks"], 1)
            self.assertEqual(antos.tick(db,"job")["status"], "completed")

    @unittest.skipUnless(os.name == "nt", "current-user registry is a Windows interface")
    def test_user_run_fallback_round_trip_and_preserves_another_value(self):
        import winreg
        path = r"Software\ANTOS61Smoke_" + uuid.uuid4().hex
        action = r'"C:\Example\pythonw.exe" -B "C:\Example\antos.py" watch --until-idle'
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, path) as key:
            winreg.SetValueEx(key, "unrelated", 0, winreg.REG_SZ, "preserved")
        try:
            self.assertTrue(antos.user_run_entry(action, key_path=path))
            with self.assertRaises(ValueError):
                antos.user_run_entry(action + " changed", key_path=path)
            self.assertTrue(antos.user_run_entry(action, remove=True, key_path=path))
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
                self.assertEqual(winreg.QueryValueEx(key, "unrelated")[0], "preserved")
        finally:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)

    def test_submit_text_starts_background_and_finishes_an_edit(self):
        p = self.root / "sample.py"
        p.write_bytes(b"count = 1\n")
        cli = [sys.executable, "-B", antos.__file__, "--db", str(self.dbpath)]
        command = cli + ["submit-text", "text", "--project", str(self.root), "--goal", "Change the count",
                         "--replace", "sample.py", "count = 1", "count = 2", "--approve-project-write",
                         "--auto-resume"]
        result = json.loads(subprocess.check_output(command, cwd=self.root, timeout=10))
        self.assertEqual(result["supervisor_launch"], "requested")
        end = time.monotonic()+12
        while time.monotonic() < end:
            row = json.loads(subprocess.check_output(cli+["show","text"], cwd=self.root, timeout=10))
            if row["status"] == "completed":
                break
            time.sleep(.2)
        self.assertEqual(row["status"], "completed")
        self.assertEqual(p.read_bytes(), b"count = 2\n")
