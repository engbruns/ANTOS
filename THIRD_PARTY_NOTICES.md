# Third-party notices

ANTOS's own source is available under [Apache License 2.0](LICENSE). The ANTOS project and upstream projects retain their respective attribution and copyright.

## Distributed source

The portable 6.3.2 distribution includes files from **Unlazy 2.1.0**, upstream commit `16671491f6679ad9378f52604d3bc2415b4120c7`, copyright © 2026 Leonxlnx, under the MIT license. Preserve the [MIT license and copyright notice](tools/unlazy/LICENSE.txt). [Provenance](tools/unlazy/PROVENANCE.txt) and the [file hash inventory](tools/unlazy/sha256.json) record the distributed parser, executables and their supporting modules. ANTOS supplies a separate adapter in [antos_unlazy.py](tools/antos_unlazy.py).

## Optional dependencies and services

The portable archive ships no external model weights, browser profiles, model-server binaries or API clients from other projects. Graphify, Scrapling, Playwright and Chromium, the local model servers, Magpie and Orca remain separately installed components under their upstream terms. Context7, NVIDIA and OpenRouter are called over their published service interfaces. Review the current provider terms before using their endpoints and review model-weight terms separately from the runtime license. The [integration inventory](docs/integrations/README.md) records the versions and license evidence for those components and the earlier GigaChad integrations.

The GitHub `v6.3.2` ZIP preserves the historical archive bytes. Its existing Unlazy notice remains in the archive. The Apache 2.0 grant for ANTOS source is published with the tagged source and this notice. Development snapshot builds include both `LICENSE` and this notice.
