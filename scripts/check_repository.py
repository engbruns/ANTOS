"""Check tracked source, documentation links, and public-tree file policy."""

import json
from pathlib import Path
import re
import subprocess
import tomllib
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[1]
LINK = re.compile(r"\[[^\]\n]+\]\(([^)\s]+)\)")
DIAGRAM = re.compile(r"^```mermaid\s*\n(.*?)^```", re.MULTILINE | re.DOTALL)
FENCE = re.compile(r"^```[^\n]*\n.*?^```[^\n]*", re.MULTILINE | re.DOTALL)
SENSITIVE_SUFFIX = {".db", ".sqlite", ".sqlite3", ".pem", ".key", ".log", ".pfx", ".p12"}
SENSITIVE_NAMES = {"auth.json", "credentials.json", "id_rsa", "id_ed25519", "desktop.ini"}
SENSITIVE_DIRS = {"state", "profiles", "install-backups", "__pycache__"}
HISTORICAL_ASSETS = {"ANTOS-v6.3.2-portable.zip", "ANTOS-v6.3.2-portable.zip.sha256"}


def git_files():
    data = subprocess.check_output(["git", "-C", ROOT, "ls-files", "-z"])
    return [ROOT / name for name in data.decode("utf-8").split("\0") if name]


def check_links(path):
    text = FENCE.sub("", path.read_text(encoding="utf-8-sig"))
    for target in LINK.findall(text):
        url = urlsplit(target)
        if url.scheme or url.netloc or not url.path:
            continue
        destination = (path.parent / unquote(url.path)).resolve()
        if not destination.is_relative_to(ROOT) or not destination.exists():
            yield f"Broken relative link: {path.relative_to(ROOT)} -> {target}"


def check_files(paths):
    errors = []
    for path in paths:
        relative = path.relative_to(ROOT)
        name = relative.as_posix()
        if (path.is_symlink() or path.suffix.lower() in SENSITIVE_SUFFIX
                or SENSITIVE_DIRS.intersection(relative.parts) or path.name in SENSITIVE_NAMES
                or (path.name.startswith(".env") and path.name != ".env.example")
                or (path.suffix.lower() == ".zip" and name not in HISTORICAL_ASSETS)):
            errors.append(f"Prohibited public file: {name}")
        if path.suffix == ".py":
            compile(path.read_bytes(), name, "exec")
        elif path.suffix == ".mjs":
            subprocess.run(["node", "--check", path], check=True)
        elif path.suffix == ".json":
            json.loads(path.read_bytes())
        elif path.suffix == ".toml":
            tomllib.loads(path.read_text(encoding="utf-8"))
        elif path.suffix == ".md":
            errors.extend(check_links(path))
    en, ru = [(ROOT / name).read_text(encoding="utf-8-sig") for name in ("README.md", "README.ru.md")]
    if not DIAGRAM.findall(en) or DIAGRAM.findall(en) != DIAGRAM.findall(ru):
        errors.append("English and Russian README Mermaid diagrams must match")
    return errors


if __name__ == "__main__":
    files = git_files()
    problems = check_files(files)
    if problems:
        raise SystemExit("\n".join(problems))
    print(f"Validated {len(files)} tracked files, local documentation links and bilingual diagrams")
