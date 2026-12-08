from contextlib import contextmanager
import http.server
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import context_tools
import engine
import gateway
import headroom_adapter
import local_models
import native_capture
import operations
import runtime
import telemetry

class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def jsonl(self, name, rows):
        path = self.root / name
        path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
        return path

    def test_gateway_local_http_has_no_credentials_and_records_measured_counts(self):
        received = []
        class Server(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append((self.path, self.headers.get("Authorization"), data))
                payload = json.dumps({
                    "model": "fixture",
                    "choices": [{"message": {"content": "LOCAL_OK"}}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 3},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Server) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                reply = gateway.call("check", True, provider="local-openai", model="fixture",
                                     base_url=f"http://127.0.0.1:{server.server_port}", max_tokens=8)
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(reply["usage"], {"prompt_tokens": 2, "completion_tokens": 3})
        self.assertEqual(received[0][:2], ("/v1/chat/completions", None))
        self.assertEqual(received[0][2]["max_tokens"], 8)
        self.assertFalse(received[0][2]["stream"])

    def test_loopback_rejects_non_local_or_cloud_models(self):
        for url in ("http://example.test:8080", "https://127.0.0.1:8080",
                    "http://127.0.0.1:8080?x=1", "http://10.1.1.1:8080", "http://u@127.0.0.1:8080"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                local_models.base("local-openai", url)
        with self.assertRaises(ValueError):
            local_models.complete("ollama", "a:cloud", "test", 8)
        with patch("local_models.request", return_value={"models": [{"name": "a", "remote_host": "fixture"}]}):
            self.assertEqual(local_models.status("ollama")["models"], [])

    def test_fallback_only_sends_original_task(self):
        values = []
        def dispatch(db, role, prompt, *args):
            if role == runtime.ROLES["advisor"]:
                return {"success": True, "answer": "ADVICE_SENTINEL"}
            self.assertIn("PRIVATE_REFERENCE", prompt)
            return {"success": False}
        def partner(text, *args, **kwargs):
            values.append(text)
            return {"content": "ok", "model": "reported"}
        with runtime.open_db(self.root / "db") as db:
            runtime.remember(db, "case", "architecture", "PRIVATE_REFERENCE")
            with patch("engine.gateway.call", side_effect=partner):
                answer = engine.execute(db, "architecture question",
                                        [runtime.ROLES["engineer"], runtime.ROLES["advisor"]],
                                        critical=True, project="case", expected="ok",
                                        external={"provider": "nvidia", "model": "bolt"}, dispatch=dispatch, max_calls=3)
            self.assertEqual(answer["status"], "verified")
            self.assertEqual(values, ["architecture question"])

    def test_default_balanced_uses_one_call_even_when_validation_fails(self):
        calls = []
        def dispatch(db, role, prompt, *args):
            calls.append(role)
            return {"success": True, "answer": "wrong"}
        with runtime.open_db(self.root / "db") as db:
            result = engine.execute(db, "architecture", list(runtime.ROLES.values()),
                                    critical=True, expected="correct", dispatch=dispatch)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(calls, [runtime.ROLES["engineer"]])

    def test_telemetry_deduplicates_and_preserves_unknown_identity(self):
        path = self.jsonl("events.jsonl", [
            {"type": "thread.started", "thread_id": "fixture-thread"},
            {"type": "turn.started"},
            {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 3}},
        ])
        with runtime.open_db(self.root / "db") as db:
            self.assertEqual(telemetry.import_events(db, path, "cli", "requested")["added"], 1)
            self.assertEqual(telemetry.import_events(db, path, "cli", "requested")["duplicates"], 1)
            row = runtime.report(db)[0]
            self.assertEqual(row["input_tokens"], 10)
            self.assertIsNone(row["reported_model"])
            self.assertIsNone(row["seconds"])

    def test_appserver_cumulative_usage_import(self):
        def event(method, turn_id, **fields):
            return {"method": method, "params": {"threadId": "thread", "turnId": turn_id, **fields}}
        def counts(value):
            return {"inputTokens": value, "cachedInputTokens": 0, "outputTokens": 1}
        path = self.jsonl("app.jsonl", [
            event("thread/tokenUsage/updated", "first", tokenUsage={"total": counts(10), "last": counts(10)}),
            event("thread/tokenUsage/updated", "first", tokenUsage={"total": counts(15), "last": counts(5)}),
            event("turn/completed", "first", turn={"id": "first", "status": "completed"}),
            event("thread/tokenUsage/updated", "second", tokenUsage={"total": counts(22), "last": counts(7)}),
            event("model/rerouted", "second", toModel="reported"),
            event("turn/completed", "second", turn={"id": "second", "status": "completed"}),
        ])
        with runtime.open_db(self.root / "db") as db:
            info = telemetry.import_events(db, path, "app-server", "requested")
            self.assertEqual(info["added"], 2)
            records = db.execute("select input_tokens,reported_model from usage order by id").fetchall()
            self.assertEqual(records, [(15, None), (7, "reported")])

    def test_capture_filters_message_and_error_details(self):
        event = {"method": "turn/completed", "params": {
            "threadId": "thread", "turn": {"id": "turn", "status": "failed", "error": {"message": "private text"}}
        }}
        self.assertNotIn("private text", json.dumps(native_capture.clean_event(event)))

    def test_headroom_does_not_replace_lost_critical_log(self):
        source = self.root / "in.log"
        target = self.root / "out.log"
        source.write_text("ERROR first\nnormal\nERROR second\n", encoding="utf-8")
        with patch("headroom_adapter.invoke") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = json.dumps({"text": "ERROR first"})
            result = headroom_adapter.compact(source, target)
        self.assertFalse(result["compressed"])
        self.assertEqual(source.read_bytes(), target.read_bytes())
        excerpt = context_tools.extract(source, max_chars=100)
        self.assertEqual(excerpt["included_matches"], 2)
        self.assertIn("3: ERROR second", excerpt["excerpt"])

    def test_resolved_relative_import_and_cycle(self):
        pkg = self.root / "pkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        (pkg / "a.py").write_text("from . import b\n", encoding="utf-8")
        (pkg / "b.py").write_text("import pkg.a\n", encoding="utf-8")
        output = operations.dependencies(self.root)
        self.assertIn("pkg/b.py", {edge["target"] for edge in output["edges"]})
        self.assertTrue(output["cycle"])

    def test_paired_benchmark_uses_same_fixture_and_known_expected_output(self):
        inputs = []
        def dispatch(db, role, prompt, root, kind):
            inputs.append(prompt)
            return {"success": True, "answer": json.dumps(engine.FIXTURES["coding-fixture"][2]),
                    "usage": {"input_tokens": 10}, "seconds": 0.1}
        with runtime.open_db(self.root / "db") as db:
            result = engine.benchmark(db, [runtime.ROLES["worker"], runtime.ROLES["engineer"]],
                                      ["coding-fixture"], dispatch=dispatch)
        self.assertEqual(len(result["results"]), 2)
        self.assertEqual(inputs[0], inputs[1])
        self.assertTrue(all(row["passed"] for row in result["results"]))
