"""Manage a pinned local llama.cpp runtime for bounded text tasks."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time

import local_models
import runtime

PROFILE = runtime.STATE / "llama-cpp.json"

def configuration(binary=None, model_file=None, alias=None):
    if (binary is None) != (model_file is None):
        raise ValueError("Provide both --binary and --model-file")
    if binary is None:
        if not PROFILE.is_file():
            raise ValueError("Register a local runtime and a GGUF model first")
        saved = json.loads(PROFILE.read_text(encoding="utf-8"))
        binary, model_file, alias = saved["binary"], saved["model_file"], alias or saved["alias"]
    exe, model = Path(binary).resolve(), Path(model_file).resolve()
    if not exe.is_file() or not model.is_file() or model.suffix.lower() != ".gguf":
        raise ValueError("llama-server executable or GGUF file unavailable")
    alias = alias or model.stem
    if not local_models.model_filter(alias):
        raise ValueError("Choose a valid local alias")
    return exe, model, alias

def doctor():
    try:
        exe, model, alias = configuration()
        return {"available": True, "model": alias, "runtime": str(exe), "model_file": str(model)}
    except (ValueError, KeyError, OSError):
        return {"available": False, "model": None}

@contextmanager
def serve(binary=None, model_file=None, alias=None, startup_timeout=45):
    exe, model, alias = configuration(binary, model_file, alias)
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    command = [
        str(exe), "--model", str(model), "--host", "127.0.0.1", "--port", str(port),
        "--alias", alias, "--ctx-size", "2048", "--threads", "2", "--n-gpu-layers", "0", "--offline",
    ]
    clean_env = {key: value for key, value in os.environ.items() if key.upper() in {
        "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "PATH", "TEMP", "TMP", "SYSTEMDRIVE",
        "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMFILES",
    }}
    endpoint = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryFile() as logs:
        process = subprocess.Popen(
            command, cwd=exe.parent, stdin=subprocess.DEVNULL, stdout=logs, stderr=logs, env=clean_env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            stop_at = time.monotonic() + startup_timeout
            while time.monotonic() < stop_at:
                if process.poll() is not None:
                    raise RuntimeError(f"Local model server exited with status {process.returncode}")
                status = local_models.status("local-openai", endpoint)
                if alias in status["models"] and process.poll() is None:
                    yield endpoint, alias
                    return
                time.sleep(0.25)
            raise TimeoutError("Local model server did not start")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)

def complete(prompt, max_tokens=128, *, binary=None, model_file=None, alias=None):
    if not prompt.strip() or len(prompt) > 1600 or not 1 <= max_tokens <= 256:
        raise ValueError("The managed CPU model accepts short text and up to 256 output tokens")
    with serve(binary, model_file, alias) as (endpoint, model):
        return local_models.complete("local-openai", model, prompt, max_tokens, endpoint)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor")
    for name in ("register", "run"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--binary", type=Path, required=name == "register")
        cmd.add_argument("--model-file", type=Path, required=name == "register")
        cmd.add_argument("--alias")
        if name == "run":
            cmd.add_argument("prompt_file", type=Path)
            cmd.add_argument("--max-tokens", type=int, default=128)
            cmd.add_argument("--approve-local", action="store_true")
    args = parser.parse_args()
    try:
        if args.cmd == "doctor":
            out = doctor()
        elif args.cmd == "register":
            exe, model, alias = configuration(args.binary, args.model_file, args.alias)
            runtime.STATE.mkdir(parents=True, exist_ok=True)
            PROFILE.write_text(json.dumps({"binary": str(exe), "model_file": str(model), "alias": alias},
                                          indent=2) + "\n", encoding="utf-8")
            out = doctor()
        else:
            if not args.approve_local:
                parser.error("--approve-local is required")
            started = time.monotonic()
            out = complete(args.prompt_file.read_text(encoding="utf-8-sig"), args.max_tokens,
                           binary=args.binary, model_file=args.model_file, alias=args.alias)
            usage = out.get("usage") or {}
            with runtime.open_db() as db:
                runtime.record(db, out.get("model") or "llama-cpp", "local", time.monotonic() - started,
                               usage.get("prompt_tokens"), usage.get("completion_tokens"), source="llama-cpp",
                               reported_model=out.get("model"))
        print(json.dumps(out, ensure_ascii=True, indent=2))
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"{type(error).__name__}: {error}\n")

if __name__ == "__main__":
    main()
