"""Offline synthetic quota and executor fixtures. No provider calls."""
import copy
from contextlib import closing
import tempfile
from pathlib import Path

import antos
import antos_core as core
import runtime

WINDOW = 18000
WEEK = 604800

def simulate(job, initial_used=0, stub_failures=()):
    job = copy.deepcopy(job)
    job.update(codex_approved=True, external_approved=True, auto_resume=True)
    now, job_id = 1_000_000, job["id"]
    first_reset = now + WINDOW
    requested = []
    remaining = set(stub_failures)

    def snapshot():
        index = max(0, (now - first_reset) // WINDOW + 1)
        reset = first_reset + index * WINDOW
        return {"codex": {"buckets": {"codex": {
            "primary": {"usedPercent": initial_used if index == 0 else 0, "windowDurationMins": 300, "resetsAt": reset},
            "secondary": {"usedPercent": 0, "windowDurationMins": 10080, "resetsAt": now // WEEK * WEEK + WEEK},
        }}}}

    def pretend(spec, task, route, dependencies):
        key = core.route_key(route)
        if key in remaining:
            remaining.remove(key)
            return {"fault": "simulated_provider_failure"}
        if route["provider"] == "tool":
            try:
                return {"answer": antos.det_tool(spec, task, route, dependencies)}
            except (TypeError, ValueError, OSError, KeyError) as error:
                return {"fault": type(error).__name__}
        # A fixture is only meaningful when supplied by the scenario author.
        if "fixture_answer" in route:
            return {"answer": route["fixture_answer"]}
        return {"fault": "no_simulated_provider_reply"}

    with tempfile.TemporaryDirectory(prefix="antos-simulation-") as folder, core.database(Path(folder) / "sim.db") as db:
        core.submit(db, job)
        for _ in range(1 + len(job["tasks"]) * 8):
            row = antos.tick(db, job_id, get_quota=snapshot, executor=pretend, now=now, simulation=True, automatic=True)
            if row["status"] in core.TERMINAL:
                break
            if row["next_check"]:
                requested.append(row["next_check"])
                now = row["next_check"] + 1
            else:
                now += 1
        orders = {str(item["id"]): item["route"] for item in row["attempts"]}
        batches = db.execute("SELECT count(*) FROM events WHERE state='EXECUTION'").fetchone()[0]
        failures = sum(item["status"] == "failed" for item in row["attempts"])
        return {
            "source": "offline_simulation", "job": job_id, "status": row["status"], "reason": row["reason"],
            "verified": row["verified_tasks"], "tasks": len(row["tasks"]), "attempts": orders,
            "synthetic_resets": len(requested), "projected_internal_pp": sum(a["estimate_pp"] or 0 for a in row["attempts"]),
            "batches": batches, "failed_attempts": failures,
            "measured_model_tokens": None, "measured_model_cost_usd": None, "measured_provider_seconds": None,
        }

def benchmark():
    sol = {"provider": "codex", "role": "sol", "estimate_pp": [1, 2], "estimate_week_pp": [0.1, 1], "fixture_answer": 3}
    luna = {**sol, "role": "luna", "estimate_pp": [0.5, 1]}
    tool = {"provider": "tool", "operation": "sum"}
    remote = {"provider": "nvidia", "model": "bolt", "max_cost_usd": 0, "pricing_source": "synthetic test fixture", "fixture_answer": 3}
    job = {"id": "comparison", "mode": "medium", "week_cap_pp": 50, "parallel": 3, "tasks": [
        {"id": f"operation-{i}", "input": [1, 2], "expected": 3, "routes": [remote, sol, tool, luna],
         "classification": "synthetic", "prompt": "Return the sum of 1 and 2."} for i in range(1,4)]}
    # Use the preserved v5 planner for the historical route, never actual inference.
    with tempfile.TemporaryDirectory(prefix="antos-v5-baseline-") as folder, closing(runtime.connect(Path(folder) / "legacy.db")) as db:
        legacy = runtime.plan(db, "routine", 1, "balanced", independent=True, available=runtime.ROLES.values())
    legacy_route = luna if legacy["executor"] == runtime.ROLES["worker"] else sol
    compared = {"A_single": [sol], "B_generic": [luna], "C_v5_1_1_policy_proxy": [legacy_route], "D_antos": None}
    output = {}
    for label, routes in compared.items():
        spec = copy.deepcopy(job)
        if routes:
            for task in spec["tasks"]:
                task["routes"] = routes
            spec["parallel"] = 1 if label != "B_generic" else 3
        output[label] = simulate(core.validate_job(spec))
    ablations = {}
    for flag in core.DEFAULT_FEATURES:
        spec = copy.deepcopy(job)
        spec["features"] = {flag: False}
        ablations[flag] = simulate(core.validate_job(spec))
    return {"source": "offline_structural_fixture", "comparison": output, "ablation": ablations}
