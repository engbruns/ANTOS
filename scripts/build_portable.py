"""Rebuild the versioned ANTOS portable package from its checked-in inputs."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import subprocess
import tempfile
import zipfile


ROOT = Path(__file__).resolve().parents[1]
VERSION = "6.4.0"
MANIFEST = "SHA256SUMS.json"
RELEASE_TIMESTAMP = (2026, 12, 12, 0, 0, 0)
NAMESPACES = {"agents", "skills", "tools"}
ROOT_FILES = {
    "AGENTS.fragment.md", "ANTOS.md", "ARCHITECTURE.md", "CHANGELOG.md",
    "FUNCTIONAL_INTEGRATION_RU.md", "INSTALL.md", "INTEGRATIONS.md", "Install.cmd",
    "Install.ps1", "START.md", "TESTER_RU.md", "LICENSE", "THIRD_PARTY_NOTICES.md", "install.py",
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def publish(staging, destination):
    if destination.is_file() and staging.read_bytes() == destination.read_bytes():
        return
    staging.replace(destination)


def read_input(name):
    path = PurePosixPath(name)
    if (not path.parts or path.as_posix() != name or path.is_absolute()
            or ".." in path.parts or "\\" in name or ":" in name
            or (name not in ROOT_FILES and path.parts[0] not in NAMESPACES)):
        raise ValueError(f"Unexpected portable path: {name}")
    source = ROOT.joinpath(*path.parts)
    if source.resolve() != source or not source.is_file():
        raise ValueError(f"Missing or linked portable input: {name}")
    return source.read_bytes()


def refresh_manifest():
    tracked = subprocess.check_output(['git','-C',ROOT,'ls-files','-z']).decode().split('\0')
    names = sorted(set(ROOT_FILES) | {name for name in tracked if name.split('/')[0] in NAMESPACES})
    hashes = {name:digest(read_input(name)) for name in names}
    (ROOT/MANIFEST).write_bytes((json.dumps(hashes,indent=2,ensure_ascii=False)+'\n').encode())


def build(output, development):
    manifest = (ROOT / MANIFEST).read_bytes()
    hashes = json.loads(manifest)
    if not isinstance(hashes, dict) or not ROOT_FILES.issubset(hashes):
        raise ValueError("Incomplete portable manifest")
    files = {name: read_input(name) for name in hashes}
    actual = {name: digest(data) for name, data in files.items()}
    basename = f"ANTOS-v{VERSION}"
    if development:
        basename += "-dev"
        manifest = (json.dumps(actual, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode()
    elif actual != hashes:
        changed = ", ".join(name for name in hashes if actual[name] != hashes[name])
        raise ValueError(f"Versioned source differs from the release manifest: {changed}")
    files[MANIFEST] = manifest

    output.mkdir(parents=True, exist_ok=True)
    archive_path = output / f"{basename}-portable.zip"
    with tempfile.TemporaryDirectory(dir=output) as temp:
        staging = Path(temp) / archive_path.name
        with zipfile.ZipFile(staging, "w") as archive:
            for name in files:
                entry = zipfile.ZipInfo(f"{basename}/{name}", date_time=RELEASE_TIMESTAMP)
                entry.create_system = 0
                entry.external_attr = 0o644 << 16
                archive.writestr(entry, files[name], compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
        with zipfile.ZipFile(staging) as archive:
            if archive.testzip() or archive.namelist() != [f"{basename}/{name}" for name in files]:
                raise ValueError("Portable archive failed structural verification")
            for name, data in files.items():
                if digest(archive.read(f"{basename}/{name}")) != digest(data):
                    raise ValueError(f"Portable archive failed content verification: {name}")
        sha256 = digest(staging.read_bytes())
        checksum = staging.with_suffix(".zip.sha256")
        checksum.write_bytes(f"{sha256}  {archive_path.name}\n".encode("ascii"))
        publish(staging, archive_path)
        publish(checksum, archive_path.with_suffix(".zip.sha256"))
    return archive_path, sha256


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    parser.add_argument("--refresh-manifest", action="store_true", help="Write fresh hashes for the staged release source")
    parser.add_argument("--development", action="store_true", help="Build a distinct local snapshot with recalculated hashes")
    args = parser.parse_args()
    if args.refresh_manifest:
        refresh_manifest()
        return
    archive, sha256 = build(args.output, args.development)
    print(f"{sha256}  {archive}")


if __name__ == "__main__":
    main()
