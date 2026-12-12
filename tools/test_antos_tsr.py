"""Offline tests of the experimental TSR edges; no model or network calls."""
import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import antos
import antos_core as core
import antos_tsr as tsr

SUM = {"provider":"tool", "operation":"sum"}
COUNT = {"provider":"tool", "operation":"count"}
NOW = 1000000


class TSRTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "tsr.sqlite3"

    def spec(self, name, edges=None, revision="r1", capacity=8, tasks=None):
        stages = tasks or [
            {"id":"a", "tsr_space":"src/analysis", "input":[1,2], "expected":3, "routes":[SUM]},
            {"id":"b", "tsr_space":"src/analysis", "depends_on":["a"], "input":[1,2],
             "expected":3, "routes":[COUNT,SUM]},
            {"id":"c", "tsr_space":"src/ui", "depends_on":["b"], "input":[1,2], "expected":3, "routes":[SUM]},
        ]
        return core.validate_job(copy.deepcopy({"id":name,"tasks":stages,"tsr":{
            "revision":revision,"edges":edges or {},"cache_entries":capacity,"lease_seconds":1800}}), self.root)

    def complete(self, db, job, now):
        core.submit(db, job)
        with patch.object(antos.quota, "report", side_effect=AssertionError("deterministic work must not query quota")):
            for n in range(10):
                result = antos.tick(db, job["id"], now=now+n)
                if result["status"] in core.TERMINAL:
                    break
        self.assertEqual(result["status"], "completed")
        return result

    def test_validation_requires_scope_and_masks_named_edges(self):
        job = self.spec("valid", {"N_T":False})
        self.assertFalse(job["tsr"]["edges"]["N_T"])
        self.assertTrue(job["tsr"]["edges"]["S_N"])
        with self.assertRaises(ValueError):
            self.spec("bad", {"unknown":True})
        with self.assertRaises(ValueError):
            self.spec("bad", tasks=[{"id":"a","input":[1,2],"expected":3,"routes":[SUM]}])
        inferred = self.spec("inferred", tasks=[{"id":"a","file":"src/metrics.py","expected":3,"routes":[SUM]}])
        self.assertEqual(inferred["tasks"][0]["tsr_space"], "src")
        mixed = self.spec("mixed", tasks=[
            {"id":"a","file":"src/metrics.py","expected":3,"routes":[SUM]},
            {"id":"b","file":"main.py","expected":3,"routes":[SUM]},
            {"id":"c","writes":["src/a.py","lib/b.py"],"expected":3,"routes":[SUM]}])
        self.assertEqual(mixed["tasks"][0]["tsr_space"], "src")
        self.assertNotIn("tsr_space",mixed["tasks"][1])
        self.assertNotIn("tsr_space",mixed["tasks"][2])

    def test_task_state_releases_duty_before_job_completion(self):
        with core.database(self.db) as db:
            for enabled in (False, True):
                job = self.spec("job-" + str(enabled), {"T_S":enabled})
                core.submit(db, job)
                for n in range(3):  # a; b fails on count; b succeeds on sum
                    antos.tick(db, job["id"], now=NOW+n)
                lease = db.execute("SELECT 1 FROM tsr_leases WHERE job=? AND space='src/analysis'", (job["id"],)).fetchone()
                self.assertEqual(lease is None, enabled)
                state = core.describe(db, job["id"])
                self.assertNotEqual(state["status"], "completed")

    def test_assignment_influences_bounded_cache_retention(self):
        with core.database(self.db) as db:
            for enabled in (False, True):
                db.execute("DELETE FROM tsr_recipes")
                db.execute("DELETE FROM tsr_leases")
                job = self.spec("retention-" + str(enabled), {"S_N":enabled}, capacity=1)
                core.submit(db, job)
                stage = job["tasks"][0]
                old = tsr.key(job, "src/analysis")
                new = tsr.key(job, "src/ui")
                db.execute("INSERT INTO tsr_recipes VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (*old, "[]", 2, .8, NOW, NOW))
                db.execute("INSERT INTO tsr_recipes VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (*new, "[]", 2, .8, NOW+1, NOW+1))
                tsr.claim(db, job, stage, SUM, NOW)
                tsr.prune(db, job, NOW+2)
                remaining = db.execute("SELECT space FROM tsr_recipes").fetchall()
                self.assertEqual([r["space"] for r in remaining], ["src/analysis" if enabled else "src/ui"])

    def test_route_recipe_is_learned_and_used_by_real_controller(self):
        with core.database(self.db) as db:
            for i in range(2):
                result = self.complete(db, self.spec("train-" + str(i)), NOW+100*i)
                self.assertEqual([a["route"] for a in result["attempts"] if a["task"]=="b"], ["tool:count","tool:sum"])
            candidate = self.spec("reuse")
            saved = tsr.lookup(db, candidate, "src/analysis", NOW+201)
            self.assertEqual(saved["observations"], 2)
            self.assertIsNone(tsr.lookup(db, self.spec("different",revision="r2"), "src/analysis", NOW+201))
            preferred, bonus = tsr.preferred_route(db,candidate,candidate["tasks"][1],NOW+201)
            self.assertEqual(preferred, "tool:sum")
            self.assertGreater(bonus, 0)
            result = self.complete(db, candidate, NOW+300)
            self.assertEqual([a["route"] for a in result["attempts"] if a["task"]=="b"], ["tool:sum"])
            self.assertEqual(result["verified_tasks"], 3)
            masked = self.complete(db,self.spec("masked",{"N_T":False}),NOW+400)
            self.assertEqual([a["route"] for a in masked["attempts"] if a["task"]=="b"], ["tool:count","tool:sum"])

    def test_unverified_transport_is_not_a_recipe(self):
        stage = {"id":"a","tsr_space":"src","input":[1,2],"accept":"transport","routes":[SUM]}
        with core.database(self.db) as db:
            job = self.spec("unverified", tasks=[stage])
            self.complete(db,job,NOW)
            self.assertIsNone(tsr.lookup(db,job,"src",NOW+1))

    def test_no_tsr_by_default(self):
        with core.database(self.db) as db:
            job = core.validate_job({"id":"plain","tasks":[{"id":"a","input":[1,2],"expected":3,
                "routes":[dict(SUM)]}]},self.root)
            result = self.complete(db,job,NOW)
            self.assertIsNone(result["tsr"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tsr_recipes").fetchone()[0],0)
