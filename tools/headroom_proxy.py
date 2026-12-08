"""Exercise the actual Headroom proxy against a synthetic loopback upstream."""
import argparse
from contextlib import contextmanager
import http.server
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time

import headroom_adapter
import local_models

class Fixture(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(data)
        response = {
            "id": "chatcmpl-fixture", "object": "chat.completion", "created": 1,
            "model": data["model"], "choices": [{"index": 0, "finish_reason": "stop",
                "message": {"role": "assistant", "content": "HEADROOM_OK"}}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }
        body = json.dumps(response).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

def run(python=None, timeout=30):
    python = headroom_adapter.selected_python(python)
    status = headroom_adapter.doctor(python)
    if not status["available"]:
        raise RuntimeError("Headroom runtime unavailable")
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as upstream:
        upstream.requests = []
        worker = threading.Thread(target=upstream.serve_forever)
        worker.start()
        try:
            with launch_proxy(python, upstream.server_port, timeout) as port:
                url = f"http://127.0.0.1:{port}/v1/chat/completions"
                response = local_models.request(url, {
                    "model": "gpt-4o", "stream": False,
                    "messages": [{"role": "user", "content": "Synthetic Headroom transport probe"}],
                }, timeout=timeout)
            verified = (response["choices"][0]["message"]["content"] == "HEADROOM_OK"
                        and len(upstream.requests) == 1)
            return {"verified": verified, "version": status["version"],
                    "upstream_requests": len(upstream.requests), "transport": "loopback"}
        finally:
            upstream.shutdown()
            worker.join()

@contextmanager
def launch_proxy(python, upstream_port, timeout):
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    command = [
        str(python), "-B", "-c", "from headroom.cli.main import main; main()", "proxy",
        "--host", "127.0.0.1", "--port", str(port),
        "--openai-api-url", f"http://127.0.0.1:{upstream_port}/v1", "--disable-kompress",
    ]
    with tempfile.TemporaryDirectory(prefix="gigachad-headroom-", ignore_cleanup_errors=True) as cwd, tempfile.TemporaryFile() as logs:
        env = headroom_adapter.isolated_env()
        env.update(HOME=cwd, USERPROFILE=cwd, LOCALAPPDATA=cwd, APPDATA=cwd, CODEX_HOME=cwd,
                   HEADROOM_KOMPRESS_WARMUP="0", NO_PROXY="127.0.0.1,localhost")
        process = subprocess.Popen(
            command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=logs, stderr=logs,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            until = time.monotonic() + timeout
            while time.monotonic() < until:
                if process.poll() is not None:
                    raise RuntimeError(f"Headroom proxy exited with status {process.returncode}")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                        pass
                except OSError:
                    time.sleep(0.25)
                    continue
                yield port
                return
            raise TimeoutError("Headroom test proxy did not start")
        finally:
            if process.poll() is None:
                if os.name == "nt":
                    system = Path(os.environ.get("SYSTEMROOT", "C:/Windows")) / "System32/taskkill.exe"
                    subprocess.run([str(system), "/PID", str(process.pid), "/T", "/F"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=10)
                if process.poll() is None:
                    process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", type=Path)
    args = parser.parse_args()
    try:
        result = run(args.python)
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        parser.exit(1, f"{type(error).__name__}: {error}\n")
    print(json.dumps(result, indent=2))
    if not result["verified"]:
        parser.exit(1)

if __name__ == "__main__":
    main()
