"""Install the portable ANTOS package in a local user profile."""
import argparse
import copy
from contextlib import contextmanager
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import uuid
from pathlib import Path

SOURCE = Path(__file__).resolve().parent
VERSION = "6.3.2"
BEGIN = "<!-- gigachad-codex:begin -->"
END = "<!-- gigachad-codex:end -->"
DOCUMENTS = ("START.md", "INSTALL.md", "USAGE.md", "V3.md", "V4.md", "V5.md", "ANTOS.md", "ARCHITECTURE.md", "INTEGRATIONS.md", "CHANGELOG.md", "TESTER_RU.md", "FUNCTIONAL_INTEGRATION_RU.md")
TOOL_SUFFIXES = {".py", ".ps1", ".cmd", ".json", ".txt", ".mjs"}

def sha(data):
    return hashlib.sha256(data).hexdigest()

def existing(path):
    return path.read_bytes() if path.exists() else None

def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        handle.write(data)
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)

def merge_config(data):
    bom = bool(data and data.startswith(b"\xef\xbb\xbf"))
    text = (data or b"").decode("utf-8-sig")
    newline = "\r\n" if "\r\n" in text else "\n"
    current = tomllib.loads(text)
    settings = [
        ("features", "memories", True, "true"),
        ("memories", "disable_on_external_context", True, "true"),
    ]
    openai_default = current.get("model_provider", "openai") == "openai"
    if openai_default and current.get("model", "gpt-6.2-sol") == "gpt-6.2-sol":
        settings.extend([
            (None, "model", "gpt-6.2-sol", '"gpt-6.2-sol"'),
            (None, "model_reasoning_effort", "medium", '"medium"'),
        ])
    for section, key, value, literal in settings:
        table = current.get(section, {}) if section else current
        if key in table:
            continue
        expected = copy.deepcopy(current)
        (expected.setdefault(section, {}) if section else expected)[key] = value
        line = f"{key} = {literal}{newline}"
        if section is None:
            candidate = line + text
        elif section not in current:
            separator = newline if not text or text.endswith("\n") else newline * 2
            candidate = text + separator + f"[{section}]{newline}" + line
        else:
            header = re.search(
                rf"(?m)^[ \t]*\[{section}\][ \t]*(?:#[^\r\n]*)?(?:\r?\n|$)", text
            )
            if header is None:
                print(f"Preserved custom TOML layout. Set {section}.{key} manually if desired.")
                continue
            separator = "" if header.group().endswith("\n") else newline
            candidate = text[:header.end()] + separator + line + text[header.end():]
        try:
            actual = tomllib.loads(candidate)
        except tomllib.TOMLDecodeError:
            actual = None
        if actual != expected:
            setting = f"{section}.{key}" if section else key
            print(f"Preserved existing TOML. Set {setting} manually if desired.")
            continue
        text, current = candidate, actual
    return text.encode("utf-8-sig" if bom else "utf-8")

def merge_guidance(data, fragment, prior_hash):
    content = (data or b"").decode("utf-8-sig")
    if BEGIN in content or END in content:
        if content.count(BEGIN) != 1 or content.count(END) != 1:
            raise ValueError("Existing GigaChad markers are ambiguous. Back up and resolve them before installation.")
        start = content.index(BEGIN)
        finish = content.index(END) + len(END)
        if finish <= start:
            raise ValueError("Existing GigaChad markers are out of order.")
        old_fragment = content[start:finish]
        if old_fragment != fragment and sha(old_fragment.encode("utf-8")) != prior_hash:
            raise ValueError("Existing GigaChad instructions have local changes. Back up and review them before updating.")
        updated = content[:start] + fragment + content[finish:]
    else:
        separator = "\n\n" if content and not content.endswith("\n\n") else ""
        updated = content + separator + fragment + "\n"
    encoding = "utf-8-sig" if data and data.startswith(b"\xef\xbb\xbf") else "utf-8"
    return updated.encode(encoding)

def package_tools():
    base = SOURCE / "tools"
    return sorted(file for file in base.rglob("*")
                  if file.is_file() and not file.is_symlink() and file.suffix in TOOL_SUFFIXES
                  and all(not part.startswith(".") and part != "__pycache__"
                          for part in file.relative_to(base).parts)
                  and file.name not in ("python-path.txt", "public-nvidia-consent.flag"))

def scope_guard(path, user_home, codex_home):
    package = codex_home / "gigachad-codex"
    skills = user_home / ".agents/skills"
    if path == codex_home / "config.toml" or path in (codex_home / "AGENTS.md", codex_home / "AGENTS.override.md"):
        return path.resolve() == path
    if path.parent == codex_home / "agents":
        return (path.name.startswith(("gigachad_", "antos_")) and path.suffix == ".toml" and path.resolve() == path)
    if path == skills / "gigachad-codex/SKILL.md":
        return path.resolve() == path
    if path.is_relative_to(skills):
        relative = path.relative_to(skills)
        return str(relative.parts[0]) in {item.name for item in (SOURCE / "skills").iterdir()
                                         if item.is_dir()} and path.resolve() == path
    if path.is_relative_to(package):
        relative = path.relative_to(package)
        return (relative.parts[0] == "tools" or relative.as_posix() in DOCUMENTS) and path.resolve() == path
    return False

def legacy_ownership(package):
    raw = existing(package / "manifest.json")
    if raw is None:
        return {}
    manifest = json.loads(raw)
    records = manifest.get("files", [])
    return {str(Path(item["path"])): item["sha256"] for item in records
            if isinstance(item, dict) and isinstance(item.get("path"), str)
            and isinstance(item.get("sha256"), str)}

def install(user_home, codex_home, allow_public_nvidia, dry_run=False):
    package = codex_home / "gigachad-codex"
    manifest_path = package / "deployment.json"
    old_manifest = existing(manifest_path)
    prior = json.loads(old_manifest) if old_manifest else {}
    ownership = legacy_ownership(package) | prior.get("owned", {})
    planned = {}
    removals = {}

    def add_owned(path, data):
        if not scope_guard(path, user_home, codex_home):
            raise ValueError(f"Unsafe installation path: {path}")
        before = existing(path)
        if before is not None and before != data and ownership.get(str(path)) != sha(before):
            raise FileExistsError(f"Existing file is not owned by this package or has local changes: {path}")
        planned[path] = data

    old_skill = user_home / ".agents/skills/gigachad-codex/SKILL.md"
    new_skill = SOURCE / "skills/antos/SKILL.md"
    old_bytes = existing(old_skill)
    if old_bytes is not None:
        if not scope_guard(old_skill, user_home, codex_home) or ownership.get(str(old_skill)) != sha(old_bytes):
            raise FileExistsError(f"Legacy skill is not owned or has local changes: {old_skill}")
        if not new_skill.is_file():
            raise FileNotFoundError(f"Packaged replacement skill is missing: {new_skill}")
        removals[old_skill] = old_bytes

    gateway_path = package / "tools/gateway.ps1"
    for file in sorted((SOURCE / "skills").rglob("*.md")):
        relative = file.relative_to(SOURCE / "skills")
        content = file.read_bytes()
        if relative.as_posix() == "external-llm-gateway/SKILL.md":
            content = content.replace(b"@@GATEWAY_PATH@@", gateway_path.as_posix().encode("utf-8"))
        add_owned(user_home / ".agents/skills" / relative, content)
    for file in sorted((SOURCE / "agents").glob("*.toml")):
        tomllib.loads(file.read_text(encoding="utf-8"))
        add_owned(codex_home / "agents" / file.name, file.read_bytes())
    for file in package_tools():
        name = file.relative_to(SOURCE / "tools")
        add_owned(package / "tools" / name, file.read_bytes())
    for name in DOCUMENTS:
        document = SOURCE / name
        if document.is_file():
            add_owned(package / name, document.read_bytes())
    add_owned(package / "tools/python-path.txt", (sys.executable + "\n").encode("utf-8"))

    consent_path = package / "tools/public-nvidia-consent.flag"
    if allow_public_nvidia:
        add_owned(consent_path, b"granted\n")
    elif existing(consent_path) == b"granted\n" and ownership.get(str(consent_path)) == sha(b"granted\n"):
        add_owned(consent_path, b"granted\n")

    config_path = codex_home / "config.toml"
    if not scope_guard(config_path, user_home, codex_home):
        raise ValueError("Unsafe configuration path")
    original_config = existing(config_path)
    updated_config = merge_config(original_config)
    config_updated = updated_config != original_config
    guide_path = codex_home / "AGENTS.md"
    override = codex_home / "AGENTS.override.md"
    if override.is_file() and override.read_bytes().strip():
        guide_path = override
    if not scope_guard(guide_path, user_home, codex_home):
        raise ValueError("Unsafe guidance path")
    original_guide = existing(guide_path)
    fragment = (SOURCE / "AGENTS.fragment.md").read_text(encoding="utf-8").strip()
    guidance_hash = prior.get("guidance_sha256")
    if guidance_hash is None and original_guide and ownership.get(str(guide_path)) == sha(original_guide):
        # Legacy manifests attest the entire file. Replace only its marked package block.
        marked = original_guide.decode("utf-8-sig")
        if marked.count(BEGIN) == marked.count(END) == 1:
            guidance_hash = sha(marked[marked.index(BEGIN):marked.index(END) + len(END)].encode("utf-8"))
    updated_guide = merge_guidance(original_guide, fragment, guidance_hash)
    originals = {path: existing(path) for path in planned}
    owned = {str(path): sha(data) for path, data in planned.items()}

    if config_updated:
        originals[config_path] = original_config
        planned[config_path] = updated_config
    originals[guide_path] = original_guide
    planned[guide_path] = updated_guide
    changed = {path: data for path, data in planned.items() if originals[path] != data}
    manifest = {
        "version": VERSION,
        "owned": owned,
        "guidance_path": str(guide_path),
        "guidance_sha256": sha(fragment.encode("utf-8")),
        "config_path": str(config_path),
        "backup": prior.get("backup"),
    }
    if not changed and not removals and manifest == prior:
        print("ANTOS is already up to date.")
        return

    if dry_run:
        print(json.dumps([str(p) for p in changed] + [str(p) for p in removals], indent=2))
        return
    backup = package / "install-backups" / uuid.uuid4().hex
    backup.mkdir(parents=True)
    snapshot = {}
    for path in [*changed, *removals]:
        before = originals.get(path, removals.get(path))
        name = f"{len(snapshot):02}-{path.name}" if before is not None else None
        if name:
            (backup / name).write_bytes(before)
        snapshot[str(path)] = {
            "backup_file": name, "before_sha256": sha(before) if before is not None else None,
            "after_sha256": sha(changed[path]) if path in changed else None,
        }
    if old_manifest is not None:
        (backup / "deployment.json").write_bytes(old_manifest)
    (backup / "changes.json").write_text(json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    manifest["backup"] = str(backup)

    written = []
    try:
        for path, after in changed.items():
            if existing(path) != originals[path]:
                raise RuntimeError(f"File changed during installation: {path}")
            if originals[path] is None:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as handle:
                    handle.write(after)
            else:
                atomic_write(path, after)
            written.append(path)
        for path, before in removals.items():
            if existing(path) != before:
                raise RuntimeError(f"File changed during installation: {path}")
            path.unlink()
            written.append(path)
        if existing(manifest_path) != old_manifest:
            raise RuntimeError("Deployment manifest changed during installation.")
        atomic_write(manifest_path, (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    except BaseException:
        for path in reversed(written):
            expected_after = changed.get(path)
            if (expected_after is None and existing(path) is None) or existing(path) == expected_after:
                original = originals.get(path, removals.get(path))
                if original is None:
                    path.unlink()
                else:
                    atomic_write(path, original)
        raise
    print(f"ANTOS {VERSION} installed. Skills: {user_home / '.agents/skills'}.")
    print(f"Gateway: {gateway_path}.")
    print(f"Checksums and backup: {manifest_path}.")

def restore_latest(codex_home, user_home, dry_run=False):
    package = codex_home / "gigachad-codex"
    manifest_path = package / "deployment.json"
    manifest = json.loads(manifest_path.read_bytes())
    backup = Path(manifest["backup"]).resolve()
    if not backup.is_relative_to(package / "install-backups"):
        raise ValueError("Invalid backup location")
    snapshot = json.loads((backup / "changes.json").read_bytes())
    planned = {}
    for name, info in snapshot.items():
        path = Path(name)
        if not scope_guard(path, user_home, codex_home):
            raise ValueError("Invalid restore target")
        current = existing(path)
        if (sha(current) if current is not None else None) != info["after_sha256"]:
            raise ValueError(f"Restore conflict: {path}")
        old = None
        if info["backup_file"]:
            source = (backup / info["backup_file"]).resolve()
            if not source.is_relative_to(backup): raise ValueError("Invalid backup file")
            old = source.read_bytes()
            if sha(old) != info["before_sha256"]: raise ValueError("Backup checksum mismatch")
        planned[path] = (current, old)
    if dry_run:
        print(json.dumps([str(p) for p in planned], indent=2)); return
    written = []
    try:
        for path,(current,old) in planned.items():
            if existing(path) != current: raise ValueError("Concurrent modification")
            if old is None: path.unlink()
            else: atomic_write(path,old)
            written.append(path)
        previous = existing(backup / "deployment.json")
        if previous is None: manifest_path.unlink()
        else: atomic_write(manifest_path,previous)
    except BaseException:
        for path in reversed(written):
            current, restored = planned[path]
            if existing(path) == restored:
                if current is None:
                    path.unlink()
                else:
                    atomic_write(path, current)
        raise
    print("Previous deployment restored; runtime state preserved.")

@contextmanager
def installation_guard(codex_home, dry_run):
    db = codex_home / "gigachad-codex/state/antos.sqlite3"
    if dry_run or not db.is_file():
        yield
        return
    sys.path.insert(0, str(SOURCE / "tools"))
    try:
        from antos import controller_lock
        with controller_lock(db, ".watch.lock"), controller_lock(db):
            yield
    finally:
        sys.path.pop(0)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-home", type=Path, default=Path.home())
    parser.add_argument("--codex-home", type=Path, default=os.environ.get("CODEX_HOME"))
    parser.add_argument("--allow-public-nvidia", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--restore", action="store_true")
    args = parser.parse_args()
    checksums = json.loads((SOURCE / "SHA256SUMS.json").read_text(encoding="utf-8"))
    required = {file.relative_to(SOURCE).as_posix() for file in package_tools()}
    required |= {file.relative_to(SOURCE).as_posix() for file in (SOURCE / "skills").rglob("*.md")}
    required |= {file.relative_to(SOURCE).as_posix() for file in (SOURCE / "agents").glob("*.toml")}
    required |= {"Install.cmd", "Install.ps1", "install.py", "AGENTS.fragment.md", *DOCUMENTS}
    if not required <= checksums.keys():
        raise ValueError("Archive integrity manifest omits installed files")
    for name, digest in checksums.items():
        path = (SOURCE / name).resolve()
        if not path.is_relative_to(SOURCE) or sha(path.read_bytes()) != digest:
            raise ValueError(f"Archive integrity check failed for {name}")
    user_home = args.user_home.resolve()
    codex_home = (args.codex_home or user_home / ".codex").resolve()
    if args.restore:
        with installation_guard(codex_home, args.dry_run):
            restore_latest(codex_home, user_home, args.dry_run)
        return
    subprocess.run(
        [sys.executable, "-B", "-m", "unittest", "discover", "-s", str(SOURCE / "tools"), "-p", "test_*.py"],
        check=True, cwd=SOURCE, stdout=subprocess.PIPE,
    )
    with installation_guard(codex_home, args.dry_run):
        install(user_home, codex_home, args.allow_public_nvidia, args.dry_run)

if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Installation stopped: {error}", file=sys.stderr)
        sys.exit(1)
