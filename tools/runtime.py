"""Local planning, bounded project memory and measured SQLite telemetry."""
import argparse
from contextlib import closing, contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3

STATE = Path(__file__).resolve().parent.parent / "state"
DEFAULT_DB = STATE / "runtime.sqlite3"
ROLES = {
    "worker": "gigachad_worker", "engineer": "gigachad_engineer",
    "high": "gigachad_engineer_high", "advisor": "gigachad_advisor",
}
KINDS = ("routine", "code", "architecture", "math", "audit", "text", "data")
MODES = ("economy", "balanced", "high", "audit")
DEFAULT_CALL_BUDGET = dict(economy=1, balanced=1, high=2, audit=2)
USAGE_COLUMNS = {
    "source": "TEXT", "requested_model": "TEXT", "reported_model": "TEXT",
    "cached_input_tokens": "INTEGER", "evidence_key": "TEXT",
}
SECRET = re.compile(r"(?i)(?:nvapi-|sk-or-v1-|sk-proj-)[a-z0-9_-]{16,}|-----BEGIN [A-Z ]*PRIVATE KEY-----")
SKIP_DIRS = {"node_modules", "venv", "__pycache__", "build", "dist", "vendor"}
SOURCE_EXTENSIONS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".rs", ".go", ".c",
    ".cpp", ".h", ".hpp", ".java", ".cs", ".md", ".toml", ".json", ".yaml", ".yml",
}

def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=15)
    try:
        # A transaction serializes additive migrations on an older database.
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS usage (
                    id INTEGER PRIMARY KEY, ts TEXT DEFAULT CURRENT_TIMESTAMP,
                    model TEXT, kind TEXT, seconds REAL, input_tokens INTEGER,
                    output_tokens INTEGER, success INTEGER, verified INTEGER
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS memory (
                    project TEXT, key TEXT, body TEXT, PRIMARY KEY(project,key)
                )
            """)
            for table, columns in (
                ("usage", USAGE_COLUMNS), ("memory", {"updated_at": "TEXT", "source": "TEXT"}),
            ):
                present = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                for name, sql_type in columns.items():
                    if name not in present:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS usage_evidence ON usage(evidence_key)")
            db.execute("CREATE TABLE IF NOT EXISTS quality (model TEXT, kind TEXT, passed INTEGER)")
    except BaseException:
        db.close()
        raise
    return db

@contextmanager
def open_db(path=DEFAULT_DB):
    with closing(connect(path)) as db:
        yield db

def record(db, model, kind, seconds, input_tokens=None, output_tokens=None, success=True, verified=None,
           *, source="manual", requested_model=None, reported_model=None, cached_input_tokens=None,
           evidence_key=None):
    if seconds is not None and (not math.isfinite(seconds) or seconds < 0):
        raise ValueError("Invalid elapsed time")
    if any(x is not None and (type(x) is not int or x < 0)
           for x in (input_tokens, output_tokens, cached_input_tokens)):
        raise ValueError("Invalid measured token count")
    if verified not in (False, True, None):
        raise ValueError("Invalid verification result")
    if not model or not kind or not source:
        raise ValueError("Model, task kind and source are required")
    with db:
        row = db.execute("""
            INSERT INTO usage(model,kind,seconds,input_tokens,output_tokens,success,verified,
                              source,requested_model,reported_model,cached_input_tokens,evidence_key)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(evidence_key) DO NOTHING
        """, (model, kind, seconds, input_tokens, output_tokens, int(success), verified, source,
              requested_model, reported_model, cached_input_tokens, evidence_key))
    return row.lastrowid if row.rowcount else None

def report(db):
    keys = (
        "model", "kind", "calls", "seconds", "input_tokens", "output_tokens", "successes",
        "verified_count", "verified_passes", "source", "requested_model", "reported_model",
        "cached_input_tokens", "known_input_calls", "known_output_calls", "known_duration_calls",
    )
    rows = db.execute("""
        SELECT model,kind,count(*),sum(seconds),sum(input_tokens),sum(output_tokens),sum(success),
               count(verified),sum(verified),coalesce(source,'legacy'),requested_model,reported_model,
               sum(cached_input_tokens),count(input_tokens),count(output_tokens),count(seconds)
        FROM usage
        GROUP BY model,kind,source,requested_model,reported_model
        ORDER BY kind,model,source,requested_model,reported_model
    """)
    return [dict(zip(keys, row)) for row in rows]

def plan(db, kind, complexity, mode, independent=False, critical=False, failures=0, available=(), advisor_calls=0):
    if kind not in KINDS or mode not in MODES or not 0 <= complexity <= 3 or min(failures, advisor_calls) < 0:
        raise ValueError("Invalid task attributes")
    role = "direct"
    reason = "Avoid delegation overhead"
    if mode != "economy" and independent and complexity >= 2:
        role = "worker" if kind == "routine" else ("high" if mode == "high" else "engineer")
        reason = "Independent work block"
    if role == "worker":
        counts = db.execute("""
            SELECT count(verified),sum(verified) FROM usage WHERE model=? AND kind=?
        """, (ROLES[role], kind)).fetchone()
        quality = db.execute("SELECT count(*),sum(passed) FROM quality WHERE model=? AND kind=?",
                             (ROLES[role], kind)).fetchone()
        total, passes = counts[0] + quality[0], (counts[1] or 0) + (quality[1] or 0)
        if total >= 5 and passes / total < 0.8:
            role, reason = "engineer", "Observed verified worker quality below threshold"
    if role != "direct" and ROLES[role] not in available:
        if role == "high" and ROLES["engineer"] in available:
            role, reason = "engineer", "Sol High unavailable; confirmed Sol Medium"
        else:
            role, reason = "direct", "Role not confirmed available"
    substantial_risk = critical or failures >= 2 or (kind in ("architecture", "math") and complexity == 3)
    advisor_budget = 1 if mode in ("balanced", "high") else 2
    advisor = (mode != "economy" and complexity >= 2 and advisor_calls < advisor_budget
               and ROLES["advisor"] in available and (substantial_risk or mode == "audit"))
    return {"executor": ROLES.get(role, role), "advisor": ROLES["advisor"] if advisor else None,
            "reason": reason, "execution": "recommendation only; host must dispatch", "quota": None}

def remember(db, project, key, body, source=None):
    if not (project.strip() and key.strip() and body.strip()) or len(body) > 50000:
        raise ValueError("Invalid memory entry")
    if len(project) > 240 or len(key) > 240 or (source and len(source) > 1000):
        raise ValueError("Memory identifiers exceed limits")
    if any(SECRET.search(text or "") for text in (project, key, body, source)):
        raise ValueError("Credential-like content cannot be saved")
    with db:
        db.execute("""
            INSERT INTO memory(project,key,body,source,updated_at) VALUES (?,?,?,?,CURRENT_TIMESTAMP)
            ON CONFLICT(project,key) DO UPDATE SET body=excluded.body,
                source=excluded.source,updated_at=excluded.updated_at
        """, (project, key, body, source))

def search(db, project, query, limit=10):
    if not 1 <= limit <= 20:
        raise ValueError("Invalid memory result limit")
    terms = tuple(dict.fromkeys(re.findall(r"[^\W_]+", query.casefold())[:32]))
    if not terms:
        return []
    rows = db.execute("""
        SELECT key,body,source,updated_at FROM memory
        WHERE project=? ORDER BY updated_at DESC,key LIMIT 1000
    """, (project,))
    scored = []
    for key, body, source, timestamp in rows:
        key_text = key.casefold()
        body_text = body.casefold()
        score = sum(3 * (term in key_text) + (term in body_text) for term in terms)
        if score:
            scored.append((score, key, body, source, timestamp))
    scored.sort(key=lambda row: (-row[0], row[1]))
    return [
        {"key": key, "body": body, **({"source": source, "updated_at": timestamp} if source else {})}
        for _, key, body, source, timestamp in scored[:limit]
    ]

def index(root):
    root = Path(root).resolve()
    if not root.is_dir():
        raise ValueError("Repository path is not a directory")
    result = []
    for base, dirs, files in os.walk(root, followlinks=False):
        folder = Path(base)
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS
                         and not (folder / d).is_symlink() and (folder / d).resolve().is_relative_to(root))
        for name in sorted(files):
            path = folder / name
            if (name.startswith(".") or path.suffix not in SOURCE_EXTENSIONS or path.is_symlink()
                    or not path.resolve().is_relative_to(root)):
                continue
            try:
                size = path.stat().st_size
            except FileNotFoundError:
                continue
            result.append({"path": path.relative_to(root).as_posix(), "bytes": size})
            if len(result) >= 10000:
                return {"files": result, "truncated": True}
    return {"files": result, "truncated": False}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    command = parser.add_subparsers(dest="cmd", required=True)
    a = command.add_parser("plan")
    a.add_argument("--kind", choices=KINDS, required=True)
    a.add_argument("--complexity", type=int, choices=range(4), required=True)
    a.add_argument("--mode", choices=MODES, default="balanced")
    a.add_argument("--available", nargs="*", default=[])
    for flag in ("independent", "critical"):
        a.add_argument(f"--{flag}", action="store_true")
    for flag in ("failures", "advisor-calls"):
        a.add_argument(f"--{flag}", type=int, default=0)
    a = command.add_parser("record")
    a.add_argument("--model", required=True)
    a.add_argument("--kind", required=True)
    a.add_argument("--seconds", type=float)
    a.add_argument("--input-tokens", type=int)
    a.add_argument("--output-tokens", type=int)
    a.add_argument("--failed", action="store_true")
    a.add_argument("--verified", type=int, choices=[0, 1])
    command.add_parser("report")
    command.add_parser("doctor")
    a = command.add_parser("remember")
    a.add_argument("project")
    a.add_argument("key")
    a.add_argument("body")
    a.add_argument("--source")
    a = command.add_parser("search")
    a.add_argument("project")
    a.add_argument("query")
    a.add_argument("--limit", type=int, default=10)
    command.add_parser("index").add_argument("root")
    args = parser.parse_args()
    values = vars(args).copy()
    db_path, name = values.pop("db"), values.pop("cmd")
    try:
        if name == "doctor":
            out = {"codex_cli": bool(shutil.which("codex")), "headroom_cli": bool(shutil.which("headroom")),
                   "nvidia_key_present": bool(os.getenv("NVIDIA_API_KEY")),
                   "openrouter_key_present": bool(os.getenv("OPENROUTER_API_KEY")), "model_access": None}
        elif name == "index":
            out = index(**values)
        else:
            with open_db(db_path) as db:
                if name == "plan":
                    out = plan(db, **values)
                elif name == "record":
                    values["success"] = not values.pop("failed")
                    out = {"recorded": bool(record(db, **values))}
                elif name == "report":
                    out = report(db)
                elif name == "remember":
                    remember(db, **values)
                    out = {"saved": True}
                else:
                    out = search(db, **values)
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f"{type(error).__name__}: {error}\n")
    print(json.dumps(out, ensure_ascii=True, indent=2))

if __name__ == "__main__":
    main()
