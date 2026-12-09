# Install, rebuild and restore ANTOS 6.3.3

The supported installer is Windows with Python 3.11 or later. Git enables Graphify and worktree-based execution. For the full NIGHTMARE acceptance path add Node.js and OpenSSH. Native stages further require a compatible, authenticated Codex App Server. The test suite uses fixtures and does not require a provider key.

## Install the portable release

Download the ZIP and its SHA-256 asset from the [6.3.3 release](https://github.com/engbruns/ANTOS/releases/tag/v6.3.3). In PowerShell, compare the result with the first field in the checksum file, then extract the archive and run the installer from its root.

```powershell
$expected = (Get-Content ANTOS-v6.3.3-portable.zip.sha256).Split()[0]
$actual = (Get-FileHash ANTOS-v6.3.3-portable.zip -Algorithm SHA256).Hash
if ($actual -ne $expected) { throw 'SHA-256 mismatch' }
Expand-Archive -LiteralPath .\ANTOS-v6.3.3-portable.zip -DestinationPath .\antos-extracted
Set-Location .\antos-extracted\ANTOS-v6.3.3
.\Install.cmd --dry-run
.\Install.cmd
```

The installer verifies `SHA256SUMS.json`, merges supported missing settings, and records checksums and backups. It installs skills and agent profiles in the selected user environment. Model and provider preferences can be compared with the [Codex template](../../config/codex.toml.example) and [provider template](../../config/providers.env.example). Start a new Codex chat and select a mode with `$antos low`, `$antos medium`, `$antos high` or `$antos nightmare`.

ANTOS 6.3.3 installs to `CODEX_HOME/antos`. For updates, stop running ANTOS controllers and then run the new portable version's dry run, review the paths and apply. Use the same installation profile when restoring. Locally edited files can stop the installer or restore operation. Resolve reported conflicts before continuing.

```powershell
.\Install.cmd --restore --dry-run
.\Install.cmd --restore
```

## Build from a clean clone

Use Windows CPython 3.12.7 and zlib 1.3.1 for byte-identical release builds. The build validates the committed source hashes and uses fixed ZIP metadata. Compare the resulting archive SHA-256 with the release asset. Node and OpenSSH are required for the corresponding acceptance tests. All core Python dependencies are in the standard library.

```powershell
git clone --branch v6.3.3 https://github.com/engbruns/ANTOS.git
Set-Location ANTOS
python -c "import sys, zlib; print(sys.version, zlib.ZLIB_RUNTIME_VERSION)"
python -B scripts/check_repository.py
python -B -m unittest discover -s tools -p 'test_*.py'
python -B scripts/build_portable.py
Get-Content .\dist\ANTOS-v6.3.3-portable.zip.sha256
```

The published checksum is an asset on the release page. Extract and install the rebuilt package using the same steps as for the downloaded ZIP. Use `python -B scripts/build_portable.py --development` to create a separate `-dev` archive with recalculated contents and an independent checksum for local iteration. New package input paths and a new release both require maintaining the release manifest.

The [original Russian tester guide](../../TESTER_RU.md) provides additional provider and host probes. Run live calls separately with a disposable project, explicit permission and a budget. [Implementation audit](../reports/implementation-audit.md)

## Migration and rollback

The installer checks ownership and refuses conflicting canonical and previous runtime state. After quiescing the previous launcher it copies SQLite with the backup API, moves state to the canonical path, archives the previous runtime, and updates supported Windows registrations. It preserves active job states and does not launch a controller. Stop all supervisors before rollback. Rollback carries forward canonical state, including new completed tasks, and restores the archived runtime and owned files. See the [migration report](../reports/legacy-cleanup.md).

For user-owned project notes, run `python -B install.py --project-memory PROJECT --dry-run` with the explicit project path. Omit `--dry-run` to migrate that directory to `.antos` or add `--restore` to reverse the move. When both directories exist the installer preserves them for a reviewed merge.
