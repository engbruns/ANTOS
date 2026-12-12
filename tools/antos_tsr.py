"""Experimental task-space-route coupling for registered ANTOS jobs.

State ownership is explicit: T owns the task graph/statuses; S owns bounded
logical duty leases; N owns verified route recipes. These are software
abstractions, not physical agents or a validation of robotic TSR.
"""
import hashlib
import json
from pathlib import PurePosixPath
import posixpath

EDGES = ("T_S", "S_N", "N_T")
MAX_AGE = 14 * 86400
SCHEMA = """
CREATE TABLE IF NOT EXISTS tsr_leases(
    job TEXT NOT NULL, space TEXT NOT NULL, profile TEXT NOT NULL,
    project TEXT NOT NULL, revision TEXT NOT NULL, signature TEXT NOT NULL,
    owner TEXT NOT NULL, first_route TEXT NOT NULL, expires REAL NOT NULL,
    PRIMARY KEY(job,space));
CREATE INDEX IF NOT EXISTS tsr_lease_scope ON tsr_leases(profile,project,space,expires);
CREATE TABLE IF NOT EXISTS tsr_recipes(
    profile TEXT NOT NULL, project TEXT NOT NULL, space TEXT NOT NULL,
    revision TEXT NOT NULL, signature TEXT NOT NULL, steps TEXT NOT NULL,
    observations INTEGER NOT NULL, reward REAL NOT NULL, observed REAL NOT NULL,
    accessed REAL NOT NULL,
    PRIMARY KEY(profile,project,space,revision,signature));
CREATE TABLE IF NOT EXISTS tsr_records(
    job TEXT NOT NULL, space TEXT NOT NULL, PRIMARY KEY(job,space));
"""


def validate(job, relative, identifier):
    config = job.get("tsr")
    if config is None:
        if any("tsr_space" in task for task in job["tasks"]):
            raise ValueError("tsr_space requires an experimental tsr configuration")
        return
    if not isinstance(config, dict) or set(config) - {"revision", "edges", "cache_entries", "lease_seconds"}:
        raise ValueError("Invalid TSR configuration")
    revision = identifier(config.get("revision"))
    edges = config.get("edges", {})
    if not isinstance(edges, dict) or set(edges) - set(EDGES) or any(type(v) is not bool for v in edges.values()):
        raise ValueError("TSR edge switches must be booleans")
    capacity = config.get("cache_entries", 24)
    lease = config.get("lease_seconds", 1800)
    if type(capacity) is not int or not 1 <= capacity <= 128:
        raise ValueError("TSR cache capacity must be 1..128")
    if type(lease) is not int or not 60 <= lease <= 86400:
        raise ValueError("TSR lease must be 60..86400 seconds")
    if not job["features"]["memory"]:
        raise ValueError("TSR requires the ordinary memory feature; mask individual TSR edges instead")
    job["tsr"] = {"revision": revision, "edges": dict.fromkeys(EDGES, True) | edges,
                  "cache_entries": capacity, "lease_seconds": lease}
    for task in job["tasks"]:
        if "tsr_space" in task:
            task["tsr_space"] = relative(task["tsr_space"])
        else:
            paths = [*task["writes"], *([task["file"]] if "file" in task else [])]
            if paths:
                common = posixpath.commonpath([str(PurePosixPath(p).parent) for p in paths])
                if common not in ("", "."):
                    task["tsr_space"] = relative(common)
        if task.get("tsr_space") and task.get("adaptive_split"):
            raise ValueError("Use explicit stable stages for a TSR-scoped task")
    if not any(t.get("tsr_space") for t in job["tasks"]):
        raise ValueError("TSR needs at least one explicitly named or unambiguously derived project scope")


def scoped(job, space):
    return [task for task in job["tasks"] if task.get("tsr_space") == space]


def spaces(job):
    return sorted({task["tsr_space"] for task in job["tasks"] if task.get("tsr_space")})


def route_id(route):
    if route["provider"] == "codex" and "model" in route:
        return "codex:custom:" + route["model"] + ":" + route["effort"]
    return ":".join((route["provider"], str(route.get("role") or route.get("model") or route.get("operation") or "")))


def signature(job, space):
    # Structural identity: no prompts, answers, credentials or source text.
    # An explicit revision is mandatory; graph-neighborhood changes invalidate
    # a recipe. A content-only change with unchanged topology needs a new revision
    # when it changes the task contract.
    stages = []
    for task in sorted(scoped(job, space), key=lambda t: t["id"]):
        graph = task.get("graph_context", {})
        stages.append([task["id"], task["group"], task["complexity"], sorted(task["depends_on"]),
                       sorted(task["writes"]), sorted(route_id(r) for r in task["routes"]),
                       sorted(graph.get("neighbor_paths", [])), sorted(graph.get("test_paths", []))])
    return hashlib.sha256(json.dumps(stages, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def key(job, space):
    return (job["profile"], job["project"], space, job["tsr"]["revision"], signature(job, space))


def emit(db, job, now, event, detail):
    db.execute("INSERT INTO events(job,time,state,detail) VALUES (?,?,?,?)",
               (job["id"], now, event, json.dumps(detail, ensure_ascii=False)))


def lookup(db, job, space, now):
    if not job.get("tsr") or not space:
        return None
    return db.execute("""SELECT * FROM tsr_recipes
        WHERE profile=? AND project=? AND space=? AND revision=? AND signature=? AND observed>=?""",
                      (*key(job, space), now - MAX_AGE)).fetchone()


def refresh_leases(db, job, now):
    if not job.get("tsr"):
        return
    # Baseline S only knows its finite lease and ordinary terminal events.
    db.execute("DELETE FROM tsr_leases WHERE expires<=? OR job IN "
               "(SELECT id FROM jobs WHERE status IN ('completed','cancelled','blocked'))", (now,))
    if not job["tsr"]["edges"]["T_S"]:
        return
    # Optional T -> S: read the actual remaining task state, not just a
    # completion notification or a copy of the lease's own timer.
    state = {r["id"]: r["status"] for r in db.execute("SELECT id,status FROM tasks WHERE job=?", (job["id"],))}
    for row in db.execute("SELECT space FROM tsr_leases WHERE job=?", (job["id"],)).fetchall():
        remaining = [state[t["id"]] for t in scoped(job, row["space"]) if t["id"] in state]
        if remaining and all(s == "done" for s in remaining):
            db.execute("DELETE FROM tsr_leases WHERE job=? AND space=?", (job["id"], row["space"]))
            emit(db, job, now, "TSR_T_TO_S_RELEASE", {"space": row["space"], "reason": "no_remaining_work"})


def claim(db, job, task, route, now):
    space = task.get("tsr_space")
    if not job.get("tsr") or not space:
        return
    db.execute("DELETE FROM tsr_leases WHERE job=? AND space=? AND expires<=?", (job["id"], space, now))
    existing = db.execute("SELECT 1 FROM tsr_leases WHERE job=? AND space=?", (job["id"], space)).fetchone()
    if not existing:
        db.execute("INSERT INTO tsr_leases VALUES (?,?,?,?,?,?,?,?,?)",
                   (job["id"], space, job["profile"], job["project"], job["tsr"]["revision"],
                    signature(job, space), job["id"] + ":" + space, route_id(route),
                    now + job["tsr"]["lease_seconds"]))
        emit(db, job, now, "TSR_DUTY_ASSIGNED", {"space": space, "first_route": route_id(route)})
    # A common ordinary lookup updates recency independently of optional edges.
    db.execute("""UPDATE tsr_recipes SET accessed=?
        WHERE profile=? AND project=? AND space=? AND revision=? AND signature=?""", (now, *key(job, space)))


def evidence(db, job, task, now):
    if not job.get("tsr") or not job["tsr"]["edges"]["N_T"]:
        return None
    row = lookup(db, job, task.get("tsr_space"), now)
    if row is None or row["observations"] < 2:
        return None
    return row


def order_tasks(db, job, ordered, accepted, now):
    if not job.get("tsr"):
        return ordered
    ready = [t for t in ordered if t["id"] not in accepted and set(t["depends_on"]) <= accepted]
    active = {r["space"] for r in db.execute("SELECT space FROM tsr_leases WHERE job=? AND expires>?", (job["id"], now))}
    scores = {}
    for task in ready:
        row = evidence(db, job, task, now)
        scores[task["id"]] = row["reward"] if row is not None else .5
    # T retains critical work priority and dependency guards. S makes duty
    # persistent across stages; N -> T optionally changes ready-work choice.
    # This is a soft, reversible preference, not exclusion of required work.
    result = sorted(ready, key=lambda t: (not t.get("critical", False),
                                          t.get("tsr_space") not in active, -scores[t["id"]]))
    if job["tsr"]["edges"]["N_T"]:
        base = sorted(ready, key=lambda t: (not t.get("critical", False), t.get("tsr_space") not in active))
        if [t["id"] for t in base] != [t["id"] for t in result]:
            emit(db, job, now, "TSR_N_TO_T_ORDER", {"ready": [t["id"] for t in result], "scores": scores})
    return result


def preferred_route(db, job, task, now):
    row = evidence(db, job, task, now)
    if row is None or row["reward"] < .65:
        return None, 0.
    for step in json.loads(row["steps"]):
        if step["task"] == task["id"]:
            # The recipe recommends only a logical route already present in
            # this task. All current permission, budget and verification
            # checks still apply; model-version resolution remains separate.
            if step["route"] in {route_id(r) for r in task["routes"]}:
                return step["route"], min(.12, .12 * row["reward"])
    return None, 0.


def prune(db, job, now):
    if not job.get("tsr"):
        return
    profile, project = job["profile"], job["project"]
    db.execute("DELETE FROM tsr_recipes WHERE profile=? AND project=? AND observed<?",
               (profile, project, now - MAX_AGE))
    rows = db.execute("SELECT * FROM tsr_recipes WHERE profile=? AND project=?",
                      (profile, project)).fetchall()
    active = set()
    if job["tsr"]["edges"]["S_N"]:
        # Optional S -> N: duty and expected revisit horizon alter retention.
        active = {(r["space"], r["revision"], r["signature"]) for r in db.execute(
            """SELECT l.* FROM tsr_leases l JOIN jobs j ON j.id=l.job
               WHERE l.profile=? AND l.project=? AND l.expires>? AND
                     j.status NOT IN ('completed','cancelled','blocked')""", (profile, project, now))}
    def ident(r):
        return r["space"], r["revision"], r["signature"]
    rows.sort(key=lambda r: (ident(r) in active, r["accessed"], r["observed"], ident(r)), reverse=True)
    victims = rows[job["tsr"]["cache_entries"]:]
    for row in victims:
        db.execute("DELETE FROM tsr_recipes WHERE profile=? AND project=? AND space=? AND revision=? AND signature=?",
                   (profile, project, *ident(row)))
    if victims and active:
        emit(db, job, now, "TSR_S_TO_N_RETENTION", {"protected": len(active),
            "evicted": [row["space"] for row in victims]})


def finish(db, job, state, now):
    """Learn only from accepted terminal runs; never replay saved actions."""
    if not job.get("tsr"):
        return
    if state in ("completed", "blocked"):
        statuses = {r["id"]: r for r in db.execute("SELECT id,status,verified FROM tasks WHERE job=?", (job["id"],))}
        attempts = db.execute("SELECT * FROM attempts WHERE job=? ORDER BY id", (job["id"],)).fetchall()
        for space in spaces(job):
            if db.execute("SELECT 1 FROM tsr_records WHERE job=? AND space=?", (job["id"], space)).fetchone():
                continue
            ids = {t["id"] for t in scoped(job, space)}
            relevant = [a for a in attempts if a["task"] in ids]
            failures = [a for a in relevant if a["fault"] in ("verification_failed", "edit_verification_failed")]
            old = lookup(db, job, space, now)
            if state == "completed" and all(statuses[t]["status"] == "done" and statuses[t]["verified"] == 1 for t in ids):
                # If acceptance repairs reran a stage, use its last verified
                # execution, retaining measured sequence order by attempt ID.
                last = {a["task"]: a for a in relevant if a["status"] == "succeeded"}
                if set(last) != ids:
                    continue
                steps = []
                for a in sorted(last.values(), key=lambda a: a["id"]):
                    metrics = json.loads(a["metrics"] or "{}")
                    steps.append({"task": a["task"], "route": a["route"],
                                  "requested_model": metrics.get("requested_model"),
                                  "actual_model": metrics.get("actual_model"),
                                  "effort": metrics.get("requested_effort")})
                reward = len(ids) / (len(ids) + len(failures))
                logical = lambda items: [(s["task"], s["route"]) for s in items]
                repeated = old is not None and logical(json.loads(old["steps"])) == logical(steps)
                count = min(1000, old["observations"] + 1) if repeated else 1
                score = .75 * old["reward"] + .25 * reward if repeated else reward
                db.execute("""INSERT OR REPLACE INTO tsr_recipes VALUES (?,?,?,?,?,?,?,?,?,?)""",
                           (*key(job, space), json.dumps(steps), count, score, now, now))
                emit(db, job, now, "TSR_RECIPE_VERIFIED", {"space": space, "stages": len(steps),
                    "observations": count, "reward": score})
            elif state == "blocked" and old is not None:
                saved = {(s["task"], s["route"]) for s in json.loads(old["steps"])}
                if not any((a["task"], a["route"]) in saved for a in failures):
                    continue
                db.execute("""UPDATE tsr_recipes SET reward=reward*.75,observations=min(1000,observations+1),observed=?
                    WHERE profile=? AND project=? AND space=? AND revision=? AND signature=?""",
                           (now, *key(job, space)))
                emit(db, job, now, "TSR_RECIPE_DEGRADED", {"space": space, "reason": "verified_route_failure"})
            else:
                continue
            db.execute("INSERT INTO tsr_records VALUES (?,?)", (job["id"], space))
        prune(db, job, now)
    db.execute("DELETE FROM tsr_leases WHERE job=?", (job["id"],))


def describe(db, job):
    if not job.get("tsr"):
        return None
    return {"experimental": True, **job["tsr"],
            "leases": [dict(r) for r in db.execute("SELECT space,owner,first_route,expires FROM tsr_leases WHERE job=?", (job["id"],))],
            "recorded_scopes": [r["space"] for r in db.execute("SELECT space FROM tsr_records WHERE job=?", (job["id"],))],
            "scopes": {s: [t["id"] for t in scoped(job, s)] for s in spaces(job)}}
