"""Optional, offline Headroom log compression with an integrity check."""
import argparse
import collections
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

STATE = Path(__file__).resolve().parent.parent / "state"
PROFILE = STATE / "headroom.json"
IMPORTANT = re.compile(r"\b(?:ERROR|FATAL|CRITICAL|PANIC|TRACEBACK)\b", re.I)
MAX_BYTES = 16 * 1024 * 1024

def selected_python(executable=None):
    if executable:
        return Path(executable)
    if os.getenv("GIGACHAD_HEADROOM_PYTHON"):
        return Path(os.environ["GIGACHAD_HEADROOM_PYTHON"])
    if PROFILE.is_file():
        value = json.loads(PROFILE.read_text(encoding="utf-8")).get("python")
        if value:
            return Path(value)
    return Path(sys.executable)

def isolated_env():
    keep = {
        "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "PATH", "TEMP", "TMP",
        "SYSTEMDRIVE", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMFILES",
    }
    values = {key: value for key, value in os.environ.items() if key.upper() in keep}
    values.update(HEADROOM_TELEMETRY="off", HEADROOM_OFFLINE="1", DO_NOT_TRACK="1",
                  HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", PYTHONUTF8="1")
    return values

def invoke(executable, mode, text=None):
    return subprocess.run(
        [str(selected_python(executable)), "-X", "utf8", "-B", str(Path(__file__).resolve()), mode],
        input=text, capture_output=True, text=True, encoding="utf-8", timeout=60, check=False,
        env=isolated_env(),
    )

def doctor(executable=None):
    try:
        version = invoke(executable, "_doctor")
        if version.returncode == 0:
            return {"available": True, "version": version.stdout.strip(), "mode": "offline-log-compression"}
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    return {"available": False, "version": None, "mode": "offline-log-compression"}

def critical_lines(text):
    return collections.Counter(line for line in text.splitlines() if IMPORTANT.search(line))

def compact(source, destination, executable=None):
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if source == destination or (destination.exists() and source.samefile(destination)):
        raise ValueError("Select a separate output path")
    with source.open("rb") as handle:
        raw = handle.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("Log exceeds the 16 MiB offline compression limit")
    original = raw.decode("utf-8-sig")
    result = invoke(executable, "_compress", original)
    if result.returncode:
        raise RuntimeError("Headroom runtime could not compress the log")
    smaller = json.loads(result.stdout)["text"]
    kept = critical_lines(smaller) >= critical_lines(original)
    proposed = smaller.encode("utf-8")
    compressed = kept and len(proposed) < len(raw)
    output = proposed if compressed else raw
    with destination.open("xb") as file:
        file.write(output)
    if hashlib.sha256(source.read_bytes()).digest() != hashlib.sha256(raw).digest():
        raise RuntimeError("Original log changed during compression")
    return {"original_bytes": len(raw), "output_bytes": len(output),
            "critical_lines_preserved": kept or not compressed, "compressed": compressed,
            "original_sha256": hashlib.sha256(raw).hexdigest(),
            "scope": "exact critical log lines checked; keep the original for surrounding context"}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", type=Path)
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("doctor", "_doctor", "_compress"):
        sub.add_parser(name)
    cmd = sub.add_parser("register")
    cmd.add_argument("executable", type=Path)
    cmd = sub.add_parser("compress")
    cmd.add_argument("source", type=Path)
    cmd.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        if args.cmd in ("_doctor", "_compress"):
            from importlib.metadata import version
            from headroom.transforms.log_compressor import LogCompressor, LogCompressorConfig
            if args.cmd == "_doctor":
                print(version("headroom-ai"))
            else:
                result = LogCompressor(LogCompressorConfig(enable_ccr=False)).compress(sys.stdin.read())
                print(json.dumps({"text": result.compressed}, ensure_ascii=True))
            return
        if args.cmd == "register":
            endpoint = args.executable.resolve(strict=True)
            data = doctor(endpoint)
            if not data["available"]:
                raise RuntimeError("Headroom log compressor unavailable in that Python")
            STATE.mkdir(parents=True, exist_ok=True)
            PROFILE.write_text(json.dumps({"python": str(endpoint)}, indent=2) + "\n", encoding="utf-8")
        elif args.cmd == "doctor":
            data = doctor(args.python)
        else:
            data = compact(args.source, args.destination, args.python)
        print(json.dumps(data, ensure_ascii=True, indent=2))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{type(error).__name__}: {error}\n")

if __name__ == "__main__":
    main()
