"""Capture documented metrics of an approved ephemeral App Server turn."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import tomllib

PRESERVED = {"thread/tokenUsage/updated", "model/rerouted", "turn/completed"}


class AppServerError(RuntimeError):
    def __init__(self, method, error):
        super().__init__(f"App Server request failed: {method}")
        message = str(error.get('message', '')).casefold() if isinstance(error, dict) else ''
        if 'runtime provisioning service is unavailable' in message:
            self.reason = 'windows_runtime_provisioning_unavailable'
        elif 'custom outputbytescap is not supported' in message:
            self.reason = 'unsupported_output_cap'
        else:
            self.reason = 'app_server_request_rejected'

def clean_event(event):
    method = event.get("method")
    params = event.get("params")
    if method not in PRESERVED or not isinstance(params, dict):
        return None
    data = {key: params[key] for key in ("threadId", "turnId") if isinstance(params.get(key), str)}
    if method == "turn/completed":
        turn = params.get("turn")
        if isinstance(turn, dict):
            data["turn"] = {key: turn[key] for key in ("id", "status") if isinstance(turn.get(key), str)}
    elif method == "model/rerouted":
        for key in ("fromModel", "toModel"):
            if isinstance(params.get(key), str):
                data[key] = params[key]
    else:
        usage = params.get("tokenUsage")
        if isinstance(usage, dict):
            data["tokenUsage"] = {
                part: {key: value for key, value in usage[part].items() if type(value) is int and value >= 0}
                for part in ("total", "last") if isinstance(usage.get(part), dict)
            }
    return {"method": method, "params": data}

class Capture:
    def __init__(self, process, sink, timeout):
        self.process = process
        self.sink = sink
        self.deadline = time.monotonic() + timeout
        self.queue = queue.Queue()
        self.id = 0
        self.last_answer = ""
        self.count = 0
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        for line in self.process.stdout:
            self.queue.put(line)
        self.queue.put(None)

    def send(self, data):
        self.process.stdin.write(json.dumps(data, ensure_ascii=True) + "\n")
        self.process.stdin.flush()

    def receive(self):
        seconds = self.deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("App Server turn timed out")
        try:
            line = self.queue.get(timeout=seconds)
        except queue.Empty as error:
            raise TimeoutError("App Server turn timed out") from error
        if line is None:
            raise RuntimeError("App Server closed the protocol stream")
        event = json.loads(line)
        safe = clean_event(event)
        if safe:
            self.sink.write(json.dumps(safe, ensure_ascii=True) + "\n")
            self.sink.flush()
            self.count += 1
        params = event.get("params")
        item = params.get("item") if isinstance(params, dict) else None
        if event.get("method") == "item/completed" and isinstance(item, dict) and item.get("type") == "agentMessage":
            self.last_answer = item.get("text", "")
        return event

    def request(self, method, params):
        self.id += 1
        self.send({"id": self.id, "method": method, "params": params})
        while True:
            result = self.receive()
            if result.get("id") != self.id:
                continue
            if "error" in result:
                raise AppServerError(method, result['error'])
            return result["result"]

def settings(workspace=False):
    codex_home = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")
    file = codex_home / "config.toml"
    config = tomllib.loads(file.read_text(encoding="utf-8-sig")) if file.is_file() else {}
    args = ["-c", 'model_provider="openai"', "-c", 'web_search="disabled"']
    disabled = ("apps", "plugins", "memories", "hooks")
    for name in disabled if workspace else disabled + ("shell_tool",):
        args += ["-c", f"features.{name}=false"]
    for name in config.get("mcp_servers", {}):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise ValueError("This MCP server name cannot be isolated by App Server CLI overrides")
        args += ["-c", f"mcp_servers.{name}.enabled=false"]
    if workspace:
        args += ["-c", 'shell_environment_policy.inherit="core"']
    return args

@contextmanager
def open_client(sink, timeout, *, workspace=False):
    exe = shutil.which("codex")
    if not exe:
        raise RuntimeError("Codex CLI unavailable")
    env = os.environ.copy()
    for name in ("OPENAI_BASE_URL", "OPENAI_API_BASE", "CODEX_OPENAI_BASE_URL", "CHATGPT_BASE_URL",
                 "NVIDIA_API_KEY", "OPENROUTER_API_KEY"):
        env.pop(name, None)
    if workspace:
        for name in ("OPENAI_API_KEY", "CODEX_API_KEY"):
            env.pop(name, None)
    with tempfile.TemporaryDirectory(prefix="antos-app-server-") as cwd:
        process = subprocess.Popen(
            [exe, "app-server", *settings(workspace), "-c", "agents.enabled=false"],
            cwd=cwd if workspace in (False, True) else str(workspace),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", bufsize=1, env=env,
        )
        try:
            client = Capture(process, sink, timeout)
            client.request("initialize", {"clientInfo": {"name": "antos", "version": "6.3.3"}})
            client.send({"method": "initialized", "params": {}})
            yield client, cwd
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
            process.stdin.close()
            process.stdout.close()

def model_catalog():
    import io
    models = {}
    with open_client(io.StringIO(), 25) as (client, _):
        cursor = None
        while True:
            result = client.request('model/list', {'includeHidden':True,'cursor':cursor})
            for item in result['data']:
                models[item['model']] = {effort['reasoningEffort'] for effort in item['supportedReasoningEfforts']}
            cursor = result.get('nextCursor')
            if cursor is None:
                return models


def capture(prompt, path, model, effort, expected=None, timeout=100):
    if not prompt.strip() or len(prompt) > 4000:
        raise ValueError("Provide a short approved prompt")
    with path.open("x", encoding="utf-8") as file, open_client(file, timeout) as (client, cwd):
        thread = client.request("thread/start", {
            "model": model, "cwd": cwd, "approvalPolicy": "never", "sandbox": "read-only", "ephemeral": True,
        })["thread"]["id"]
        turn = client.request("turn/start", {"threadId": thread, "effort": effort,
                              "input": [{"type": "text", "text": prompt, "text_elements": []}]})["turn"]["id"]
        while True:
            event = client.receive()
            params = event.get("params", {})
            if event.get("method") == "turn/completed" and params.get("turn", {}).get("id") == turn:
                return {"status": params["turn"].get("status"), "events": client.count,
                        "requested_model": model, "verified": client.last_answer.strip() == expected
                        if expected is not None else None}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prompt_file", type=Path)
    parser.add_argument("capture_file", type=Path)
    parser.add_argument("--model", default="gpt-6.2-sol")
    parser.add_argument("--effort", default="medium", choices=("low", "medium", "high"))
    parser.add_argument("--expected")
    parser.add_argument("--approve-call", action="store_true")
    parser.add_argument("--escalation-reason")
    args = parser.parse_args()
    if not args.approve_call:
        parser.error("--approve-call is required")
    from antos_models import costly
    if costly({'model':args.model,'effort':args.effort}) and not (args.escalation_reason or '').strip():
        parser.error('Give a reason for the expensive model route')
    try:
        result = capture(args.prompt_file.read_text(encoding="utf-8-sig"), args.capture_file,
                         args.model, args.effort, args.expected)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"{type(error).__name__}: {error}\n")
    print(json.dumps(result, indent=2))
    if result["status"] != "completed" or result["verified"] is False:
        parser.exit(1)

if __name__ == "__main__":
    main()
