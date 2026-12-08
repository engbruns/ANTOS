"""Apply an explicitly approved text patch to an isolated Git worktree."""
import hashlib
from pathlib import Path
import re
import subprocess

from antos_native import file_path, fingerprint, git, worktree

RESULT = "approved-patch-applied"
MAX_PATCH = 512 * 1024
DIGEST = re.compile(r"[0-9a-f]{64}")
UNSUPPORTED = re.compile(rb"^(?:old mode |new mode |deleted file mode |copy |rename |GIT binary patch|Binary files |\+\+\+ /dev/null)", re.M)
CREATE = re.compile(rb"^new file mode (.*)$", re.M)

def validate(value, relative):
    if not isinstance(value, dict) or not isinstance(value.get("sha256"), str) or not DIGEST.fullmatch(value["sha256"]):
        raise ValueError("An approved patch requires its SHA-256")
    source = relative(value.get("file"))
    paths = value.get("paths")
    if not isinstance(paths, list) or not 1 <= len(paths) <= 64:
        raise ValueError("Approve one to 64 exact text paths")
    paths = [relative(item) for item in paths]
    if len(set(paths)) != len(paths) or source in paths or any(
            Path(path).suffix.lower() in {".exe", ".dll", ".lnk"}
            or any(bit.startswith(".") or bit.endswith((" ", ".")) for bit in Path(path).parts)
            for path in paths):
        raise ValueError("Patch targets must be exact, ordinary project text paths")
    return {"file": source, "sha256": value["sha256"], "paths": paths}

def contents(root, spec):
    with file_path(root, spec["file"]).open("rb") as stream:
        data = stream.read(MAX_PATCH + 1)
    if len(data) > MAX_PATCH or b"\0" in data or hashlib.sha256(data).hexdigest() != spec["sha256"]:
        raise ValueError("Patch exceeds its limit or has changed after approval")
    data.decode("utf-8")
    if UNSUPPORTED.search(data) or any(mode != b"100644" for mode in CREATE.findall(data)):
        raise ValueError("Only ordinary text additions and edits are supported")
    stats = git(root, "apply", "--numstat", "-z", "-", payload=data).stdout
    paths = set()
    for entry in stats.rstrip(b"\0").split(b"\0"):
        added, removed, path = entry.split(b"\t", 2)
        if not added.isdigit() or not removed.isdigit() or not path:
            raise ValueError("Unrecognised patch path")
        name = path.decode("utf-8")
        file_path(root, name)
        paths.add(name)
    if paths != set(spec["paths"]):
        raise ValueError("Patch paths do not match the approved scope")
    return data

def apply(job, task):
    root = worktree(job["project"])
    before = task["_patch_before"]
    metrics = {}
    try:
        if fingerprint(root)["fingerprint"] != before["fingerprint"]:
            return {"fault": "patch_worktree_changed"}
        data = contents(root, task["approved_patch"])
        git(root, "apply", "--check", "-", payload=data)
        if fingerprint(root)["fingerprint"] != before["fingerprint"]:
            return {"fault": "patch_worktree_changed"}
        metrics["patch_started"] = True
        git(root, "apply", "-", payload=data)
        after = fingerprint(root)
        if after["head"] != before["head"] or after["fingerprint"] == before["fingerprint"]:
            return {"fault": "patch_worktree_verification_failed", "metrics": metrics}
        git(root, "apply", "--reverse", "--check", "-", payload=data)
        return {"answer": RESULT, "metrics": metrics | {"patch_checkpoint": after}}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"fault": "approved_patch_failed", "metrics": metrics}
