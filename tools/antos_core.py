"""ANTOS policy, durable graph and verified strategy memory."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path, PurePosixPath
import re
import sqlite3
import time

import antos_models
import antos_native
import antos_alarm
import antos_gate
import antos_patch
import antos_project
import antos_registry
import antos_tsr

MODES = {"low": 8.0, "medium": 50.0, "high": 100.0, "nightmare": 100.0}
POLICIES = {"single_window", "multi_window", "until_complete"}
LOCAL = {"managed-local", "ollama", "lmstudio", "local-openai"}
EXTERNAL = {"nvidia", "openrouter", "magpie"}
PROVIDERS = LOCAL | EXTERNAL | {"tool", "codex"}
ROLES = antos_models.ROLES
GROUPS = {"scout","analysis","architecture","implementation","verification","documentation","data","science","integration"}
OPERATIONS = {"sum", "count", "sha256", "concat", "replace", "apply-patch", "research"}
SECRET = re.compile(r"(?i)(?:nvapi-|sk-or-v1-|sk-proj-)[a-z0-9_-]{16,}|-----BEGIN [A-Z ]*PRIVATE KEY-----")
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
TERMINAL = {"completed", "cancelled", "blocked"}
RANK = {"tool": 0, "managed-local": 1, "ollama": 1, "lmstudio": 1, "local-openai": 1,
        "nvidia": 2, "openrouter": 2, "magpie": 2, "codex": 3}
DEFAULT_FEATURES = {"decomposition": True, "recruitment": True, "stigmergy": True,
                    "memory": True, "budget": True, "switching": True}
RESET_DRIFT_SECONDS = 90

def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)

def percent(value, minimum=0, maximum=100):
    if type(value) not in (int, float) or not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(f"Expected a finite percentage from {minimum} to {maximum}")
    return float(value)

def identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError("Invalid task, profile, or job identifier")
    return value

def relative(value):
    if not isinstance(value, str) or "\\" in value or ":" in value:
        raise ValueError("Use a project-relative POSIX path")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in ("..", ".") for part in path.parts) or not path.parts:
        raise ValueError("Path must remain inside the selected directory")
    return path.as_posix()

def conflict(a, b):
    a_graph = a.get('graph_context', {}).get('neighbor_paths', ())
    b_graph = b.get('graph_context', {}).get('neighbor_paths', ())
    if a.get('writes') and b.get('writes') and (set(a['writes']) & set(b_graph) or set(b['writes']) & set(a_graph)):
        return True
    for left in a.get("writes", []):
        prefix = PurePosixPath(left.casefold())
        for right in b.get("writes", []):
            other = PurePosixPath(right.casefold())
            if prefix.is_relative_to(other) or other.is_relative_to(prefix):
                return True
    return False

def validate_job(raw, project=None):
    if not isinstance(raw, dict):
        raise ValueError("Job must be a JSON object")
    job = dict(raw)
    job["id"] = identifier(job.get("id"))
    job["profile"] = identifier(job.get("profile", "local"))
    job["mode"] = str(job.get("mode", "low")).lower()
    if job["mode"] not in MODES:
        raise ValueError("Unknown mode")
    nightmare = job["mode"] == "nightmare"
    job["policy"] = job.get("policy", "until_complete" if nightmare else "single_window")
    if job["policy"] not in POLICIES:
        raise ValueError("Unknown window policy")
    job["max_windows"] = job.get("max_windows", None if nightmare and job["policy"] != "single_window" else 1)
    window_count = job["max_windows"]
    if not (nightmare and window_count is None) and (type(window_count) is not int or window_count < 1
                                                     or not nightmare and window_count > 30):
        raise ValueError("Choose a bounded number of windows")
    if job["policy"] == "single_window" and job["max_windows"] != 1:
        raise ValueError("Single-window jobs require max_windows=1")
    job["parallel"] = job.get("parallel", 1)
    if type(job["parallel"]) is not int or not 1 <= job["parallel"] <= 4:
        raise ValueError("Parallel capacity must be between one and four")
    mode_cap = MODES[job["mode"]] if job["mode"] != "low" else 10
    job["cap_pp"] = percent(job.get("window_cap_pp", job.get("cap_pp", MODES[job["mode"]])), 0.01, mode_cap)
    job["window_cap_pp"] = job["cap_pp"]
    # Old specs used cap_pp as the task ceiling; keep that consent after upgrade.
    total = job.get("total_cap_pp", None if nightmare else job["cap_pp"])
    job["total_cap_pp"] = (None if nightmare and total is None else
                           percent(total, 0.01, mode_cap * window_count if window_count else float("inf")))
    job["week_reserve_pp"] = percent(job.get("week_reserve_pp", 1))
    job["reserve_pp"] = percent(job.get("reserve_pp", 1), 0)
    if nightmare and job.get("week_cap_pp") is None:
        job["week_cap_pp"] = 100.0
    if job.get("week_cap_pp") is not None:
        job["week_cap_pp"] = percent(job["week_cap_pp"], 0.01)
    money = job.get("external_cap_usd", 0)
    if type(money) not in (int, float) or not math.isfinite(money) or money < 0:
        raise ValueError("Specify a finite external dollar budget")
    job["external_cap_usd"] = money
    flags = job.get("features", {})
    if not isinstance(flags, dict) or set(flags) - DEFAULT_FEATURES.keys() or any(type(v) is not bool for v in flags.values()):
        raise ValueError("Invalid feature switches")
    job["features"] = DEFAULT_FEATURES | flags
    job["model_policy"] = job.get("model_policy", "family")
    if job["model_policy"] not in ("family", "pinned"):
        raise ValueError("Choose family or pinned model policy")
    job["guidance_policy"] = job.get("guidance_policy", "adaptive")
    if job["guidance_policy"] not in ("adaptive", "legacy"):
        raise ValueError("Choose adaptive or legacy guidance policy")
    # The ablation switch is usable for simulation only; live quota gates cannot be disabled.
    job["project"] = str(Path(project or job.get("project", ".")).resolve(strict=True))
    if not Path(job["project"]).is_dir():
        raise ValueError("The project root must be a directory")
    items = job.get("tasks")
    if not isinstance(items, list) or not 1 <= len(items) <= 200:
        raise ValueError("Provide one to 200 explicit tasks")
    for name in ("goal", "session_id"):
        if name in job and (not isinstance(job[name], str) or len(job[name]) > 4000 or SECRET.search(job[name])):
            raise ValueError("Invalid job metadata")
    for name in ("not_before", "after_window_reset", "expires_at"):
        if name in job:
            value = job[name]
            if type(value) not in (float, int) or not math.isfinite(value) or not 0 <= value <= 4102444800:
                raise ValueError(f"{name} must be an absolute UTC Unix timestamp")
    if job.get("expires_at", float("inf")) <= max(job.get("not_before", 0), job.get("after_window_reset", 0)):
        raise ValueError("The job deadline must follow its wait boundary")
    grace = job.get("reset_grace_seconds", 300 if nightmare or job.get("session_id") else 0)
    if type(grace) is not int or not (300 if nightmare else 0) <= grace <= 600:
        raise ValueError("Invalid reset grace: NIGHTMARE requires 300–600 seconds")
    job["reset_grace_seconds"] = grace
    tasks, names = [], set()
    prior_native = None
    prior_patch = None
    for raw_task in items:
        if not isinstance(raw_task, dict):
            raise ValueError("Every task must be an object")
        task = dict(raw_task)
        task.pop('graph_context', None)  # Only the local extractor may provide this context.
        task.pop('research_provider', None)
        tid = task["id"] = identifier(task.get("id"))
        if tid in names:
            raise ValueError("Duplicate task id")
        names.add(tid)
        task["group"] = task.get("group", "analysis")
        if task["group"] not in GROUPS:
            raise ValueError("Choose a recognized functional group")
        task["depends_on"] = [identifier(x) for x in task.get("depends_on", [])]
        task["writes"] = [relative(x) for x in task.get("writes", [])]
        task["complexity"] = task.get("complexity", 1)
        if type(task["complexity"]) is not int or not 0 <= task["complexity"] <= 3:
            raise ValueError("Invalid task complexity")
        justification = task.get('escalation_reason')
        if justification is not None and (not isinstance(justification, str) or not justification.strip() or len(justification)>300 or SECRET.search(justification)):
            raise ValueError('Use a short non-secret justification for escalation')
        task["classification"] = task.get("classification", "private")
        if task["classification"] not in ("private", "public", "synthetic"):
            raise ValueError("Invalid data classification")
        if "prompt" in task and (not isinstance(task["prompt"], str) or len(task["prompt"]) > 4000 or SECRET.search(task["prompt"])):
            raise ValueError("Prompt exceeds the bound or contains a credential marker")
        if "file" in task:
            task["file"] = relative(task["file"])
        if "context_kind" in task and (task["context_kind"] != "log" or "file" not in task):
            raise ValueError("Only an explicit log input may use optional log compression")
        if "edit" in task:
            edit = task["edit"]
            if not isinstance(edit, dict):
                raise ValueError("Edit must be an object")
            edit["path"] = relative(edit.get("path"))
            edit["syntax"] = edit.get("syntax", "text")
            if edit["syntax"] not in {"text", "python", "json"}:
                raise ValueError("Unknown deterministic edit verifier")
            required = edit.get("required_text")
            if not isinstance(required, str) or not required or len(required) > 4000 or SECRET.search(required):
                raise ValueError("Supply an acceptance fragment for the edit")
            replacement = edit.get("replace")
            if replacement is not None:
                if (not isinstance(replacement, dict) or not replacement.get("old")
                        or any(not isinstance(replacement.get(key), str) or len(replacement[key]) > 4000
                               or SECRET.search(replacement[key]) for key in ("old", "new"))):
                    raise ValueError("Use a unique nonempty source fragment and bounded replacement")
            if "file" in task or task["classification"] != "private":
                raise ValueError("Edit context stays in its explicitly selected local project file")
            task["writes"] = list(dict.fromkeys([*task["writes"], edit["path"]]))
            task["expected"] = antos_project.RESULT
        skills = task.get("skills", [])
        if not isinstance(skills, list) or len(skills) > 2 or any(
                not isinstance(value, str) or value not in antos_registry.PACKAGED for value in skills):
            raise ValueError("Select at most two registered local competences")
        task["skills"] = skills
        ecc = task.get("ecc_skill")
        if ecc is not None:
            if (not isinstance(ecc, dict) or set(ecc) != {"name", "version", "sha256"} or len(skills) > 1
                    or not antos_registry.SKILL_NAME.fullmatch(str(ecc["name"]))
                    or not antos_registry.VERSION.fullmatch(str(ecc["version"]))
                    or not antos_registry.SHA256.fullmatch(str(ecc["sha256"]))):
                raise ValueError("Choose a single pinned and approved ECC skill")
        signals = task.get("mobilization")
        if signals is not None:
            fields = {"budget_gain", "time_gain", "quality_gain", "coordination_cost", "uncertainty"}
            if not isinstance(signals, dict) or set(signals) != fields:
                raise ValueError("Mobilization requires normalized gains, overhead and uncertainty")
            task["mobilization"] = {key: percent(value, 0, 1) for key, value in signals.items()}
        routes = task.get("routes")
        if 'research' in task:
            from antos_research import validate
            if (routes not in (None, [{'provider': 'tool', 'operation': 'research'}])
                    or 'file' in task or 'edit' in task or task.get('prompt') or task['writes']):
                raise ValueError('Research uses the selected tool, with typed inputs and no model prompt')
            task['research_provider'], task['research'] = validate(task['research'], relative)
            task['routes'] = routes = [{'provider': 'tool', 'operation': 'research'}]
        elif routes and any(isinstance(route, dict) and route.get('operation') == 'research' for route in routes):
            raise ValueError('A research route requires typed research input')
        if not isinstance(routes, list) or not 1 <= len(routes) <= 6:
            raise ValueError("Each task requires one to six explicit routes")
        seen = set()
        for route in routes:
            if not isinstance(route, dict) or route.get("provider") not in PROVIDERS:
                raise ValueError("Unsupported executor")
            # Resolved IDs and selection evidence are generated only by the controller.
            for field in ("_resolved_model", "_resolved_effort", "_resolution_basis"):
                if field in route:
                    raise ValueError("Runtime model resolution fields cannot be supplied by a job")
            provider = route["provider"]
            if "edit" in task and (provider not in {"tool", "codex"}
                                   or provider == "tool" and (route.get("operation") != "replace" or not task["edit"].get("replace"))
                                   or provider == "codex" and str(route.get("role", "")).startswith("astra")):
                raise ValueError("Project edits use a deterministic replacement or an internal implementation role")
            if provider == "tool" and route.get("operation") == "replace" and "edit" not in task:
                raise ValueError("The replacement operation requires an edit scope")
            if provider == "tool" and route.get("operation") not in OPERATIONS:
                raise ValueError("Unsupported deterministic operation")
            if provider == "codex":
                custom = model_selection(route)
                if (custom and not nightmare) or (not custom and route.get("role") not in ROLES):
                    raise ValueError("Specify a known role or choose an explicit model and effort in NIGHTMARE")
                if nightmare:
                    # Forecasts are reservations, not additional policy caps.
                    route.setdefault("estimate_pp", [0.1, float(task["complexity"] + 1)])
                    route.setdefault("estimate_week_pp", [0.01, float(task["complexity"] + 1) / 4])
            for field in ("estimate_pp", "estimate_week_pp") if provider == "codex" else ():
                if field not in route:
                    continue
                estimate = route[field]
                if not isinstance(estimate, list) or len(estimate) != 2:
                    raise ValueError(f"{field} needs a [low, high] estimate")
                if percent(estimate[0], 0.01) > percent(estimate[1], 0.01):
                    raise ValueError(f"{field} needs an ordered estimate")
            if provider == "codex":
                route["timeout"] = route.get("timeout", 180)
                if type(route["timeout"]) is not int or not 5 <= route["timeout"] <= 900:
                    raise ValueError("Choose a Codex timeout between 5 and 900 seconds")
            if provider in EXTERNAL | (LOCAL - {"managed-local"}):
                if not isinstance(route.get("model"), str) or not route["model"].strip():
                    raise ValueError("Specify an explicit provider model")
            if provider in EXTERNAL | LOCAL:
                route["max_tokens"] = route.get("max_tokens", 256)
                if type(route["max_tokens"]) is not int or not 1 <= route["max_tokens"] <= 2048:
                    raise ValueError("Choose a provider output limit from 1 to 2048 tokens")
            if provider in EXTERNAL and (type(route.get("max_cost_usd")) not in (int,float)
                    or not math.isfinite(route["max_cost_usd"]) or route["max_cost_usd"] < 0):
                raise ValueError("External routes require an explicit estimated dollar ceiling")
            key = route_key(route)
            if key in seen:
                raise ValueError("Duplicate route in one task")
            seen.add(key)
        patch_routes = [route for route in routes if route.get("operation") == "apply-patch"]
        if patch_routes or "approved_patch" in task:
            if (len(routes) != 1 or not patch_routes or patch_routes[0]["provider"] != "tool"
                    or "edit" in task or "file" in task or task["classification"] != "private"):
                raise ValueError("A patch stage must use only the local approved-patch operation")
            task["approved_patch"] = antos_patch.validate(task.get("approved_patch"), relative)
            task["writes"] = task["approved_patch"]["paths"]
            if prior_patch is not None and prior_patch not in task["depends_on"]:
                task["depends_on"].append(prior_patch)
            prior_patch = tid
            task["expected"] = antos_patch.RESULT
        native = [route for route in routes if route.get("native") is True]
        if native or "native_checks" in task:
            if (len(routes) != 1 or len(native) != 1 or native[0]["provider"] != "codex"
                    or not task.get("prompt")
                    or "edit" in task or "file" in task):
                raise ValueError("A native stage needs one explicit internal route and acceptance checks")
            job["session_id"] = antos_native.session_id(job.get("session_id"))
            task["native_checks"] = antos_native.validate_checklist(task, relative, SECRET)
            if antos_native.access(task)=="workspace-write" and antos_models.family(antos_models.selection(native[0])[0]) != "sol":
                raise ValueError("Native worktree edits require a Sol implementation route")
            if task["classification"] != "private":
                raise ValueError("Native development context must remain internal to Codex")
            if prior_native is not None and prior_native not in task["depends_on"]:
                task["depends_on"].append(prior_native)
            prior_native = tid
            task["expected"] = antos_native.RESULT
        if "expected" not in task and task.get("accept") != "transport" and 'research' not in task:
            raise ValueError("Provide an exact expected result, or explicitly accept transport only")
        tasks.append(task)
    pending = {t["id"]: set(t["depends_on"]) for t in tasks}
    if any(not deps <= names for deps in pending.values()):
        raise ValueError("Unknown dependency")
    selected = {task['id']: task.get('research_provider') for task in tasks}
    for task in tasks:
        if task.get('research_provider') == 'Verified report':
            kinds = {selected[task_id] for task_id in task['depends_on']}
            if (not {'Scrapling', 'Graphify'} <= kinds or kinds - {'Scrapling', 'Graphify', 'Context7'}
                    or not 2 <= len(task['depends_on']) <= 16):
                raise ValueError('The report requires verified Scrapling and Graphify predecessors, with optional Context7')
    done = set()
    while pending:
        ready = {tid for tid, deps in pending.items() if deps <= done}
        if not ready:
            raise ValueError("Dependency cycle")
        done |= ready
        for tid in ready:
            del pending[tid]
    if (prior_native is not None or prior_patch is not None) and any("edit" in task for task in tasks):
        raise ValueError("Keep native and bounded edit workflows in separate registered worktrees")
    if prior_native and prior_patch:
        raise ValueError("Register native and approved-patch stages separately")
    job["tasks"] = tasks
    antos_tsr.validate(job, relative, identifier)
    dump(job)
    return job

def route_key(route):
    if route["provider"] == "codex" and model_selection(route):
        return 'codex:custom:' + ':'.join(model_selection(route))
    return ":".join((route["provider"], str(route.get("role") or route.get("model") or route.get("operation") or "")))


def model_selection(route):
    if route.get("provider") != "codex" or not ({"model", "effort"} & route.keys()):
        return None
    model, effort = route.get("model"), route.get("effort")
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,119}", model):
        raise ValueError("Invalid Codex model ID")
    if not isinstance(effort, str) or effort not in {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}:
        raise ValueError("Choose an explicit supported Codex reasoning effort")
    return model, effort

def permitted(job, task, route, attempts):
    provider = route["provider"]
    if ("edit" in task or "approved_patch" in task or route.get("native") and antos_native.access(task) == "workspace-write") and not job.get("project_write_approved"):
        return False
    if provider in EXTERNAL:
        return (job.get("external_approved", False) and task["classification"] in ("public", "synthetic")
                and isinstance(task.get("prompt"), str) and bool(task["prompt"].strip()) and "file" not in task
                and (provider != "openrouter" or bool(route.get("upstream")))
                and (route["max_cost_usd"] > 0 or bool(route.get("pricing_source"))))
    if provider != "codex":
        return True
    mode = job["mode"]
    if antos_models.costly(route) and not task.get("escalation_reason"):
        return False
    if mode == "nightmare":
        return True
    role = route["role"]
    if role.startswith("astra"):
        if mode == "low" or (mode == "medium" and role != "astra-low"):
            return False
        if not task.get("critical") or len(task.get("prompt", "")) > 1200 or "file" in task:
            return False
        return sum(item["route"].startswith("codex:astra") for item in attempts) < (1 if mode == "medium" else 2)
    if mode == "low" and role == "sol-high":
        return False
    if role in ("sol-high", "sol-xhigh") and not task.get("escalation_reason"):
        return False
    if mode == "low" and role == "sol-xhigh":
        return (any(a["task"] == task["id"] and a["route"] == "codex:sol" and a["status"] == "failed" for a in attempts)
                and not any(a["route"] == "codex:sol-xhigh" for a in attempts))
    return True

def window_snapshot(response):
    value = response.get("codex") if isinstance(response, dict) else None
    row = (value.get("buckets") or {}).get("codex") if isinstance(value, dict) else None
    if not isinstance(row, dict):
        return None
    return {"hours": row.get("primary"), "week": row.get("secondary")}

def quota_values(snapshot, now):
    if not isinstance(snapshot, dict):
        return None
    try:
        data = []
        for name, duration in (("hours", 300), ("week", 10080)):
            row = snapshot[name]
            used, reset = percent(row["usedPercent"]), row["resetsAt"]
            if type(reset) not in (int, float) or not math.isfinite(reset) or reset <= now:
                return None
            if row.get("windowDurationMins") != duration:
                return None
            data.append((used, int(reset)))
        return tuple(data)
    except (KeyError, TypeError, ValueError):
        return None

def horizon(job, budget, reason, reset, now):
    maximum = job["max_windows"]
    if job["policy"] == "single_window" or maximum is not None and len(budget["windows"]) >= maximum:
        return "blocked", reason, None
    return "waiting_for_quota", reason, max(now + 1, reset + job.get("reset_grace_seconds", 0))

def gate(job, budget, snapshot, upper, now, *, weekly_upper=None):
    if upper is None:
        return "blocked", "estimate_required", None
    cap = job.get("week_cap_pp")
    if cap is None:
        return "blocked", "weekly_cap_required", None
    window_cap = job.get("window_cap_pp", job["cap_pp"])
    total_cap = job.get("total_cap_pp", job["cap_pp"])
    if upper > window_cap or total_cap is not None and budget["total_pp"] + upper > total_cap + 1e-9:
        return "blocked", "approved_budget_exhausted", None
    if weekly_upper is None or budget.get("unknown_week"):
        return "blocked", "weekly_estimate_required", None
    if weekly_upper > cap:
        return "blocked", "weekly_task_budget_exhausted", None
    values = quota_values(snapshot, now)
    if values is None:
        return "waiting_for_quota", "quota_unknown", now + 300
    (used, hours_reset), (week_used, week_reset) = values
    previous_reset = job.get("after_window_reset")
    if previous_reset is not None:
        wake = previous_reset + job["reset_grace_seconds"]
        if now < wake:
            return "waiting_for_quota", "waiting_for_window_reset", wake
        if not snapshot.get("measured_at") or hours_reset <= previous_reset:
            return "waiting_for_quota", "quota_unknown", now + 300
    hours_key = budget.get("current_hours_window", hours_reset)
    windows = budget["windows"] | {hours_key}
    if job["max_windows"] is not None and len(windows) > job["max_windows"]:
        return "blocked", "approved_windows_exhausted", None
    if budget["weeks"].get(week_reset, 0) + weekly_upper > cap + 1e-9:
        return horizon(job, budget, "weekly_task_budget_exhausted", week_reset, now)
    week_margin = 0.5 if 0 < week_used < 100 else 0
    if week_used + weekly_upper + job.get("week_reserve_pp", 1) + week_margin > 100:
        return horizon(job, budget, "weekly_window_exhausted", week_reset, now)
    if budget["by_window"].get(hours_key, 0) + upper > window_cap + 1e-9:
        return horizon(job, budget, "task_window_cap_exhausted", hours_reset, now)
    hours_margin = 0.5 if 0 < used < 100 else 0
    if used + upper + job["reserve_pp"] + hours_margin > 100:
        return horizon(job, budget, "window_exhausted", hours_reset, now)
    return "ready", None, None

def scout(job):
    internal = [task for task in job["tasks"] if all(route["provider"] == "codex" for route in task["routes"])]
    estimates = []
    for task in internal:
        known = [r["estimate_pp"] for r in task["routes"] if "estimate_pp" in r]
        if known:
            estimates.append(min(known, key=lambda x: x[1]))
    complete = len(estimates) == len(internal)
    interval = [round(sum(x[i] for x in estimates), 3) for i in range(2)] if complete else None
    cap = job.get("window_cap_pp", job["cap_pp"])
    total_cap = job.get("total_cap_pp", job["cap_pp"])
    highest = max((item[1] for item in estimates), default=0)
    needed_windows = math.ceil(interval[1] / cap) if interval is not None else None
    maximum = job["max_windows"]
    impossible = highest > cap or interval is not None and ((total_cap is not None and interval[1] > total_cap)
                                                          or (maximum is not None and needed_windows > maximum))
    return {
        "tasks": len(job["tasks"]), "groups": sorted({task["group"] for task in job["tasks"]}),
        "fast_path": len(job["tasks"]) == 1 and job["tasks"][0]["complexity"] <= 1,
        "internal_estimate_pp": interval, "estimate_source": "supplied upper envelopes" if estimates else None,
        "recommended_mode": ("medium" if interval[1] <= 50 else "high") if impossible and job["mode"] == "low" else
                            "high" if impossible and job["mode"] == "medium" else None,
        "needs_larger_budget": impossible, "windows_allowed": job["max_windows"],
        "window_cap_pp": cap, "total_cap_pp": total_cap, "estimated_minimum_windows": needed_windows,
        "weekly_cap_pp": job.get("week_cap_pp"),
    }

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, spec TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
    next_check REAL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS tasks(job TEXT NOT NULL, id TEXT NOT NULL, status TEXT NOT NULL, answer TEXT,
    verified INTEGER, PRIMARY KEY(job,id));
CREATE TABLE IF NOT EXISTS attempts(id INTEGER PRIMARY KEY, job TEXT NOT NULL, task TEXT NOT NULL,
    route TEXT NOT NULL, status TEXT NOT NULL, started REAL NOT NULL, seconds REAL,
    estimate_pp REAL, window TEXT, week TEXT, metrics TEXT, fault TEXT);
CREATE INDEX IF NOT EXISTS attempts_job ON attempts(job,id);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, job TEXT NOT NULL, time REAL NOT NULL,
    state TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outcomes(profile TEXT NOT NULL, route TEXT NOT NULL, group_name TEXT NOT NULL,
    task_key TEXT NOT NULL, time REAL NOT NULL, reward REAL NOT NULL, PRIMARY KEY(profile,task_key));
CREATE INDEX IF NOT EXISTS outcome_route ON outcomes(profile,route,group_name,time);
CREATE TABLE IF NOT EXISTS quota_samples(profile TEXT NOT NULL, cohort TEXT NOT NULL, captured REAL NOT NULL,
    observed_pp REAL NOT NULL, sample_key TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS quota_windows(job TEXT NOT NULL, reset_at REAL NOT NULL, PRIMARY KEY(job,reset_at));
CREATE TABLE IF NOT EXISTS wait_backoff(job TEXT PRIMARY KEY, failures INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS graph_revisions(job TEXT NOT NULL, revision INTEGER NOT NULL,
    origins TEXT NOT NULL, PRIMARY KEY(job,revision));
CREATE TABLE IF NOT EXISTS executor_health(profile TEXT NOT NULL, route TEXT NOT NULL,
    failures INTEGER NOT NULL, reopen REAL NOT NULL, PRIMARY KEY(profile,route));
CREATE TABLE IF NOT EXISTS project_edits(job TEXT NOT NULL, task TEXT NOT NULL, attempt INTEGER PRIMARY KEY,
    path TEXT NOT NULL, before_sha256 TEXT NOT NULL, after_sha256 TEXT NOT NULL, proposal BLOB, state TEXT NOT NULL);
"""

@contextmanager
def database(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=15)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
        antos_alarm.install_schema(db)
        db.executescript(antos_gate.SCHEMA)
        db.executescript(antos_tsr.SCHEMA)
        yield db
    finally:
        db.close()

def emit(db, job, state, detail=None, now=None):
    db.execute("INSERT INTO events(job,time,state,detail) VALUES (?,?,?,?)",
               (job, time.time() if now is None else now, state, dump(detail or {})))

def submit(db, job, *, approved_scope=None):
    with db:
        if any("approved_patch" in task for task in job["tasks"]):
            if not job.get("patch_initial") or not job.get("project_write_approved"):
                raise ValueError("Fingerprint the isolated worktree and approve the patch before registration")
        if any("native_checks" in task for task in job["tasks"]):
            writes = any("native_checks" in task and antos_native.access(task) == "workspace-write" for task in job["tasks"])
            if not job.get("native_initial") or (writes and not job.get("project_write_approved")) or not job.get("codex_approved"):
                raise ValueError("Attach the native session and approve Codex and any requested worktree writes")
            db.execute("BEGIN IMMEDIATE")
            active = (json.loads(row["spec"]) for row in db.execute(
                "SELECT spec FROM jobs WHERE status NOT IN ('completed','cancelled','blocked')"))
            if any(other.get("native_initial") and
                   (other["session_id"] == job["session_id"] or Path(other["project"]) == Path(job["project"]))
                   for other in active):
                raise ValueError("The session or worktree is already bound to another active job")
        spec = job.get('acceptance')
        if spec is not None:
            antos_gate.register(db,job['id'],spec,job['project'],job.get('evidence_root',job['project']),
                                {task['id'] for task in job['tasks']})
            if approved_scope:
                antos_gate.approve_scope(db,job['id'],*approved_scope)
        db.execute("INSERT INTO jobs VALUES (?,?,?,NULL,?,?)",
                   (job["id"], dump(job), "queued", job.get("not_before"), time.time()))
        db.executemany("INSERT INTO tasks(job,id,status) VALUES (?,?,?)",
                       ((job["id"], item["id"], "pending") for item in job["tasks"]))
        emit(db, job["id"], "SCOUTING", scout(job))
        emit(db, job["id"], "CHECKPOINTING", {"pending": len(job["tasks"])})

def describe(db, job):
    row = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
    if row is None:
        raise ValueError("Unknown job")
    tasks = list(map(dict, db.execute("SELECT id,status,verified FROM tasks WHERE job=? ORDER BY rowid", (job,))))
    attempts = list(map(dict, db.execute("SELECT * FROM attempts WHERE job=? ORDER BY id", (job,))))
    for item in attempts:
        item["metrics"] = json.loads(item["metrics"]) if item["metrics"] else None
    spec = json.loads(row["spec"])
    edits = [dict(item) for item in db.execute(
        "SELECT task,path,before_sha256,after_sha256,state FROM project_edits WHERE job=? ORDER BY attempt", (job,))]
    dependencies = {t["id"]: t["depends_on"] for t in spec["tasks"]}
    held = budget(attempts)
    snapshots = [a["metrics"].get("quota_after") or a["metrics"].get("quota_before")
                 for a in attempts if a["metrics"]]
    observed = [a["metrics"].get("observed_cost_usd") for a in attempts
                if a["metrics"] and a["route"].split(":", 1)[0] in EXTERNAL]
    measured = [cost for cost in observed if cost is not None]
    resources = {
        "total_reserved_hours_pp": held["total_pp"],
        "reserved_hours_pp_by_window": held["by_window"],
        "reserved_week_pp_by_window": held["weeks"],
        "last_observed_quota": next((snap for snap in reversed(snapshots) if snap), None),
        "external_reported_cost_usd": sum(measured) if measured else None,
        "external_cost_observations": len(measured),
        "external_attempts": len(observed),
        "additional_attempts": len(attempts) - len({a["task"] for a in attempts}),
    }
    return {**{key: row[key] for key in ("id","status","reason","next_check","created")},
            "mode": spec["mode"], "policy": spec["policy"], "auto_resume": bool(spec.get("auto_resume")),
            "model_policy": spec.get("model_policy", "pinned"),
            "guidance_policy": spec.get("guidance_policy", "legacy"),
            "graph": dependencies, "groups": {t["id"]: t["group"] for t in spec["tasks"]}, "graph_revision": spec.get("graph_revision", 0),
            "project": spec["project"], "session_id": spec.get("session_id"),
            "resume_backend": "app-server" if spec.get("native_initial") else "local",
            "next_check_utc": datetime.fromtimestamp(row["next_check"], timezone.utc).isoformat()
            if row["next_check"] is not None else None, "project_edits": edits, "resources": resources, "verified_tasks": sum(t["verified"] == 1 for t in tasks),
            "after_window_reset": spec.get("after_window_reset"), "expires_at": spec.get("expires_at"),
            "alarm": antos_alarm.describe(db, job),
            "acceptance": antos_gate.inspect(db,job),
            "tsr": antos_tsr.describe(db, spec),
            "checkpoint": {"native": next((a["metrics"]["native_checkpoint"] for a in reversed(attempts)
                                             if a["metrics"] and "native_checkpoint" in a["metrics"]), spec.get("native_initial")),
                           "approved_patch": next((a["metrics"]["patch_checkpoint"] for a in reversed(attempts)
                                                     if a["metrics"] and "patch_checkpoint" in a["metrics"]), spec.get("patch_initial"))},
            "tasks": tasks, "attempts": attempts, "plan": scout(spec)}

def stats(db=None):
    if db is None:
        return {"source": "ANTOS job ledger", "jobs": {}, "attempts": 0, "tokens": None,
                "external_cost_usd": None, "native_verified_stages": 0}
    jobs = {row["status"]: row["count"] for row in
            db.execute("SELECT status,count(*) AS count FROM jobs GROUP BY status")}
    items = list(db.execute("SELECT job,task,route,status,seconds,metrics FROM attempts"))
    tokens = {}
    external = []
    models = 0
    observed = 0
    recovered = 0
    native_verified = 0
    duration = []
    for item in items:
        metrics = json.loads(item["metrics"] or "{}")
        usage = metrics.get("usage")
        provider = item["route"].split(":", 1)[0]
        if provider == "codex" and isinstance(usage, dict):
            models += 1
            for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens"):
                value = usage.get(key)
                if type(value) is int and value >= 0:
                    tokens[key] = tokens.get(key, 0) + value
        if provider in EXTERNAL and metrics.get("observed_cost_usd") is not None:
            external.append(metrics["observed_cost_usd"])
        if metrics.get("native_checkpoint") and item["status"] == "succeeded":
            native_verified += 1
        recovered += bool(metrics.get("recovered_without_dispatch"))
        observed += metrics.get("account_delta_pp") is not None
        if item["seconds"] is not None:
            duration.append(item["seconds"])
    checkpoints = db.execute("SELECT count(*) FROM events WHERE state='CHECKPOINTING'").fetchone()[0]
    planning = [json.loads(row["detail"]).get("planning_seconds_including_quota_read")
                for row in db.execute("SELECT detail FROM events WHERE state='EXECUTION'")]
    plan_times = [value for value in planning if type(value) in (float, int)]
    return {"source": "ANTOS job ledger", "jobs": jobs, "attempts": len(items),
            "verified_tasks": db.execute("SELECT count(*) FROM tasks WHERE verified=1").fetchone()[0],
            "additional_attempts": len(items) - len({(item["job"], item["task"]) for item in items}),
            "tokens": tokens or None, "codex_attempts_with_token_metadata": models,
            "external_cost_usd": sum(external) if external else None, "external_cost_observations": len(external),
            "executor_seconds_sum": sum(duration) if duration else None, "checkpoints": checkpoints,
            "planning_seconds_including_quota_read": sum(plan_times) if plan_times else None,
            "native_verified_stages": native_verified, "recovered_without_dispatch": recovered,
            "aggregate_account_observations": observed}

def budget(attempts):
    weekly, per_window = {}, {}
    held = 0.0
    unknown_week = False
    for attempt in attempts:
        estimate = attempt["estimate_pp"]
        if estimate is None or attempt["window"] is None:
            continue
        raw = attempt["metrics"]
        metrics = json.loads(raw) if isinstance(raw, str) else raw or {}
        if metrics.get("confirmed_no_dispatch"):
            continue
        account = metrics.get("exclusive_account_delta_pp") or {}
        hours_reserved = max(estimate, account.get("hours", 0))
        week_estimate = metrics.get("estimate_week_pp")
        held += hours_reserved
        window = int(float(attempt["window"]))
        for key in {window, metrics.get("rollover_hours_reset", window)}:
            per_window[key] = per_window.get(key, 0) + hours_reserved
        if not week_estimate or not attempt["week"]:
            unknown_week = True
            continue
        week = int(float(attempt["week"]))
        for key in {week, metrics.get("rollover_week_reset", week)}:
            weekly[key] = weekly.get(key, 0) + max(week_estimate[1], account.get("week", 0))
    return {"total_pp": held, "weeks": weekly, "by_window": per_window,
            "windows": set(per_window), "unknown_week": unknown_week}

def reputation(db, profile, route, group, now):
    outcomes = db.execute("SELECT time,reward FROM outcomes WHERE profile=? AND route=? AND group_name=? AND time>=?",
                          (profile, route, group, now - 90*86400)).fetchall()
    if len(outcomes) < 3:
        return None
    weights = [2 ** (-max(0., now - row["time"]) / (14*86400)) for row in outcomes]
    if sum(weights) < 1:
        return None
    return (1 + sum(w*row["reward"] for w, row in zip(weights, outcomes))) / (2+sum(weights))

def reinforce(db, job, task, route, verified, now, seconds=None, metrics=None, *, selected_route=None):
    if verified is None:
        return
    timely = 1.0 if seconds is None else 0.9 + 0.1 / (1 + seconds / 30)
    observations = antos_registry.observed_cost(metrics or {})
    tokens = observations["observed_uncached_and_output_tokens"]
    usd = observations["observed_cost_usd"]
    if route.startswith(('codex:', 'nvidia:', 'openrouter:', 'magpie:')):
        usage_penalty = 0.1 if tokens is None else min(0.3, tokens / 50000)
    else:
        usage_penalty = 0
    cash_penalty = 0
    if route.startswith(('nvidia:', 'openrouter:', 'magpie:')):
        cash_penalty = 0.1 if usd is None else min(0.25, usd / 4)
    reward = max(0, timely - usage_penalty - cash_penalty) if verified else 0
    keys = [route]
    if selected_route and "_resolved_model" in selected_route and not (metrics or {}).get("confirmed_no_dispatch"):
        # A configured ID is not a confirmed server ID. If the provider reports
        # a different ID or effort, never reinforce the requested version.
        model, effort = antos_models.selection(selected_route)
        observed = metrics or {}
        if (observed.get("actual_model") in (None, model)
                and observed.get("actual_effort") in (None, effort)
                and not observed.get("rerouted")):
            keys.append(antos_models.variant_key(selected_route))
    for route_id in keys:
        route_reward = reward
        # Prefer observed exclusive account consumption over token-count proxies
        # for version-level learning when the scheduler has measured it.
        exclusive = (metrics or {}).get("exclusive_account_delta_pp") or {}
        hours = exclusive.get("hours")
        if (route_id.startswith("codex:version:") and verified and
                type(hours) in (int, float) and math.isfinite(hours) and hours >= 0):
            route_reward = max(0., timely - min(.3, hours / 25) - cash_penalty)
        key = hashlib.sha256(dump([job["id"],task["id"],route_id]).encode()).hexdigest()
        for dimension in (task["group"], task["group"] + ":" + "+".join(task["skills"])) if task.get("skills") else (task["group"],):
            evidence = hashlib.sha256((key + dimension).encode()).hexdigest()
            db.execute("INSERT OR IGNORE INTO outcomes VALUES (?,?,?,?,?,?)",
                       (job["profile"],route_id,dimension,evidence,now,route_reward))

def cohort(task, route):
    prompt_length = len(task.get("prompt", ""))
    size = "file" if "file" in task else "short" if prompt_length <= 1000 else "long"
    key = antos_models.variant_key(route) if "_resolved_model" in route else route_key(route)
    return dump(["6.1-hours", key, task["group"], task["complexity"], size, bool(task["depends_on"])])

def same_quota_window(before, after, name):
    try:
        first, second = before[name]["resetsAt"], after[name]["resetsAt"]
        if first == second:
            return True
        # Codex can adjust the predicted reset when the first turn establishes
        # a window. This is a revision only if neither observed window expired.
        seen = max(datetime.fromisoformat(s["measured_at"]).timestamp() for s in (before, after))
        return abs(first - second) <= RESET_DRIFT_SECONDS and seen < min(first, second)
    except (KeyError, TypeError, ValueError):
        return False


def account_delta(before, after):
    try:
        if not all(same_quota_window(before, after, name) for name in ("hours", "week")):
            return None
        measured = {name: percent(after[name]["usedPercent"]) - percent(before[name]["usedPercent"])
                    for name in ("hours", "week")}
        if min(measured.values()) >= 0:
            return measured
    except (KeyError, TypeError, ValueError):
        return None
    return None

def tracked_budget(db, job, attempts, snapshot, now):
    held = budget(attempts)
    windows = {int(item["reset_at"]) for item in db.execute("SELECT reset_at FROM quota_windows WHERE job=?", (job,))}
    windows |= held["windows"]
    values = quota_values(snapshot, now)
    if values is not None:
        reset = values[0][1]
        near = [previous for previous in windows if now < min(previous, reset)
                and abs(previous - reset) <= RESET_DRIFT_SECONDS]
        canonical = min(near, key=lambda previous: (abs(previous - reset), previous), default=reset)
        with db:
            db.execute("INSERT OR IGNORE INTO quota_windows VALUES (?,?)", (job, canonical))
        return held | {"windows": windows | {canonical}, "current_hours_window": canonical}
    return held | {"windows": windows}


def quota_estimate(db, job, task, route, now):
    provided = route.get("estimate_pp")
    if provided is not None:
        return provided, "supplied"
    points = db.execute(
        "SELECT observed_pp FROM quota_samples WHERE profile=? AND cohort=? AND captured>=? ORDER BY captured DESC LIMIT 24",
        (job["profile"], cohort(task, route), now - 30 * 86400),
    ).fetchall()
    if len(points) < 5:
        return None, None
    values = [item["observed_pp"] for item in points]
    return [max(0.01, min(values) - 1), min(100, max(2, max(values) * 1.5 + 1))], "exclusive_account_delta_with_margin"
