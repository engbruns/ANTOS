"""Safe graph revisions for independently reducible deterministic work."""
import json

def split_ready(db, job):
    if not job["features"]["decomposition"] or not job["features"]["recruitment"] or job["parallel"] < 2:
        return job
    progress = {item["id"]: item["status"] for item in
                db.execute("SELECT id,status FROM tasks WHERE job=?", (job["id"],))}
    accepted = {name for name, state in progress.items() if state == "done"}
    already = {item["task"] for item in db.execute("SELECT DISTINCT task FROM attempts WHERE job=?", (job["id"],))}
    ids = set(progress)
    tasks = []
    children = []
    for task in job["tasks"]:
        parts = task.get("input")
        eligible = (
            task.get("adaptive_split") is True and progress[task["id"]] == "pending" and task["id"] not in already
            and set(task["depends_on"]) <= accepted
            and len(task["id"]) <= 70 and len(task["routes"]) == 1 and task["routes"][0].get("operation") == "sum"
            and isinstance(parts, list) and len(parts) >= 8192 and all(type(x) is int for x in parts)
            and len(ids) + job["parallel"] <= 200 and "file" not in task and "edit" not in task
        )
        if not eligible:
            tasks.append(task)
            continue
        width = min(job["parallel"], 4)
        step = (len(parts) + width - 1) // width
        leaves = []
        for i, offset in enumerate(range(0, len(parts), step), 1):
            name = f'{task["id"]}.part-{i}'
            if name in ids:
                leaves = []
                break
            values = parts[offset:offset + step]
            leaf = {key: value for key, value in task.items() if key != "expected"}
            leaf.update(id=name, input=values, accept="transport", adaptive_split=False, origin=task["id"])
            leaves.append(leaf)
        if not leaves:
            tasks.append(task)
            continue
        parent = {name: value for name, value in task.items() if name != "input"}
        parent["depends_on"] = [leaf["id"] for leaf in leaves]
        parent["adaptive_split"] = False
        parent["requires_results"] = True
        tasks.extend([*leaves, parent])
        children.extend(leaves)
        ids.update(leaf["id"] for leaf in leaves)
    if not children:
        return job
    revision = job.get("graph_revision", 0) + 1
    updated = job | {"graph_revision": revision, "tasks": tasks}
    with db:
        db.execute("UPDATE jobs SET spec=? WHERE id=?", (json.dumps(updated, ensure_ascii=False), job["id"]))
        db.executemany("INSERT INTO tasks(job,id,status) VALUES (?,?,'pending')",
                       ((job["id"], leaf["id"]) for leaf in children))
        db.execute("INSERT INTO graph_revisions VALUES (?,?,?)",
                   (job["id"], revision, json.dumps({leaf["id"]: leaf["origin"] for leaf in children})))
    return updated

def ordered(tasks):
    # Input order is stable for ties, including already approved low-cost fast paths.
    successors = {item["id"]: [] for item in tasks}
    for item in tasks:
        for dependency in item["depends_on"]:
            successors[dependency].append(item["id"])
    depth = {}
    def tail(name):
        if name not in depth:
            depth[name] = 1 + max((tail(child) for child in successors[name]), default=0)
        return depth[name]
    return sorted(tasks, key=lambda item: (not item.get("critical", False), -tail(item["id"])))


def mobilize(signals, recently_parallel):
    if signals is None:
        return True
    gain = (3 * signals["budget_gain"] + 2 * signals["time_gain"] + 2 * signals["quality_gain"]
            - 2 * signals["coordination_cost"]) / 9
    return gain - signals["uncertainty"] * 0.25 > (0.03 if recently_parallel else 0.08)
