# ANTOS

**Adaptive Networked Task Orchestration System**

[Русская версия](./README.ru.md)

ANTOS is an experimental, bio-inspired system for adaptively orchestrating language models, agents, and software tools. It is being developed to extend the computing and tooling capabilities of Codex.

The project distributes work among executors based on subtask complexity, model specialization, available resources, and the results of previous iterations.

**Current version 6.3.2**

[Portable Windows package](./ANTOS-v6.3.2-portable.zip?raw=1) | [SHA-256](./ANTOS-v6.3.2-portable.zip.sha256)

## How it works

ANTOS assembles a team of executors dynamically and adjusts its strategy as a task progresses. A single task can use different models and levels of reasoning effort as needed.

The router weighs seven factors.

- Subtask type and complexity
- Dependencies between components
- Available compute resources
- Current quota limits
- Executor specialization
- Results of previous iterations
- The cost of coordination and verification

Software tools handle simple deterministic operations without language model calls. Tasks that require reasoning can be routed to Codex models, external providers, or local LLMs.

### Model orchestration

| Executor | Typical use |
| --- | --- |
| Deterministic tools | Search, indexing, calculations, graphs, and testing |
| Luna | Support work, context processing, and simple subtasks |
| Sol | Core development, analysis, and integration |
| Astra | Complex architecture, algorithm design, and research |
| External LLM | Independent and specialized subtasks |
| Local LLM | Local execution without consuming Codex quota |

These roles are flexible. As work progresses, the orchestrator can adjust the executor, reasoning effort, number of agents, and level of decomposition.

Model availability and delegation options depend on the runtime environment.

## Architecture

```mermaid
flowchart TD
    USER[User Task] --> SCOUT[Scout]
    SCOUT --> PLAN[Adaptive Task Division]

    PLAN --> ROUTER[Resource-aware Router]

    ROUTER --> DET[Deterministic Tools]
    ROUTER --> INT[Codex Models]
    ROUTER --> EXT[External LLM]
    ROUTER --> LOC[Local LLM]

    INT --> LUNA[Luna]
    INT --> SOL[Sol]
    INT --> ASTRA[Astra]

    DET --> VERIFY[Verification]
    LUNA --> VERIFY
    SOL --> VERIFY
    ASTRA --> VERIFY
    EXT --> VERIFY
    LOC --> VERIFY

    VERIFY --> GATE[Completion Gate]
    VERIFY --> MEMORY[Adaptive Memory]
    MEMORY --> ROUTER

    GATE -->|FAIL| PLAN
    GATE -->|PASS| DONE[Completed]

    RESOURCE[Resource Monitor] -.-> ROUTER
    CONTEXT[Shared Context] -.-> PLAN
    SUPERVISOR[Supervisor] -.-> PLAN
```

| Component | Purpose |
| --- | --- |
| Scout | Assesses the task and estimates the scope of changes |
| Task Division | Breaks down work adaptively and builds the task graph |
| Recruitment | Brings in additional executors as needed |
| Resource Router | Chooses models, tools, and execution strategies |
| Pheromone Memory | Collects statistics and adjusts routing priorities |
| Shared Context | Coordinates work through shared artifacts and contracts |
| State Switching | Switches execution states and strategies |
| Quota Monitor | Tracks available resources |
| Quota Estimator | Estimates compute requirements |
| Checkpoint Manager | Saves and restores task state |
| Supervisor | Manages resumption for registered tasks |
| Completion Gate | Checks evidence that the work is complete and controls when a task can close |

## Bio-inspired mechanisms

The architecture draws on the organization of natural multi-agent systems, especially ant colonies.

| Biological mechanism | Computational counterpart |
| --- | --- |
| Division of labor | Executor specialization |
| Functional groups | Temporary teams of agents |
| Dynamic recruitment | Adjusting the number of active executors |
| Stigmergy | Coordination through shared artifacts |
| Collective memory | Retaining information about completed tasks |
| Pheromone reinforcement | Adjusting strategy priorities based on past performance |
| Pheromone evaporation | Reducing the influence of older statistics |
| Threshold responses | Escalating when predefined conditions are met |
| Exploration and exploitation | Exploring new strategies and reusing proven ones |
| State switching | Changing how the group executes work |

Implementing these mechanisms and evaluating their effectiveness remain part of ongoing development and experimental research.

## Modes

| Mode | Resource policy |
| --- | --- |
| `LOW` | Minimizes resource use by prioritizing deterministic tools and economical models. Astra is disabled. |
| `MEDIUM` | Supports day-to-day development with limited escalation, delegation, and adaptive reasoning effort. |
| `HIGH` | Allows a wider choice of models and strategies within the allocated budget. |
| `NIGHTMARE` | Supports work across multiple quota windows without additional ANTOS limits on model selection or reasoning effort. Completeness checks and independent acceptance are required. |

```text
$antos low
$antos medium
$antos high
$antos nightmare
```

All modes prioritize efficient use of compute resources.

### NIGHTMARE

NIGHTMARE is for long-running tasks that may span more than one Codex quota window.

```mermaid
flowchart TD
    A[Start / Resume] --> B[Check Quota]
    B --> C[Schedule Next Wake-up]
    C --> D{Task Completed?}

    D -->|No| E[Execute Remaining Tasks]
    E --> F{Resources Available?}

    F -->|No| G[Save Checkpoint]
    G --> H[Wait for Quota Reset]
    H --> B

    F -->|Yes| I[Unlazy + Verification]
    I --> J{Completion Gate}

    J -->|FAIL| E
    J -->|PASS| K[Cancel Schedule]

    D -->|Yes| K
    K --> L[Completed]
```

- Schedule the next wake-up before starting work.
- Wake up 5–10 minutes after the quota resets.
- Restore the task context and state.
- Apply Unlazy.
- Obtain an independent audit.
- Check interfaces and visualizations where relevant.
- Close the task through Completion Gate.

Automatic resumption depends on the mechanisms available in Codex Desktop or the local controller. Platform and provider limits still apply.

## Integrations

ANTOS incorporates adaptations of third-party open-source projects, skills, and tools. It activates integrations as needed for the task.

### Context and knowledge

| Project | Purpose |
| --- | --- |
| [Graphify](https://github.com/Graphify-Labs/graphify) | Builds project graphs, analyzes dependencies, and identifies the scope of changes |
| [Context7](https://github.com/upstash/context7) | Retrieves documentation for software libraries |
| [Scrapling](https://github.com/D4Vinci/Scrapling) | Retrieves and structures web data |

### Execution and model routing

| Project | Purpose |
| --- | --- |
| [Magpie](https://github.com/yetone/magpie) | Connects model providers |
| [Orca](https://github.com/stablyai/orca) | Manages isolated execution environments |
| [llama.cpp](https://github.com/ggml-org/llama.cpp) | Runs language models locally |
| NVIDIA API | Provides a pool of external executors |
| OpenRouter | Connects additional providers and models |

### Verification

| Project | Purpose |
| --- | --- |
| [Unlazy](https://github.com/Leonxlnx/unlazy) | Breaks down work, checks completeness, and prevents premature completion |
| Completion Gate | Supports independent acceptance and verifies evidence of completion |

Integration depth varies by component. The feature matrix, test results, and limitations are documented in `FUNCTIONAL_INTEGRATION_RU.md`.

## Installation

### Requirements

- Windows
- Codex
- Python 3.11+
- Git for repositories and isolated worktrees
- Node.js 16+ and OpenSSH for NIGHTMARE components

Install additional dependencies for the integrations you intend to use.

### Install

Download and extract the portable archive.

```powershell
.\Install.cmd --dry-run
.\Install.cmd
```

### Usage

Start a new Codex session with the following command and your task.

```text
$antos medium

<task>
```

For long-running tasks, use NIGHTMARE.

```text
$antos nightmare

<task>
```

### Restore

```powershell
.\Install.cmd --restore --dry-run
.\Install.cmd --restore
```

## Development status

ANTOS is in experimental use.

Current work covers these areas.

- Adaptive task routing
- Context management
- Local and distributed execution
- Automatic task resumption
- Independent acceptance
- Experimental evaluation of resource efficiency

The following limitations apply to 6.3.2.

- Testing has covered Windows. macOS and Linux remain untested.
- Context7 documentation retrieval is limited by HTTP 429 responses.
- Live task execution through the NVIDIA API and OpenRouter needs additional testing.
- Magpie and Orca integrations cover selected features of the original projects.
- Quota savings relative to standard Codex have yet to be quantified.

## Documentation

The documentation ships in the portable archive.

- `INSTALL.md` covers installation, updates, and rollback.
- `TESTER_RU.md` describes independent testing.
- `FUNCTIONAL_INTEGRATION_RU.md` documents integration status and test results.

## Research

ANTOS is an experimental platform for studying bio-inspired mechanisms for adaptive orchestration of artificial agents under constrained compute resources.

The project plans to compare execution strategies, adaptive routing, dynamic recruitment, and collective memory mechanisms.

## Issues

[Open an issue on GitHub](https://github.com/engbruns/ANTOS/issues)
