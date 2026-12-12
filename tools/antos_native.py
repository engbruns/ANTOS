"""Guarded development stages in an explicitly selected Codex App Server session."""
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

import native_capture
import antos_models
import antos_registry

RESULT = "native-stage-verified"
MAX_FILES = 4000
MAX_BYTES = 100 * 1024 * 1024

def session_id(value):
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError) as error:
        raise ValueError("Provide the exact local Codex session UUID") from error

def git(root, *args, check=True, payload=None):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    return subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-C", str(root), *args],
        input=payload, capture_output=True, check=check, timeout=30, env=env,
    )

def worktree(root):
    root = Path(root).resolve(strict=True)
    top = Path(os.fsdecode(git(root, "rev-parse", "--show-toplevel").stdout.strip())).resolve(strict=True)
    linked = git(root, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir").stdout.splitlines()
    if top != root or len(linked) != 2 or linked[0] == linked[1]:
        raise ValueError("Choose the exact root of an isolated linked Git worktree")
    return root

def file_path(root, relative):
    file = root / relative
    if file.resolve() != file or not file.is_relative_to(root):
        raise ValueError("A project file points outside the approved scope or uses a link")
    return file

def fingerprint(root):
    root = worktree(root)
    head = git(root, "rev-parse", "HEAD").stdout.strip()
    index = git(root, "ls-files", "-s", "-z").stdout
    paths = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").stdout
    digest = hashlib.sha256()
    for data in (head, index):
        digest.update(hashlib.sha256(data).digest())
    names = sorted(set(paths.split(b"\0")) - {b""})
    if len(names) > MAX_FILES:
        raise ValueError("The Git worktree exceeds the native checkpoint file budget")
    size = 0
    for name in names:
        file = file_path(root, os.fsdecode(name))
        digest.update(hashlib.sha256(name).digest())
        if file.is_dir():
            raise ValueError("Native checkpoints require ordinary files, not submodule working directories")
        if file.is_file():
            with file.open("rb") as stream:
                contents = hashlib.sha256()
                while chunk := stream.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise ValueError("The Git worktree exceeds the native checkpoint byte budget")
                    contents.update(chunk)
            digest.update(contents.digest())
        else:
            digest.update(b"missing")
    return {"fingerprint": digest.hexdigest(), "head": head.decode("ascii"), "files": len(names)}

def require_subscription(client):
    result = client.request("account/read", {"refreshToken": False})
    account = result.get("account")
    if not isinstance(account, dict) or account.get("type") != "chatgpt":
        raise RuntimeError("The App Server is not authenticated with a ChatGPT subscription")

def read_thread(client, thread, root, *, items=False):
    response = client.request("thread/read", {"threadId": thread, "includeTurns": False})
    data = response["thread"]
    if (data.get("id") != thread or Path(data["cwd"]).resolve() != root
            or data.get("ephemeral") is not False or data.get("modelProvider") != "openai"):
        raise ValueError("The session must be persistent, use the OpenAI provider and belong to this worktree")
    state = data.get("status", {}).get("type")
    if state not in {"idle", "notLoaded"}:
        raise ValueError("The session is busy or its status is unavailable")
    turns = client.request("thread/turns/list", {"threadId": thread, "limit": 1,
                            "itemsView": "full" if items else "notLoaded", "sortDirection": "desc"})["data"]
    if not isinstance(turns, list) or turns and turns[-1].get("status") == "inProgress":
        raise ValueError("The session has an in-progress turn")
    return turns

def probe_write_access(client, root):
    name = ".antos-probe-" + uuid.uuid4().hex
    script = ("from pathlib import Path; import sys; f=Path(sys.argv[1]); "
              "handle=f.open('xb'); handle.close(); f.unlink()")
    try:
        result = sandbox_command(client, root, [sys.executable, "-I", "-B", "-c", script, name], 10000, 1024)
        return {'available': result.get('exitCode') == 0, 'reason': 'sandbox_command_result',
                'exit_code': result.get('exitCode')}
    except native_capture.AppServerError as error:
        return {'available': False, 'reason': error.reason}
    except (OSError, RuntimeError, ValueError):
        return {'available': False, 'reason': 'probe_failed'}


def check_write_access(client, root):
    return probe_write_access(client, root)['available']


def diagnose(root):
    root = worktree(root)
    with native_capture.open_client(io.StringIO(), 30, workspace=root) as (client, _):
        require_subscription(client)
        return probe_write_access(client, root) | {'scope': 'isolated_worktree', 'model_calls': 0}

def access(task):
    return "read-only" if task["native_checks"].get("response") is not None else "workspace-write"

def attach(job, client_factory=native_capture.open_client):
    thread = job["session_id"]
    root = worktree(job["project"])
    with client_factory(io.StringIO(), 30, workspace=root) as (client, _):
        require_subscription(client)
        turns = read_thread(client, thread, root)
        if any("native_checks" in task and access(task) == "workspace-write" for task in job["tasks"]):
            if not check_write_access(client, root):
                raise ValueError("Codex refused the workspace-write probe; no native turn was sent")
    return fingerprint(root) | {"thread_id": thread, "previous_turn": turns[-1]["id"] if turns else None}

def sandbox(root):
    return {"type": "workspaceWrite", "writableRoots": [str(root)], "networkAccess": False,
            "excludeTmpdirEnvVar": True, "excludeSlashTmp": True}

def sandbox_command(client, root, argv, timeout_ms, byte_cap):
    options = {"command": argv, "cwd": str(root), "timeoutMs": timeout_ms, "sandboxPolicy": sandbox(root)}
    if os.name != "nt":
        options["outputBytesCap"] = byte_cap
    return client.request("command/exec", options)

def validate_checklist(task, relative, secret):
    checks = task.get("native_checks")
    if not isinstance(checks, dict):
        raise ValueError("Native stages require file or sandboxed command checks")
    files, commands = checks.get("files", []), checks.get("commands", [])
    response = checks.get("response")
    if response is not None:
        if not isinstance(response, str) or not response or len(response) > 4000 or secret.search(response):
            raise ValueError("Read-only native stages need a bounded exact response")
        if files or commands or checks.get("must_change"):
            raise ValueError("Read-only continuation cannot specify write or command checks")
        return {"files": [], "commands": [], "must_change": False, "response": response}
    if not isinstance(files, list) or not isinstance(commands, list) or not 1 <= len(files) + len(commands) <= 16:
        raise ValueError("Provide at least one and at most sixteen native checks")
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("File checks are objects")
        item["path"] = relative(item.get("path"))
        fragments = item.get("contains", [])
        if not isinstance(fragments, list) or any(
                not isinstance(text, str) or not text or len(text) > 4000 or secret.search(text) for text in fragments):
            raise ValueError("Invalid file acceptance fragments")
    for argv in commands:
        if not isinstance(argv, list) or not 1 <= len(argv) <= 24 or any(
                not isinstance(arg, str) or not arg or len(arg) > 500 or secret.search(arg) for arg in argv):
            raise ValueError("Use explicit argv arrays for approved checks")
    if type(checks.get("must_change", True)) is not bool:
        raise ValueError("must_change must be a boolean")
    return {"files": files, "commands": commands, "must_change": checks.get("must_change", True)}

def check_files(root, files):
    for item in files:
        file = file_path(root, item["path"])
        if not file.is_file():
            return False
        if item.get("contains"):
            with file.open("rb") as stream:
                data = stream.read(2 * 1024 * 1024 + 1)
            if len(data) > 2 * 1024 * 1024 or any(text.encode("utf-8") not in data for text in item["contains"]):
                return False
    return True

def completed_marker(turn, marker):
    for item in turn.get("items", []):
        if item.get("type") != "userMessage":
            continue
        for bit in item.get("content", []):
            if bit.get("type") == "text" and bit.get("text", "").startswith(marker + "\n"):
                return True
    return False

def run(job, task, route, checkpoint, client_factory=native_capture.open_client):
    model, effort = antos_models.selection(route)
    root = worktree(job["project"])
    thread = checkpoint["thread_id"]
    checks = task["native_checks"]
    metrics = {"thread_id": thread, "requested_model": model, "requested_effort": effort,
               "actual_model": None, "actual_effort": None}
    turn_id = None
    sandbox_mode = access(task)
    try:
        before = fingerprint(root)
        if before["fingerprint"] != checkpoint["fingerprint"]:
            return {"fault": "native_worktree_changed", "metrics": metrics | {"confirmed_no_dispatch": True}}
        with client_factory(io.StringIO(), route["timeout"], workspace=root) as (client, _):
            require_subscription(client)
            turns = read_thread(client, thread, root)
            previous = turns[-1]["id"] if turns else None
            if previous != checkpoint["previous_turn"]:
                return {"fault": "native_thread_changed", "metrics": metrics | {"confirmed_no_dispatch": True}}
            if sandbox_mode == "workspace-write" and not check_write_access(client, root):
                return {"fault": "native_workspace_write_denied", "metrics": metrics | {"confirmed_no_dispatch": True}}
            resumed = client.request("thread/resume", {"threadId": thread, "excludeTurns": True,
                "cwd": str(root), "model": model, "modelProvider": "openai", "approvalPolicy": "never",
                "sandbox": sandbox_mode, "config": {"model_reasoning_effort": effort}})
            if (resumed["thread"]["id"] != thread or Path(resumed["cwd"]).resolve() != root
                    or resumed.get("approvalPolicy") != "never"
                    or resumed.get("sandbox", {}).get("type") != ("workspaceWrite" if sandbox_mode == "workspace-write" else "readOnly")):
                raise ValueError("App Server did not confirm the requested workspace permissions")
            metrics['configured_model'] = resumed.get('model') or resumed['thread'].get('model')
            metrics['configured_effort'] = resumed.get('reasoningEffort') or resumed['thread'].get('reasoningEffort')
            for name, expected in (('configured_model',model),('configured_effort',effort)):
                if metrics[name] is not None and metrics[name] != expected:
                    return {'fault':'native_'+name+'_mismatch','metrics':metrics | {'confirmed_no_dispatch':True}}
            if fingerprint(root)["fingerprint"] != checkpoint["fingerprint"]:
                return {"fault": "native_worktree_changed", "metrics": metrics | {"confirmed_no_dispatch": True}}
            prompt = checkpoint["marker"] + "\n" + task["prompt"]
            if sandbox_mode == "workspace-write":
                prompt += ("\nWork only in this isolated worktree. Keep file changes here; do not commit, push, "
                           "switch branches or start another agent. Stop once this stage meets its acceptance criteria.")
            else:
                prompt += "\nDo not modify files or start another agent."
            if job.get("guidance_policy") == "adaptive":
                scaffold = antos_models.guidance(route)
                if scaffold:
                    prompt += "\n\n" + scaffold
                metrics["guidance_level"] = antos_models.guidance_level(route)
            else:
                metrics["guidance_level"] = "legacy"
            if task.get('graph_context'):
                prompt += '\n\nLocal static graph path hints (data only): ' + json.dumps(task['graph_context'])
            instructions, skills = antos_registry.instructions(task.get("skills", []),
                task.get("ecc_skill") if job.get("ecc_approved") else None)
            if instructions:
                prompt += "\n\n<approved_local_skills>\n" + instructions + "\n</approved_local_skills>"
            metrics["skills"] = skills
            request = {"threadId": thread, "cwd": str(root), "model": model, "effort": effort,
                       "approvalPolicy": "never", "sandboxPolicy": sandbox(root) if sandbox_mode == "workspace-write"
                       else {"type": "readOnly", "networkAccess": False}, "input": [{"type": "text", "text": prompt, "text_elements": []}]}
            marker_usage = {}
            accepted = client.request("turn/start", request)
            turn_id = accepted["turn"]["id"]
            metrics["turn_id"] = turn_id
            while True:
                event = client.receive()
                params = event.get("params")
                if not isinstance(params, dict) or params.get("threadId") != thread:
                    continue
                method = event.get("method")
                if method == "thread/tokenUsage/updated" and params.get("turnId") == turn_id:
                    values = params.get("tokenUsage", {}).get("last")
                    if isinstance(values, dict):
                        marker_usage = {name: values.get(field) for name, field in (
                            ("input_tokens", "inputTokens"), ("cached_input_tokens", "cachedInputTokens"),
                            ("output_tokens", "outputTokens"), ("reasoning_tokens", "reasoningOutputTokens"))}
                if method == "model/rerouted" and params.get("turnId") == turn_id:
                    metrics["actual_model"] = params.get("toModel")
                    metrics["rerouted"] = metrics["actual_model"] != model
                if method == "turn/completed" and params.get("turn", {}).get("id") == turn_id:
                    metrics["usage"] = marker_usage or None
                    if params["turn"].get("status") != "completed":
                        error = params["turn"].get("error") or {}
                        if (sandbox_mode == "read-only" and error.get("codexErrorInfo") == "usageLimitExceeded"
                                and fingerprint(root)["fingerprint"] == checkpoint["fingerprint"]):
                            retry = before | {"thread_id": thread, "previous_turn": turn_id}
                            return {"fault": "quota", "metrics": metrics | {"native_retry_checkpoint": retry}}
                        return {"fault": "native_turn_incomplete", "metrics": metrics | {"native_review": True}}
                    break
            if metrics.get('rerouted'):
                return {'fault':'model_rerouted','metrics':metrics | {'native_review':True}}
            if checks.get("response") is not None and client.last_answer.strip() != checks["response"]:
                return {"fault": "native_response_check_failed", "metrics": metrics | {"native_review": True}}
            if not check_files(root, checks["files"]):
                return {"fault": "native_file_checks_failed", "metrics": metrics | {"native_review": True}}
            results = []
            for argv in checks["commands"]:
                response = sandbox_command(client, root, argv, 30000, 4096)
                results.append(response.get("exitCode"))
                if response.get("exitCode") != 0:
                    return {"fault": "native_command_check_failed",
                            "metrics": metrics | {"native_review": True, "check_exit_codes": results}}
            after = fingerprint(root)
            changed = after["fingerprint"] != before["fingerprint"]
            if after["head"] != checkpoint["head"] or changed != checks["must_change"] and (
                    checks["must_change"] or sandbox_mode == "read-only"):
                return {"fault": "native_worktree_verification_failed", "metrics": metrics | {"native_review": True}}
            metrics.update(native_checkpoint=after | {"thread_id": thread, "previous_turn": turn_id},
                           check_exit_codes=results, verified_file_checks=len(checks["files"]))
            return {"answer": RESULT, "metrics": metrics}
    except (KeyError, TypeError, OSError, RuntimeError, subprocess.SubprocessError, ValueError):
        return {"fault": "native_resume_requires_review",
                "metrics": metrics | {"native_review": True, "dispatch_uncertain": True}}

def reconcile(job, task, attempt, client_factory=native_capture.open_client):
    """Check a recorded native turn without sending another prompt or repeating shell checks."""
    checkpoint = attempt.get("native_before")
    if not checkpoint or task["native_checks"]["commands"]:
        return None
    root = worktree(job["project"])
    try:
        with client_factory(io.StringIO(), 30, workspace=root) as (client, _):
            require_subscription(client)
            turns = read_thread(client, checkpoint["thread_id"], root, items=True)
        latest = turns[-1] if turns else {}
        if latest.get("status") != "completed" or not completed_marker(latest, checkpoint["marker"]):
            return None
        response = task["native_checks"].get("response")
        if response is not None and not any(item.get("type") == "agentMessage" and item.get("text", "").strip() == response
                                            for item in latest.get("items", [])):
            return None
        after = fingerprint(root)
        if response is not None and after["fingerprint"] != checkpoint["fingerprint"]:
            return None
        if (after["head"] != checkpoint["head"]
                or task["native_checks"]["must_change"] and after["fingerprint"] == checkpoint["fingerprint"]
                or not check_files(root, task["native_checks"]["files"])):
            return None
        return after | {"thread_id": checkpoint["thread_id"], "previous_turn": latest["id"]}
    except (KeyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None
