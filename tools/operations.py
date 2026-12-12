"""Read-only Codex dispatch, static imports and local telemetry visualization."""
import argparse
import ast
import graphlib
import html
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import tomllib

import runtime

from antos_models import MODELS, ROLES, costly, resolve_route, selection

def dispatch(db, role, prompt, root, kind="code", timeout=180, *, expected=None, selection=None):
    if (selection is None and role not in MODELS) or not prompt.strip() or len(prompt) > 50000:
        raise ValueError("Confirm a known role and provide a bounded prompt")
    exe = shutil.which("codex")
    if not exe:
        raise RuntimeError("Codex CLI unavailable")
    model, effort = selection if selection is not None else MODELS[role]
    started = time.monotonic()
    success = False
    usage = {}
    seen = []
    actual = None
    thread_id = None
    answer = ""
    returncode = None
    fault = None
    rerouted = False
    try:
        # Keep the user's authentication but exclude configured tools and remote base URLs.
        env = os.environ.copy()
        for name in ("OPENAI_BASE_URL", "OPENAI_API_BASE", "CODEX_OPENAI_BASE_URL", "CHATGPT_BASE_URL",
                     "NVIDIA_API_KEY", "OPENROUTER_API_KEY"):
            env.pop(name, None)
        with tempfile.TemporaryDirectory(prefix="antos-cli-") as tmp:
            command = [
                exe, "exec", "--ephemeral", "--ignore-user-config", "--json",
                "--sandbox", "read-only", "--skip-git-repo-check", "-m", model,
                "-c", f'model_reasoning_effort="{effort}"', "-c", 'model_provider="openai"',
                "-c", 'approval_policy="never"', "-c", 'web_search="disabled"',
            ]
            for name in ("apps", "plugins", "memories", "shell_tool"):
                command += ["-c", f"features.{name}=false"]
            command += ["-c", "agents.enabled=false", "-"]
            result = subprocess.run(
                command, input=prompt, text=True, encoding="utf-8", errors="replace",
                capture_output=True, cwd=tmp, timeout=timeout, env=env, check=False,
            )
        returncode = result.returncode
        for line in result.stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind_name = event.get("type")
            seen.append(kind_name)
            if kind_name == "thread.started" and isinstance(event.get("thread_id"), str):
                thread_id = event["thread_id"]
            if kind_name == "turn.completed" and isinstance(event.get("usage"), dict):
                usage = event["usage"]
            item = event.get("item")
            if kind_name == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message":
                text = item.get("text")
                if isinstance(text, str):
                    answer = text
            # This client currently omits provider model on ordinary CLI turn events.
            # Only a model explicitly reported by an event may fill this field.
            if kind_name == "model.rerouted" and isinstance(event.get("to_model"), str):
                actual = event["to_model"]
            if kind_name in ("error", "turn.failed"):
                error = event.get("error")
                message = event.get("message") or (error.get("message") if isinstance(error, dict) else "")
                if isinstance(message, str):
                    lower = message.lower()
                    if any(marker in lower for marker in ("usage limit", "rate limit", "429", "quota")):
                        fault = "quota"
                    elif any(marker in lower for marker in ("model not found", "model_not_found", "modelnotfound", "model is not supported", "unsupported model", "does not support this model")):
                        fault = "model_unavailable"
        rerouted = actual is not None and actual != model
        if rerouted:
            fault = 'model_rerouted'
        success = returncode == 0 and "turn.completed" in seen and bool(answer.strip()) and not rerouted
    except subprocess.TimeoutExpired:
        fault = "timeout"
    except OSError:
        fault = "launch_failed"
    finally:
        if expected is not None and success:
            verified = answer.strip() == expected
        else:
            verified = None
        elapsed = time.monotonic() - started
        record_id = runtime.record(
            db, role, kind, elapsed, token(usage.get("input_tokens")), token(usage.get("output_tokens")),
            success, verified, source="codex-cli", requested_model=model, reported_model=actual,
            cached_input_tokens=token(usage.get("cached_input_tokens")),
        )
    return {
        "requested_model": model, "requested_effort": effort, "actual_model": actual, "actual_effort": None, "rerouted": rerouted, "thread_id": thread_id, "success": success, "answer": answer,
        "returncode": returncode, "events": seen, "quota": None, "fault": fault,
        "record_id": record_id, "seconds": elapsed,
        "usage": {key: token(usage.get(key)) for key in ("input_tokens", "output_tokens", "cached_input_tokens")},
    }

def token(value):
    return value if type(value) is int and value >= 0 else None

def python_module(relative):
    path = Path(relative)
    parts = list(path.with_suffix("").parts)
    if parts[0] == "src" and len(parts) > 1:
        parts.pop(0)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)

def candidates_for_import(node, source, module_name):
    if isinstance(node, ast.Import):
        for alias in node.names:
            yield alias.name, (alias.name,)
    elif isinstance(node, ast.ImportFrom):
        target = node.module or ""
        prefix = "." * node.level + target
        if node.level:
            package = module_name.split(".") if Path(source).name == "__init__.py" else module_name.split(".")[:-1]
            parent = node.level - 1
            if parent > len(package):
                yield prefix, ()
                return
            module_parts = package[:len(package) - parent]
            target = ".".join(module_parts + ([target] if target else []))
        for alias in node.names:
            child = ".".join(part for part in (target, alias.name) if part)
            yield prefix or alias.name, (child, target)

def declared_dependencies(root):
    output = {}
    pyproject = root / "pyproject.toml"
    node = root / "package.json"
    try:
        if pyproject.is_file() and not pyproject.is_symlink() and pyproject.stat().st_size <= 1_000_000:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            project = data.get("project", {})
            output["python"] = {
                "dependencies": project.get("dependencies", []),
                "optional_dependencies": project.get("optional-dependencies", {}),
            }
    except (OSError, ValueError):
        output["python_error"] = "Could not read pyproject.toml"
    try:
        if node.is_file() and not node.is_symlink() and node.stat().st_size <= 1_000_000:
            data = json.loads(node.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                output["node"] = {key: data.get(key, {}) for key in ("dependencies", "devDependencies", "peerDependencies")}
    except (OSError, ValueError):
        output["node_error"] = "Could not read package.json"
    return output

def dependencies(root):
    root = Path(root).resolve()
    inventory = runtime.index(root)
    sources = [entry for entry in inventory["files"] if entry["path"].endswith(".py") and entry["bytes"] <= 1_000_000]
    module_paths = {}
    for entry in sources:
        name = python_module(entry["path"])
        module_paths.setdefault(name, []).append(entry["path"])
    edges = []
    errors = []
    symbols = []
    graph = {}
    for entry in sources:
        relative = entry["path"]
        try:
            tree = ast.parse((root / relative).read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, SyntaxError):
            errors.append(relative)
            continue
        graph.setdefault(relative, set())
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                symbols.append({"file": relative, "name": node.name, "type": type(node).__name__, "line": node.lineno})
            for raw, names in candidates_for_import(node, relative, python_module(relative)):
                targets = next((module_paths[name] for name in names if name in module_paths and name), [])
                target = targets[0] if len(targets) == 1 else None
                if target and target != relative:
                    graph[relative].add(target)
                edges.append({"source": relative, "import": raw, "target": target,
                              "resolution": "local" if target else ("ambiguous" if targets else "unresolved")})
    first_cycle = None
    try:
        graphlib.TopologicalSorter(graph).prepare()
    except graphlib.CycleError as error:
        first_cycle = error.args[1]
    return {"edges": edges, "parse_errors": errors, "symbols": symbols, "cycle": first_cycle,
            "manifests": declared_dependencies(root), "truncated": inventory["truncated"],
            "scope": "Python static local imports; Node/Python declared dependencies; no execution or environment resolution"}

def dashboard(db, path):
    columns = [
        ("model", "Route"), ("source", "Source"), ("kind", "Task"),
        ("requested_model", "Requested model"), ("reported_model", "Reported model"),
        ("calls", "Records"), ("seconds", "Observed seconds"), ("input_tokens", "Input tokens"),
        ("known_input_calls", "Input measurements"), ("cached_input_tokens", "Cached input"),
        ("output_tokens", "Output tokens"), ("known_output_calls", "Output measurements"),
        ("successes", "Completed"), ("verified_count", "Checked"), ("verified_passes", "Passed"),
    ]
    def field(value):
        return html.escape("unknown" if value is None else str(value))
    head = "".join(f"<th scope='col'>{label}</th>" for _, label in columns)
    rows = "".join(
        "<tr>" + "".join(f"<td>{field(record.get(key))}</td>" for key, _ in columns) + "</tr>"
        for record in runtime.report(db)
    )
    template = """<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>ANTOS usage</title>
<style>
body{font:15px system-ui;margin:clamp(1rem,3vw,3rem);background:#f5f7fb;color:#14243a}
main{max-width:90rem;margin:auto} h1{margin-bottom:.55rem} p{max-width:65ch}
input{display:block;width:min(34rem,100%);box-sizing:border-box;padding:.65rem;margin:.5rem 0 1rem}
section{overflow:auto;background:white;border:1px solid #d6dfea;border-radius:8px}
table{width:100%;border-collapse:collapse;text-align:left}td,th{padding:.6rem;border-bottom:1px solid #d6dfea}
thead{position:sticky;top:0;background:#e8eef8} tr[hidden]{display:none}
</style><main><h1>ANTOS usage</h1>
<p>Recorded observations. Unknown metrics are excluded from totals. Subscription quota is separate.</p>
<label for="filter">Filter by route, source or task</label><input id="filter" type="search" autocomplete="off">
<p id="count" aria-live="polite"></p>
<section tabindex="0" aria-label="Usage measurements"><table><thead><tr>@HEAD@</tr></thead><tbody>@ROWS@</tbody></table></section>
</main><script>
const input = document.getElementById('filter');
const rows = [...document.querySelectorAll('tbody tr')];
function filter() {
  const pattern = input.value.toLowerCase();
  let visible = 0;
  for (const row of rows) {
    row.hidden = !row.textContent.toLowerCase().includes(pattern);
    if (!row.hidden) visible++;
  }
  document.getElementById('count').textContent = visible + ' of ' + rows.length + ' rows';
}
input.addEventListener('input', filter);
filter();
</script></html>
"""
    Path(path).write_text(template.replace("@HEAD@", head).replace("@ROWS@", rows), encoding="utf-8")

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=runtime.DEFAULT_DB)
    command = parser.add_subparsers(dest="cmd", required=True)
    a = command.add_parser("dispatch")
    a.add_argument("--role", choices=MODELS, required=True)
    a.add_argument("--prompt-file", type=Path, required=True)
    a.add_argument("--kind", default="code")
    a.add_argument("--approve-call", action="store_true")
    a.add_argument("--pinned", action="store_true", help="Use the fixed profile instead of resolving its GPT-6 family")
    a.add_argument("--escalation-reason")
    command.add_parser("dependencies").add_argument("root")
    command.add_parser("dashboard").add_argument("path")
    a = command.add_parser("quota")
    a.add_argument("--codex", action="store_true")
    a.add_argument("--openrouter", action="store_true")
    a.add_argument("--activity", action="store_true")
    command.add_parser("headroom")
    args = parser.parse_args()
    if args.cmd == "dispatch":
        if not args.approve_call:
            parser.error("Explicit approval required for CLI model calls")
        model, effort = MODELS[args.role]
        if costly({'model':model,'effort':effort}) and not (args.escalation_reason or '').strip():
            parser.error("Give a reason for the expensive model route")
        if not args.pinned:
            import native_capture
            role = next(key for key, name in ROLES.items() if name == args.role)
            try:
                chosen = resolve_route({"provider":"codex","role":role}, native_capture.model_catalog())
                model, effort = selection(chosen)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
                parser.error("No verified compatible model catalog route: " + type(error).__name__)
    if args.cmd == "dependencies":
        result = dependencies(args.root)
    elif args.cmd == "quota":
        from quota import report
        result = report(args.codex or args.activity, args.openrouter, args.activity)
    elif args.cmd == "headroom":
        from headroom_adapter import doctor
        result = doctor()
    else:
        with runtime.open_db(args.db) as db:
            if args.cmd == "dispatch":
                result = dispatch(db, args.role, args.prompt_file.read_text(encoding="utf-8-sig"), None, args.kind,
                                  selection=(model, effort))
            else:
                dashboard(db, args.path)
                result = {"path": args.path}
    print(json.dumps(result, ensure_ascii=True, indent=2))

if __name__ == "__main__":
    main()
