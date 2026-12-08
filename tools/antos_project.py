"""Bounded, journaled edits to explicitly approved project files."""
import ast
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

LIMIT = 32768
RESULT = "project-edit-applied"

def digest(data):
    return hashlib.sha256(data).hexdigest()

def file_at(project, relative):
    root = Path(project).resolve(strict=True)
    lexical = root / relative
    target = lexical.resolve(strict=True)
    if not target.is_relative_to(root) or target != lexical or not target.is_file():
        raise ValueError("The edit target must be an existing, non-linked file in the project")
    if any(p.startswith(".") for p in target.relative_to(root).parts):
        raise ValueError("Hidden project paths cannot be edited by the controller")
    if target.stat().st_mode & stat.S_IWRITE == 0 or target.stat().st_nlink != 1:
        raise ValueError("The edit target must be writable and have one directory entry")
    return target

def snapshot(job, edit):
    file = file_at(job["project"], edit["path"])
    with file.open("rb") as data:
        content = data.read(LIMIT + 1)
    if len(content) > LIMIT:
        raise ValueError("The edit target exceeds the text size limit")
    return file, content

def replacement(job, edit):
    _, content = snapshot(job, edit)
    text = content.decode("utf-8")
    old = edit["replace"]["old"]
    if old not in text:
        raise ValueError("The replacement anchor is absent")
    if text.count(old) != 1:
        raise ValueError("The replacement anchor must be unique")
    return {"before_sha256": digest(content), "text": text.replace(old, edit["replace"]["new"], 1)}

def checked(edit, proposal):
    if not isinstance(proposal, dict):
        raise ValueError("Expected a file proposal")
    text = proposal["text"]
    if not isinstance(text, str):
        raise ValueError("A file proposal must be text")
    content = text.encode("utf-8")
    before = proposal["before_sha256"]
    if len(content) > LIMIT or edit["required_text"] not in text:
        raise ValueError("The proposed edit fails its acceptance condition")
    if edit["syntax"] == "python":
        ast.parse(text)
    elif edit["syntax"] == "json":
        json.loads(text)
    return before, digest(content), content

def apply_prepared(job, row):
    """Run after the journal commits. A restart detects whether the replace already happened."""
    subject, current = snapshot(job, {"path": row["path"]})
    fingerprint = digest(current)
    if fingerprint == row["after_sha256"]:
        return
    if fingerprint != row["before_sha256"]:
        raise ValueError("The project file changed after the proposal was captured")
    fd, name = tempfile.mkstemp(prefix=".antos-", dir=subject.parent)
    shadow = Path(name)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(row["proposal"])
            file.flush()
            os.fsync(file.fileno())
        shadow.chmod(stat.S_IMODE(subject.stat().st_mode))
        _, current = snapshot(job, {"path": row["path"]})
        if digest(current) != row["before_sha256"]:
            raise ValueError("The project file changed before the atomic replacement")
        os.replace(shadow, subject)
    finally:
        shadow.unlink(missing_ok=True)

def prepare(db, job, task, attempt, proposal):
    before, after, content = checked(task["edit"], proposal)
    with db:
        db.execute("INSERT INTO project_edits VALUES (?,?,?,?,?,?,?,?)",
                   (job["id"], task["id"], attempt, task["edit"]["path"], before, after, content, "prepared"))

def finish(db, job, task, state):
    db.execute("UPDATE project_edits SET state=?,proposal=NULL WHERE job=? AND task=? AND state='prepared'",
               (state, job["id"], task))

def recover(db, job):
    rows = db.execute("SELECT * FROM project_edits WHERE job=? AND state='prepared'", (job["id"],)).fetchall()
    for row in rows:
        fault = None
        try:
            if not job.get("project_write_approved"):
                raise ValueError("Missing write approval")
            apply_prepared(job, row)
        except (OSError, ValueError):
            fault = "project_edit_conflict"
        with db:
            db.execute("UPDATE project_edits SET state=?,proposal=NULL WHERE attempt=?",
                       ("conflict" if fault else "applied", row["attempt"]))
            db.execute("UPDATE attempts SET status=?,fault=? WHERE id=?",
                       ("failed" if fault else "succeeded", fault, row["attempt"]))
            db.execute("UPDATE tasks SET status=?,answer=?,verified=? WHERE job=? AND id=?",
                       ("uncertain" if fault else "done", None if fault else json.dumps(RESULT),
                        None if fault else 1, job["id"], row["task"]))
    return len(rows)
