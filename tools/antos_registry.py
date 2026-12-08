"""Local competence metadata and observed executor availability."""
import hashlib
import os
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
PACKAGED = {
    "architecture-graph", "context-optimizer", "project-memory", "scientific-editor",
    "usage-monitor", "verification-engine", "adaptive-model-orchestrator",
}

def metadata(file):
    with file.open("r", encoding="utf-8-sig") as stream:
        if stream.readline(512).strip() != "---":
            return {}
        result = {}
        for _ in range(24):
            line = stream.readline(1000).strip()
            if line == "---":
                return result
            key, sep, value = line.partition(":")
            if sep and key in {"name", "description", "license", "version", "compatibility"}:
                result[key] = value.strip().strip('"').strip("'")
    return {}

def catalog(roots, query="", limit=10):
    terms = set(re.findall(r"\w+", query.casefold()))
    matches = []
    for parent in set(Path(p).resolve(strict=True) for p in roots):
        for file in parent.glob("*/SKILL.md"):
            if not file.is_file() or file.resolve() != file:
                continue
            try:
                item = metadata(file)
            except (OSError, UnicodeError):
                continue
            slug = file.parent.name
            if not item or not item.get("description"):
                continue
            score = sum(term in (slug + " " + item["description"]).casefold() for term in terms)
            if terms and not score:
                continue
            matches.append((score, slug, str(file), item))
    matches.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [{"id": slug, "source": path, "license": item.get("license"), "version": item.get("version"),
             "compatibility": item.get("compatibility"), "description": item["description"]}
            for _, slug, path, item in matches[:limit]]

VERSION = re.compile(r"\d+\.\d+\.\d+")
SKILL_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
SHA256 = re.compile(r"[0-9a-f]{64}")

def ecc_root(version):
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise ValueError("Pin the installed ECC version")
    home = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex").resolve()
    root = home / "plugins/cache/ecc/ecc" / version / "skills"
    if root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError("The pinned ECC skill directory is unavailable")
    return root

def ecc_skill(reference, describe=False):
    if not isinstance(reference, dict) or not SKILL_NAME.fullmatch(str(reference.get("name", ""))):
        raise ValueError("Choose one named ECC skill")
    root = ecc_root(reference.get("version"))
    file = root / reference["name"] / "SKILL.md"
    if file.resolve(strict=True) != file:
        raise ValueError("ECC skills cannot be loaded through links")
    with file.open("rb") as stream:
        content = stream.read(16385)
    if len(content) > 16384 or not metadata(file):
        raise ValueError("ECC skill must have bounded, valid local instructions")
    actual = hashlib.sha256(content).hexdigest()
    details = {"skill": "ecc:" + reference["name"], "version": reference["version"], "sha256": actual}
    if describe:
        return details | {"source": str(file), "metadata": metadata(file)}
    if not SHA256.fullmatch(str(reference.get("sha256", ""))) or actual != reference["sha256"]:
        raise ValueError("ECC skill differs from its approved SHA-256")
    return content.decode("utf-8-sig"), details

def instructions(names, ecc=None):
    base = ROOT / "skills"
    if not base.is_dir():
        base = Path.home() / ".agents/skills"
    sections = []
    fingerprints = []
    for name in names:
        if name not in PACKAGED:
            raise ValueError("The competence must be approved in the ANTOS registry")
        path = base / name / "SKILL.md"
        if path.resolve() != path or not path.is_file():
            raise ValueError("The registered competence is unavailable")
        with path.open("rb") as data:
            content = data.read(4097)
        if len(content) > 4096 or not metadata(path):
            raise ValueError("Registered skill must have bounded, valid local instructions")
        sections.append(content.decode("utf-8-sig"))
        fingerprints.append({"skill": name, "sha256": hashlib.sha256(content).hexdigest()})
    if ecc is not None:
        text, details = ecc_skill(ecc)
        sections.append(text)
        fingerprints.append(details)
    return "\n\n".join(sections), fingerprints

def cooldown(db, profile, key, now):
    row = db.execute("SELECT reopen FROM executor_health WHERE profile=? AND route=?", (profile, key)).fetchone()
    return row["reopen"] if row and row["reopen"] > now else None

def observe(db, profile, key, fault, now):
    if fault in {"verification_failed", "missing_result", "edit_verification_failed", "project_edit_conflict"}:
        return
    if fault is None:
        db.execute("DELETE FROM executor_health WHERE profile=? AND route=?", (profile, key))
        return
    row = db.execute("SELECT failures,reopen FROM executor_health WHERE profile=? AND route=?", (profile, key)).fetchone()
    old = row["failures"] if row and row["reopen"] + 900 >= now else 0
    count = min(old + 1, 6)
    after = now + 60 * 2 ** (count - 2) if count >= 2 else now
    db.execute("""INSERT INTO executor_health VALUES (?,?,?,?)
        ON CONFLICT(profile,route) DO UPDATE SET failures=excluded.failures,reopen=excluded.reopen""",
        (profile, key, count, after))

def observed_cost(metrics):
    usage = metrics.get("usage")
    usd = None
    tokens = None
    if isinstance(usage, dict):
        cost = usage.get("cost")
        if type(cost) in (float, int) and 0 <= cost < 1e6:
            usd = cost
        incoming = usage.get("input_tokens", usage.get("prompt_tokens"))
        outgoing = usage.get("output_tokens", usage.get("completion_tokens"))
        cached = usage.get("cached_input_tokens")
        if type(incoming) is int and type(outgoing) is int and incoming >= 0 and outgoing >= 0:
            tokens = max(0, incoming - (cached if type(cached) is int else 0)) + outgoing
    return {"observed_cost_usd": usd, "observed_uncached_and_output_tokens": tokens}
