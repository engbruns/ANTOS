"""ANTOS 6.2: native binding, durable timing, verified patch, and scoped integrations."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import antos
import antos_core as core
import antos_discovery as discovery
import antos_graph
import antos_native as native
import antos_patch
import antos_registry as registry
from test_antos import NOW, SOL, SUM, snapshot, task

ID = "7c038492-f8cc-4905-ad81-080fcd552389"
STAGE = {"id": "native", "prompt": "Reply with PASS", "routes": [SOL | {"native": True}],
         "native_checks": {"response": "PASS"}}

class Stages(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "test.sqlite3"

    def tearDown(self):
        self.temp.cleanup()

    def job(self, *items, **kwargs):
        return core.validate_job({"id": "sample", "tasks": list(items), "week_cap_pp": 7, **kwargs}, self.root)

    def attached(self, **kw):
        base = self.job(STAGE, session_id=ID, **kw)
        return base | {"codex_approved": True, "auto_resume": True, "native_initial":
                       {"thread_id": ID, "previous_turn": "before", "head": "abc", "fingerprint": "stable"}}

    def test_absolute_delay_and_exactly_once(self):
        spec = self.attached(not_before=NOW+305)
        calls = []
        def execute(job, task, route, deps):
            calls.append(task["_native_before"]["thread_id"])
            return {"answer": native.RESULT, "metrics": {"native_checkpoint": spec["native_initial"]}}
        with core.database(self.db) as db:
            core.submit(db, spec)
            first = antos.tick(db, "sample", now=NOW+304, automatic=True, executor=execute)
            self.assertEqual(len(first["attempts"]), 0)
            self.assertTrue(first["next_check_utc"].endswith("+00:00"))
        with core.database(self.db) as db:
            for t in (NOW+305, NOW+305, NOW+306):
                row = antos.tick(db, "sample", now=t, get_quota=lambda: snapshot(end=NOW+18000),
                                 automatic=True, executor=execute)
            self.assertEqual(row["status"], "completed")
        self.assertEqual(calls, [ID])

    def test_reset_grace_and_weekly_gates(self):
        spec = self.attached(policy="multi_window", max_windows=2, total_cap_pp=12)
        with core.database(self.db) as db:
            core.submit(db, spec)
            row = antos.tick(db,"sample", now=NOW, get_quota=lambda: snapshot(used=99), automatic=True)
            self.assertEqual(row["next_check"], NOW + 10 + 300)
            row = antos.tick(db,"sample", now=NOW+310,
                             get_quota=lambda: snapshot(end=NOW+18010, week=99), automatic=True)
            self.assertEqual(row["reason"], "weekly_window_exhausted")
            self.assertEqual(row["attempts"], [])

    def test_stale_quota_never_dispatches(self):
        spec = self.attached()
        used = snapshot()
        used["measured_at"] = datetime.fromtimestamp(NOW-121, timezone.utc).isoformat()
        with core.database(self.db) as db:
            core.submit(db,spec)
            row = antos.tick(db,"sample", now=NOW, get_quota=lambda: used,
                             executor=lambda *_: self.fail("dispatched with a stale snapshot"))
        self.assertEqual(row["reason"],"quota_unknown")

    def test_scheduler_stops_on_pause_and_cancel(self):
        spec = self.attached()
        with core.database(self.db) as db:
            core.submit(db,spec)
            antos.status(db,"sample","paused","manual_pause")
            row = antos.tick(db,"sample",executor=lambda *_: self.fail("dispatched paused job"),automatic=True)
            self.assertEqual(row["status"],"paused")
            antos.status(db,"sample","cancelled","manual_cancel")
            self.assertEqual(antos.eligible_jobs(db), [])

    def test_session_binding_and_native_dependencies(self):
        second = STAGE | {"id": "second"}
        job = self.job(STAGE, second, session_id=ID)
        self.assertEqual(job["tasks"][1]["depends_on"], ["native"])
        with self.assertRaises(ValueError):
            self.job(STAGE, session_id="not-a-uuid")
        with core.database(self.db) as db:
            initial = self.attached()
            core.submit(db, initial)
            with self.assertRaises(ValueError):
                core.submit(db, initial | {"id": "duplicate"})

    def test_interrupted_native_reconciles_without_dispatch(self):
        spec = self.attached()
        with core.database(self.db) as db:
            core.submit(db,spec)
            with db:
                db.execute("INSERT INTO attempts(job,task,route,status,started,metrics) VALUES(?,?,?,?,?,?)",
                           ("sample","native","codex:sol","running",NOW,core.dump({"native_before":spec["native_initial"]})))
            observed = spec["native_initial"] | {"previous_turn": "confirmed"}
            with patch.object(native,"reconcile",return_value=observed):
                row = antos.tick(db,"sample",now=NOW,automatic=True,executor=lambda *_: self.fail("replayed"))
            self.assertEqual(row["status"], "completed")
            self.assertEqual(core.stats(db)["recovered_without_dispatch"], 1)

    def test_native_rpc_stays_in_session_with_explicit_sandbox(self):
        calls=[]
        root = self.root
        class Client:
            last_answer = "PASS"
            def request(self, method, params):
                calls.append((method, params))
                if method == "account/read":
                    return {"account":{"type":"chatgpt"}}
                if method == "thread/read":
                    return {"thread":{"id":ID,"cwd":str(root),"ephemeral":False,"modelProvider":"openai",
                                      "status":{"type":"idle"}}}
                if method == "thread/turns/list":
                    return {"data":[{"id":"before","status":"completed"}]}
                if method == "thread/resume":
                    return {"thread":{"id":ID},"cwd":str(root),"approvalPolicy":"never","sandbox":{"type":"readOnly"}}
                if method == "turn/start":
                    return {"turn":{"id":"after"}}
                raise AssertionError(method)
            def receive(self):
                return {"method":"turn/completed","params":{"threadId":ID,"turn":{"id":"after","status":"completed"}}}
        @contextmanager
        def factory(*args, **kwargs):
            yield Client(), root
        spec = self.attached()
        with patch.object(native,"worktree",return_value=root), patch.object(native,"fingerprint",return_value=spec["native_initial"]):
            result = native.run(spec,spec["tasks"][0],spec["tasks"][0]["routes"][0],
                                spec["native_initial"] | {"marker":"ANTOS stage test"},factory)
        self.assertEqual(result["answer"],native.RESULT)
        self.assertEqual(result["metrics"]["native_checkpoint"]["previous_turn"],"after")
        self.assertEqual(calls[-1][1]["sandboxPolicy"], {"type":"readOnly","networkAccess":False})
        self.assertEqual(calls[-1][1]["threadId"],ID)
        self.assertNotIn("thread/start",[method for method,_ in calls])

    def test_write_denial_cannot_be_substituted(self):
        write = STAGE | {"native_checks":{"files":[{"path":"output.txt"}]}}
        spec = self.job(write,session_id=ID)
        class Client:
            def request(self, method, params):
                if method == "account/read":
                    return {"account":{"type":"chatgpt"}}
                if method == "command/exec":
                    raise RuntimeError("write denied")
                self.assert_unexpected(method)
        @contextmanager
        def factory(*args, **kwargs):
            yield Client(), self.root
        with patch.object(native,"worktree",return_value=self.root), patch.object(native,"read_thread",return_value=[]):
            with self.assertRaisesRegex(ValueError,"no native turn"):
                native.attach(spec,factory)

    @unittest.skipUnless(shutil.which("git"),"Git is required for linked worktree tests")
    def test_multifile_approved_patch_and_worktree_conflict(self):
        main = self.root/"main"
        main.mkdir()
        def git(at,*args):
            return subprocess.check_output(["git","-C",str(at),*args],stderr=subprocess.DEVNULL)
        git(main,"init")
        (main/"main.py").write_bytes(b"count = 1\n")
        git(main,"add","main.py")
        git(main,"-c","user.name=ANTOS","-c","user.email=test@example.invalid","commit","-m","fixture")
        linked=self.root/"isolation"
        git(main,"worktree","add","--detach",str(linked))
        (linked/"main.py").write_bytes(b"count = 2\n")
        (linked/"settings.json").write_bytes(b'{"count":2}\n')
        git(linked,"add","-N","settings.json")
        data=git(linked,"diff","--no-ext-diff")
        git(linked,"restore","--staged","settings.json")
        (linked/"settings.json").unlink()
        (linked/"main.py").write_bytes(b"count = 1\n")
        (linked/"approved.patch").write_bytes(data)
        route={"provider":"tool","operation":"apply-patch"}
        patch_info={"file":"approved.patch","paths":["main.py","settings.json"],"sha256":hashlib.sha256(data).hexdigest()}
        spec=core.validate_job({"id":"patch","tasks":[{"id":"apply","approved_patch":patch_info,"routes":[route]}]},linked)
        spec.update(project_write_approved=True,patch_initial=native.fingerprint(linked))
        (linked/"main.py").write_bytes(b"count = 99\n")
        blocked=antos_patch.apply(spec,spec["tasks"][0] | {"_patch_before":spec["patch_initial"]})
        self.assertEqual(blocked["fault"],"patch_worktree_changed")
        self.assertEqual((linked/"main.py").read_bytes(),b"count = 99\n")
        (linked/"main.py").write_bytes(b"count = 1\n")
        spec["patch_initial"] = native.fingerprint(linked)
        with core.database(self.db) as db, patch.object(antos.runtime,"STATE",self.root/"state"):
            core.submit(db,spec)
            row=antos.tick(db,"patch")
        self.assertEqual(row["status"],"completed",row["attempts"])
        self.assertEqual(json.loads((linked/"settings.json").read_bytes()),{"count":2})
        self.assertEqual((main/"main.py").read_bytes(),b"count = 1\n")
        self.assertFalse((main/"settings.json").exists())
        subprocess.run([sys.executable, "-m", "py_compile", str(linked/"main.py")], check=True,
                       capture_output=True, timeout=10)

    def test_discovery_excludes_fanout_and_unknown_free(self):
        routes=[]
        def fetch(base,path,key):
            routes.append(path)
            if path=="/v1/usage":
                return {"tokens":4,"secret_data":"hidden"}
            return {"data":[{"id":"auto","execution_status":"ready"},{"id":"x/y","execution_status":"ready"},
              {"id":"p/q","execution_status":"ready","pricing":{"prompt":0,"completion":0}},
              {"id":"z","execution_status":"exhausted"}]}
        result=discovery.catalog("http://127.0.0.1:31415",fetch=fetch,key="placeholder")
        self.assertEqual([x["id"] for x in result["models"]],["p/q","x/y"])
        self.assertFalse(result["models"][1]["zero_price_metadata"])
        self.assertFalse(result["routing_enabled"])
        self.assertNotIn("secret_data",result["router_usage"])
        with self.assertRaises(ValueError):
            discovery.catalog("https://example.com:443",fetch=fetch,key="placeholder")
        self.assertTrue(all(path.startswith("/v1/") for path in routes))

    def test_pinned_ecc_only_loads_selected_hash(self):
        directory=self.root/"review"; directory.mkdir()
        obj=directory/"SKILL.md"; obj.write_text("---\nname: review\ndescription: Check a change\n---\nShort review\n",encoding="utf-8")
        with patch.object(registry,"ecc_root",return_value=self.root):
            description=registry.ecc_skill({"name":"review","version":"2.2.3"},describe=True)
            ref={"name":"review","version":"2.2.3","sha256":description["sha256"]}
            self.assertIn("Short review",registry.instructions([],ref)[0])
            obj.write_text("---\ndescription: changed\n---\n",encoding="utf-8")
            with self.assertRaisesRegex(ValueError,"approved SHA"):
                registry.instructions([],ref)

    def test_mobilization_uses_hysteresis_without_relaxing_dependencies(self):
        signals=dict(budget_gain=0.1,time_gain=0.2,quality_gain=0.0,coordination_cost=0.1,uncertainty=0.0)
        self.assertFalse(antos_graph.mobilize(signals,False))
        self.assertTrue(antos_graph.mobilize(signals,True))
