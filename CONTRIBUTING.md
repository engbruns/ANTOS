# Contributing to ANTOS

Keep the package layout compatible with the Windows installer. `tools/` holds the Python controller, adapters and colocated regression tests. `agents/` and `skills/` are input to `install.py`. The portable manifest records the exact 6.3.2 inputs. Publication tools and current engineering guides live in `scripts/` and `docs/`.

For a code change, include a reproducible case and report the Python, Node and Codex versions relevant to it. Run the offline suite and repository checks from the root.

```powershell
python -B scripts/check_repository.py
python -B -m unittest discover -s tools -p 'test_*.py'
python -B scripts/build_portable.py --development
```

Report controlled fixtures and live provider trials separately. Record the actual model and quota source when the provider exposes them. Use redacted logs and synthetic projects for reports. A distributor should create a new release version when portable inputs change. See the [release build procedure](docs/installation/README.md).
