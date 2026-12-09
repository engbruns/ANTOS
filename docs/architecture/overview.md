# ANTOS 6.3.3 architecture

The registered-task controller is [tools/antos.py](../../tools/antos.py). `submit` loads a dependency graph. `submit-text` creates a small graph from explicit file targets, a deterministic replacement or an exact result. `antos_core.validate_job` validates dependencies, route descriptors, permitted write paths, group labels and budgets before SQLite registration. `scout` reports planned choices and optionally asks [Graphify](../../tools/antos_graphify.py) for tracked-code impact.

The installation layout mirrors the engine's runtime expectations. `install.py` installs the agent profiles under [agents/](../../agents/), [skills/](../../skills/) and executable modules under [tools/](../../tools/). Tests remain beside the runtime modules. The current engineering documentation lives in [docs/](..). The root Russian reference files are also original portable inputs.

```mermaid
flowchart LR
    A["Task type, complexity, evidence and budget"] --> B{"Deterministic operation?"}
    B -->|"Yes"| C["Local tool"]
    B -->|"No"| D["Eligible ANTOS role and explicit model / effort"]
    D --> E["Codex CLI or saved App Server stage"]
    E --> F["Requested, configured and reported metadata"]
    C --> G["Verification and checkpoint"]
    F --> G
    G --> H["CODEX_HOME/antos/state"]
    I["Installer migration"] -->|"Quiesce, snapshot and archive"| H
```

Native desktop delegation uses the named profiles or explicit model and effort options exposed by the host. The runtime directory can be inspected independently of the previous installation. For an optional Headroom environment set `ANTOS_HEADROOM_PYTHON` to its interpreter path. [Routing tests and limits](../reports/routing-p0.md)

## Runtime lifecycle

1. `antos_core.submit` registers the graph, mutable task state and the initial journal. NIGHTMARE adds the frozen requirement registry, source mapping and alarm before dispatch.
2. `antos_graph.ordered` ranks critical tasks and the longest dependent chains. `antos_graph.mobilize` controls whether to fill more slots. Write-scope collisions and dependency readiness constrain parallelism.
3. `antos.tick` and `priority` filter and rank available routes, reserve quota where necessary, dispatch, and classify faults. When a safe alternate exists, a later attempt can use it. Results accepted by the verifier are committed to the task state and passed to dependent stages. External research data are labelled untrusted.
4. `antos_core.reinforce` records verified outcomes. `antos_registry.observe` can suspend repeatedly failing routes. Wait states use quota metadata rather than a busy loop. The same SQLite state supports status inspection, interruption recovery and terminal reporting.
5. NIGHTMARE adds independently signed acceptance before marking the registered job complete. Other modes can also use an acceptance registry.

### Decomposition and recruitment

`antos_graph.split_ready` implements automatic decomposition for an opted-in deterministic sum of at least 8192 integers. It creates at most four leaves, rewires the original task to their verified results, and records the graph revision. General tasks need an explicit dependency graph or chat-level planning. Group names represent functions such as implementation, verification and documentation. They act as routing and evidence categories.

When a job supplies mobilization signals, `mobilize` computes `(3 × budget_gain + 2 × time_gain + 2 × quality_gain − 2 × coordination_cost) / 9 − 0.25 × uncertainty`. Additional slots require a score above 0.08, or 0.03 after recent parallelism. The defaults and caps apply when signals are absent. These values are policy parameters and carry no experimental performance guarantee.

## Routing and budgets

[antos_models.py](../../tools/antos_models.py) maps Luna, Sol and Astra to [agent definitions](../../agents/). Expensive model routes require explicit scope justification, including in NIGHTMARE. The controller evaluates declared alternatives. `antos.py:priority` accounts for route class, the cost of retry, observed verified outcomes and resource estimates. It gives deterministic operations priority. `operations.dispatch` and `antos_native` pass the selected model and effort to the available Codex interfaces.

| Mode | Controller window ceiling | Selected Codex constraints |
| --- | ---: | --- |
| LOW | 8 percentage points | No Astra or Sol High. One declared Sol xhigh route can follow a failed Sol Medium on the same subtask if escalation has a reason. |
| MEDIUM | 50 percentage points | At most one qualifying Astra Low consultation. Sol High/xhigh requires a reason. |
| HIGH | 100 percentage points | At most two qualifying Astra consultations. Budget and scope limits still apply. |
| NIGHTMARE | Up to the provider window | Explicit model/effort is supported. `until_complete` is the default horizon, subject to user approvals and provider limits. |

The table describes per-job limits on the five-hour scale. `antos_core.gate` also reads the current shared account usage, the distinct weekly scale, reserves, deadlines, and per-job caps. Non-NIGHTMARE jobs default to one window. Model stages require usable metadata and conservative estimates. Observed account deltas, tokens and provider prices have different meanings. Concurrent account changes cannot safely be assigned to a task. Local deterministic stages need no provider inference or account quota.

## Adaptation and memory

`antos_core.reputation` uses a 14-day half-life for observations from the last 90 days, at least three outcomes and total weight of at least one. Its smoothed mean is `(1 + weighted reward) / (2 + total weight)`. Verification, elapsed time, token and cost observations influence the reinforcement recorded by `antos_core.reinforce`. `quota_estimate` uses a supplied estimate or at least five eligible recent observations from a comparable cohort. The routing statistics are scoped to the chosen SQLite database and profile.

Verified task outputs and the controller journal provide shared state for registered tasks. Independent users do not share memory automatically. [antos_diagnostics.py](../../tools/antos_diagnostics.py) and [runtime.py](../../tools/runtime.py) implement bounded project context retrieval through a separate SQLite store. [context_tools.py](../../tools/context_tools.py) and the [context skill](../../skills/context-optimizer/SKILL.md) support bounded local extraction.

## NIGHTMARE and Completion Gate

- [antos_alarm.py](../../tools/antos_alarm.py) records a generation and a scheduled quota recheck. It compares state after reading quota to avoid racing re-registrations. [antos_native.py](../../tools/antos_native.py) checks the saved session, worktree, permissions and prior turn when a job uses the App Server backend.
- In CLI use `--auto-resume` only with approval for an independent controller. In Desktop register the controller checkpoint without `--auto-resume` and schedule one app message in the same chat. The [installed skill](../../skills/antos/SKILL.md) describes the procedure. Desktop delivery and the SQLite alarm are distinct.
- [antos_gate.py](../../tools/antos_gate.py) binds requirements and scope to a pinned Ed25519 key. It requires current artifacts and evidence, checks their source hashes and independent review signature, and runs the pinned [Unlazy checker](../../tools/antos_unlazy.py) across the generated obligations. CLI completion closes the controller alarm in the same transaction as job completion.
- The verifier recognises numbered source sections. Review the coverage of nested clauses manually. The upstream replay verifies the tree against trusted verdicts. Original domain checks must be run and captured as evidence. Trust assumes the executor cannot replace the controller database, signing key or verifier.

See the [independent implementation audit](../reports/implementation-audit.md) for tested paths, limits and defects. The [original architecture notes](../../ARCHITECTURE.md) record earlier stages of the design.
