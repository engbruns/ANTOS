# ANTOS

**Adaptive Networked Task Orchestration System**

[Русская версия](README.ru.md)

ANTOS is an experimental, bio-inspired orchestration system for models, agents and software tools. Its registered-task controller runs a dependency graph, selects eligible executors under resource and permission constraints, and uses verified outcomes to inform subsequent routing. The Codex skill applies the operating policy to interactive sessions, including explicit roles, models and reasoning effort for delegation. [Architecture and algorithms](docs/architecture/overview.md)

**Latest stable release: 6.3.3** · [Release](https://github.com/engbruns/ANTOS/releases/tag/v6.3.3) · [Windows portable ZIP](https://github.com/engbruns/ANTOS/releases/download/v6.3.3/ANTOS-v6.3.3-portable.zip) · [SHA-256](https://github.com/engbruns/ANTOS/releases/download/v6.3.3/ANTOS-v6.3.3-portable.zip.sha256)

## Architecture

```mermaid
flowchart TD
    SPEC["Task graph with routes and permissions"] --> SCOUT["Scout: dependency and write-scope checks"]
    GRAPH["Graphify: tracked-code AST, optional"] -.-> SCOUT
    SCOUT --> QUEUE["Ready tasks and concurrency policy"]
    QUEUE --> ROUTER["Permitted routes, quota reserve and history"]
    QUOTA["Five-hour and weekly quota"] -.-> ROUTER
    ROUTER --> TOOL["Deterministic tools"]
    ROUTER --> NATIVE["Codex: Luna, Sol, Astra"]
    ROUTER --> MODEL["Local or approved external models"]
    TOOL --> VERIFY["Verify result"]
    NATIVE --> VERIFY
    MODEL --> VERIFY
    VERIFY -->|"Success or failure"| STORE["SQLite state, results and route observations"]
    STORE -->|"Verified dependencies"| QUEUE
    STORE -.->|"Historical observations"| ROUTER
    STORE -->|"NIGHTMARE graph complete"| REVIEW["Independent evidence review"]
```

- **Routes.** Deterministic tools handle checks, hashing and other supported operations. A job may offer Luna for inexpensive work, Sol for implementation and integration, and Astra for narrowly scoped advice. `submit-text` generates Sol or a deterministic route by default. Explicit graphs can offer local runtimes or external executors with consent.
- **Resources.** Admission checks availability, permissions, deadlines, the five-hour and weekly quota windows, and upper-bound estimates. Past verified outcomes, task suitability and observed cost rank permitted routes. Luna Medium covers bounded analysis. Higher-cost Codex routes require a reason in every mode. Model IDs and the selected effort depend on the configured routes and available Codex models.
- **Task division.** A job supplies its dependency graph. Automatic division is currently implemented for a bounded deterministic sum. Functional group labels influence scheduling and history. Dynamic recruitment changes the concurrency target using task signals, dependencies and conflicting write scopes.
- **Coordination and memory.** SQLite stores checkpoints and verified dependencies, the stigmergic coordination mechanism for registered work. Route feedback is reinforced and decays with age. The legacy engine has a separate SQLite context-retrieval path. Direct Codex chat activity follows the skill policy and has its own execution path. [Mechanisms and audit](docs/reports/implementation-audit.md)

## Operating modes

| Mode | Intended use |
| --- | --- |
| `LOW` | Default. Deterministic operations first, Sol Medium for core work, Luna where useful. Astra disabled. |
| `MEDIUM` | Standard development and bounded escalation. The policy permits one limited Astra Low consultation. |
| `HIGH` | Work with valuable independent stages and broader routing within approved limits. |
| `NIGHTMARE` | Registered long-running work, quota-aware resumption, checkpoint verification and independent acceptance. |

```text
$antos low
$antos medium
$antos high
$antos nightmare
```

The chat commands set operating policy. Model and quota access depend on Codex. The [execution policies](docs/architecture/overview.md#routing-and-budgets) describe the controller thresholds and escalation logic.

## NIGHTMARE and Completion Gate

```mermaid
flowchart TD
    REGISTER["Register scope, evidence criteria and auditor key"] --> QUOTA["Read fresh quota and arm the wake-up"]
    QUOTA --> UNLAZY["Activate pinned Unlazy and lint the tree"]
    UNLAZY --> RUN["Execute and checkpoint verified stages"]
    RUN -->|"Quota unavailable"| WAIT["Wait for reset and grace period"]
    WAIT -->|"Desktop heartbeat or CLI supervisor"| QUOTA
    RUN -->|"Graph complete"| SIGN["Independent auditor signs current evidence"]
    SIGN --> GATE["Completion Gate verifies signature, evidence and tree"]
    GATE -->|"Pass"| DONE["Close job and controller alarm"]
    GATE -->|"Unmet criterion"| REPAIR["Record failure and repair"]
    REPAIR --> RUN
```

The Windows CLI can resume an explicitly approved saved job. Codex Desktop requires an app-scheduled message in the same chat, with a fresh quota check on return and one executor. The controller closes its alarm on acceptance. The Desktop schedule is removed separately. Unlazy checks the registered acceptance tree. Completion Gate verifies current evidence, the pinned auditor's signature and the result of running the tree checker again. [Lifecycle and trust boundary](docs/architecture/overview.md#nightmare-and-completion-gate)

## Integrations

| Component | Role in 6.3.3 |
| --- | --- |
| Graphify | Local code-only AST and affected test selection when enabled. |
| Unlazy | Pinned upstream parser, linter and checker for acceptance trees. |
| Context7 and Scrapling | Version-aware documentation retrieval and approved public web extraction. |
| Magpie and Orca | Explicit model gateway route and inspection of isolated local worktrees. |
| llama.cpp, Ollama and LM Studio | Optional local model execution. |
| NVIDIA and OpenRouter | External catalog and approved model requests. |

See the [integration matrix](docs/integrations/README.md) for upstream versions, dependencies, limitations and trial coverage. [Third-party notices](THIRD_PARTY_NOTICES.md) record redistributed code and licensing.

## Installation and development

The portable installer targets Windows with Python 3.11+. Git is needed for graph and worktree features. NIGHTMARE acceptance uses Node.js and OpenSSH. A signed-in compatible Codex host is required for native model stages.

```powershell
.\Install.cmd --dry-run
.\Install.cmd
```

From a clone, use `python -B -m unittest discover -s tools -p 'test_*.py'` and `python -B scripts/build_portable.py` in the documented build environment. [Install, update, rollback and reproducible build](docs/installation/README.md) · [Contributing](CONTRIBUTING.md)

## Research and limitations

ANTOS tests computational analogues of division of labour, functional groups, threshold recruitment, stigmergic signals, collective memory, pheromone reinforcement and evaporation, and state switching. Efficiency and generalisation are research hypotheses. Three-role live selection, external generation and quota restart must be evaluated separately from offline regressions. [Research methodology](docs/research/README.md) · [Implementation audit](docs/reports/implementation-audit.md) · [Security](SECURITY.md)

ANTOS source is licensed under [Apache 2.0](LICENSE). Bundled upstream files retain their [original license](tools/unlazy/LICENSE.txt).

## Experimental development (6.4.0 candidate)

New registered jobs support catalog-resolved GPT-6 model families rather than a mandatory newest version, with pinned roles retained as a compatibility policy. Optional guidance is matched to executor capabilities without changing permissions or acceptance. The opt-in [task–space–route prototype](docs/research/tsr.md) tests typed inter-process reads, duty leases and verified workflow recipes. Freehand is an architectural inspiration only, not a runtime dependency. These are development changes; the release links above still refer to the unchanged 6.3.3 package.
