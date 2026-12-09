import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import antos
import antos_core as core
import antos_sim

NOW = 1_000_000
SOL = {"provider": "codex", "role": "sol", "estimate_pp": [1, 2], "estimate_week_pp": [0.1, 1]}
LUNA = {**SOL, "role": "luna"}
ASTRA = {**SOL, "role": "astra-low"}
BOLT = {"provider": "nvidia", "model": "bolt", "max_cost_usd": 0, "pricing_source": "synthetic test fixture"}
SUM = {"provider": "tool", "operation": "sum"}

def snapshot(used=0, end=NOW + 10, week=0):
    return {"codex": {"buckets": {"codex": {
        "primary": {"usedPercent": used, "windowDurationMins": 300, "resetsAt": end},
        "secondary": {"usedPercent": week, "windowDurationMins": 10080, "resetsAt": NOW + 604800},
    }}}}

def task(name, *routes, **extra):
    return {"id": name, "expected": 3, "prompt": "Synthetic example", "routes": list(routes), **extra}

class AntosTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state = self.root / "state.db"
        self.ran = []

    def tearDown(self):
        self.temp.cleanup()

    def spec(self, *tasks, **values):
        spec = core.validate_job(copy.deepcopy({
            "id": "example", "mode": "low", "week_cap_pp": 10, "tasks": list(tasks), **values,
        }), self.root)
        spec.update(codex_approved=True, external_approved=True, auto_resume=True)
        return spec

    def stub(self, job, task, route, dependencies):
        self.ran.append((task["id"], core.route_key(route), dependencies))
        return {"answer": 3, "metrics": {"usage": {"input_tokens": 5}}}

    def step(self, db, now=NOW, limits=snapshot, executor=None, automatic=False):
        return antos.tick(db, "example", get_quota=limits, executor=executor or self.stub,
                          now=now, automatic=automatic)

    def test_simple_no_quota_no_replay(self):
        with core.database(self.state) as db:
            core.submit(db, self.spec(task("sum", SOL, SUM, input=[1, 2])))
            with patch.object(antos.quota, "report", side_effect=AssertionError):
                for _ in range(2):
                    row = antos.tick(db, "example")
            self.assertEqual(row["status"], "completed")
            self.assertEqual([a["route"] for a in row["attempts"]], ["tool:sum"])
            self.assertEqual(antos.read_result(db, "example", "sum")["answer"], 3)

    def test_mode_constraints(self):
        low = self.spec(task("review", ASTRA, SOL, critical=True))
        self.assertFalse(core.permitted(low, low["tasks"][0], ASTRA, []))
        medium = self.spec(task("review", ASTRA, critical=True, escalation_reason="Independent review of modeled risk"), mode="medium")
        t = medium["tasks"][0]
        self.assertTrue(core.permitted(medium, t, ASTRA, []))
        self.assertFalse(core.permitted(medium, t, {**ASTRA, "role": "astra-high"}, []))
        self.assertFalse(core.permitted(medium, t, ASTRA, [{"route": "codex:astra-low"}]))
        xhigh = {**SOL, "role": "sol-xhigh"}
        self.assertFalse(core.permitted(low, low["tasks"][0], xhigh, []))
        self.assertTrue(core.permitted(low, {**low["tasks"][0], "escalation_reason": "tests failed"}, xhigh,
                        [{"route": "codex:sol", "task": "review", "status": "failed"}]))

    def test_scouter_does_not_raise_mode(self):
        spec = self.spec(task("heavy", {**SOL, "estimate_pp": [5, 15]}))
        self.assertEqual(core.scout(spec)["recommended_mode"], "medium")
        with core.database(self.state) as db:
            core.submit(db, spec)
            self.assertEqual(self.step(db)["reason"], "approved_budget_exhausted")
        self.assertEqual(self.ran, [])

    def test_weekly_and_medium_budget(self):
        spec = self.spec(task("a", SOL), task("b", SOL, depends_on=["a"]),
                         mode="medium", cap_pp=3, week_cap_pp=40)
        with core.database(self.state) as db:
            core.submit(db, spec)
            self.assertEqual(self.step(db)["verified_tasks"], 1)
            self.assertEqual(self.step(db)["reason"], "approved_budget_exhausted")
        self.assertEqual(len(self.ran), 1)
        with core.database(self.root / "weekly.db") as db:
            core.submit(db, self.spec(task("a", SOL)))
            self.assertEqual(self.step(db, limits=lambda: snapshot(week=99))["reason"], "weekly_window_exhausted")

    def test_checkpoint_wait_reset_and_stigmergy(self):
        spec = self.spec(task("a", SOL), task("b", SOL, depends_on=["a"]),
                         policy="multi_window", max_windows=2)
        with core.database(self.state) as db:
            core.submit(db, spec)
            self.assertEqual(self.step(db)["verified_tasks"], 1)
            waiting = self.step(db, now=NOW + 1, limits=lambda: snapshot(used=99))
            self.assertEqual(waiting["next_check"], NOW + 10)
            self.assertEqual(waiting["status"], "waiting_for_quota")
        with core.database(self.state) as db:
            self.assertEqual(self.step(db, now=NOW + 2, automatic=True)["status"], "waiting_for_quota")
            result = self.step(db, now=NOW + 11, limits=lambda: snapshot(end=NOW + 18010), automatic=True)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.ran, [("a", "codex:sol", {}), ("b", "codex:sol", {"a": 3})])

    def test_provider_quota_retries_only_in_new_window_and_once(self):
        spec = self.spec(task("b", SOL), policy="until_complete", max_windows=2)
        def failed(job, task, route, dependencies):
            return {"fault": "quota"}
        with core.database(self.state) as db:
            core.submit(db, spec)
            self.step(db, executor=failed)
            self.assertEqual(self.step(db)["status"], "waiting_for_quota")
            self.assertEqual(self.step(db, now=NOW + 11, limits=lambda: snapshot(end=NOW + 18010))["status"], "completed")
        self.assertEqual(len(self.ran), 1)

    def test_external_privacy_and_failover(self):
        items = (task("private", BOLT, SOL), task("public", BOLT, SOL, classification="public"))
        spec = self.spec(*items)
        def route_result(job, task, route, deps):
            self.ran.append((task["id"], core.route_key(route), deps))
            return {"fault": "provider_quota"} if route["provider"] == "nvidia" else {"answer": 3}
        with core.database(self.state) as db:
            core.submit(db, spec)
            for _ in range(3):
                row = self.step(db, executor=route_result)
            self.assertEqual(row["status"], "completed")
        self.assertEqual([(a, b) for a, b, _ in self.ran], [
            ("private", "codex:sol"), ("public", "nvidia:bolt"), ("public", "codex:sol")])

    def test_external_direct_call_uses_only_inline_text(self):
        spec = self.spec(task("a", BOLT, classification="public"))
        t = spec["tasks"][0]
        with patch.object(antos, "external_credential_missing", return_value=False), patch.object(
                antos.gateway, "call", return_value={"content": "3", "model": "bolt", "usage": None}) as api:
            antos.execute(spec, t, t["routes"][0], {"another": "private task result"})
            self.assertEqual(api.call_args.args, ("Synthetic example",))

    def test_parallel_respects_dependencies_and_write_conflicts(self):
        plan = self.spec(task("a", SUM, writes=["tree"]), task("b", SUM, writes=["tree/data.txt"]),
                         task("c", SUM, writes=["docs"]), parallel=3)
        barrier = threading.Barrier(2)
        def ready(job, task, route, deps):
            barrier.wait(timeout=5)
            return self.stub(job, task, route, deps)
        with core.database(self.state) as db:
            core.submit(db, plan)
            first = self.step(db, executor=ready)
            self.assertEqual(first["verified_tasks"], 2)
            self.assertEqual({a["task"] for a in first["attempts"]}, {"a", "c"})
            self.assertEqual(self.step(db)["status"], "completed")

    def test_interrupted_paid_attempt_never_replayed(self):
        with core.database(self.state) as db:
            core.submit(db, self.spec(task("a", SOL)))
            with db:
                db.execute("INSERT INTO attempts(job,task,route,status,started) VALUES (?,?,?,?,?)",
                           ("example", "a", "codex:sol", "running", NOW))
            self.assertEqual(self.step(db)["status"], "blocked")
            self.assertEqual(self.step(db)["attempts"][0]["status"], "uncertain")
        self.assertEqual(self.ran, [])

    def test_memory_decay_and_account_estimate_separation(self):
        spec = self.spec(*(task(f"m-{i}", SOL) for i in range(5)), profile="regular")
        with core.database(self.state) as db:
            core.submit(db, spec)
            with db:
                for t in spec["tasks"][:3]:
                    core.reinforce(db, spec, t, "codex:sol", True, NOW)
            self.assertGreater(core.reputation(db, "regular", "codex:sol", "analysis", NOW), 0.5)
            self.assertIsNone(core.reputation(db, "regular", "codex:sol", "analysis", NOW + 91 * 86400))
            first = self.step(db)["attempts"][0]
            self.assertEqual(first["metrics"]["usage"]["input_tokens"], 5)
            self.assertEqual(first["estimate_pp"], 2)
            self.assertIsNotNone(first["metrics"]["account_delta_pp"])
            self.assertNotIn("exclusive_account_delta_pp", first["metrics"])
            cohort = core.cohort(spec["tasks"][0], SOL)
            with db:
                db.executemany("INSERT INTO quota_samples VALUES (?,?,?,?,?)",
                               (("regular", cohort, NOW, i / 4, str(i)) for i in range(1, 6)))
            estimate, source = core.quota_estimate(db, spec, spec["tasks"][0],
                                                  {"provider": "codex", "role": "sol"}, NOW)
            self.assertEqual(source, "exclusive_account_delta_with_margin")
            self.assertGreater(estimate[1], 1.25)

    def test_dashboard_and_simulation_do_not_claim_real_savings(self):
        with core.database(self.state) as db:
            core.submit(db, self.spec(task("a", SUM, input=[1,2])))
            self.step(db)
            antos.dashboard(db, self.root / "status.html")
            self.assertIn("separate estimates", (self.root / "status.html").read_text(encoding="utf-8"))
        benchmark = antos_sim.benchmark()
        self.assertEqual(benchmark["comparison"]["D_antos"]["verified"], 3)
        self.assertIsNone(benchmark["comparison"]["D_antos"]["measured_model_tokens"])
        self.assertEqual(set(benchmark["ablation"]), set(core.DEFAULT_FEATURES))

    def test_invalid_estimate_and_cycle_fail_validation(self):
        with self.assertRaises(ValueError):
            self.spec(task("a", {**SOL, "estimate_pp": []}))
        with self.assertRaises(ValueError):
            self.spec(task("a", SOL, depends_on=["a"]))

    def test_concurrent_controller_lock(self):
        with antos.controller_lock(self.state):
            with self.assertRaises(RuntimeError):
                with antos.controller_lock(self.state):
                    self.fail("A second controller entered")

    def test_cli_submit_and_run_in_separate_processes(self):
        job = self.root / "job.json"
        job.write_text(json.dumps({"id": "cli", "tasks": [task("test", SUM, input=[1, 2])]}), encoding="utf-8")
        script = Path(antos.__file__)
        def invoke(*args):
            command = [sys.executable, "-B", str(script), "--db", str(self.state), *args]
            return json.loads(subprocess.check_output(command, cwd=self.root, text=True, encoding="utf-8"))
        self.assertEqual(invoke("submit", str(job))["status"], "queued")
        self.assertEqual(invoke("tick", "cli")["status"], "completed")
        self.assertEqual(invoke("result", "cli", "test")["answer"], 3)
