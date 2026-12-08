# Research programme

ANTOS uses ant-colony organisation as an engineering analogy. Its state variables and records represent scheduling, evidence and resources. They are abstractions for computational experiments.

| Biological principle | ANTOS implementation | Measurable variable |
| --- | --- | --- |
| Division of labour and functional groups | Model roles, task group labels and declared constraints | Role assignment and quality by group |
| Threshold recruitment | Weighted expected gains, coordination cost and uncertainty with hysteresis | Active slots and transitions per work unit |
| Stigmergy and collective memory | Publishing verified results to dependencies and writing outcomes to SQLite | Dependency reuse, repeat effort and state recovery |
| Reinforcement and evaporation | Verified reward and exponential time decay in `antos_core.reputation` | Route rank, prior sample count and effective observation weight |
| State switching | Quota waits, retries, failures and gate-controlled completion | Time per state, restart latency and unnecessary retries |

## Testable hypotheses

1. A scheduler using decayed experience will reduce expensive retries while maintaining acceptance quality on repeated task families.
2. Hysteresis and conflict-aware recruitment will reduce elapsed time for independently parallel stages with a tolerable increase in coordination cost.
3. Scoped shared artifacts will improve recovery completeness after interruption and reduce repeated work.

## Comparative method

Prepare a versioned suite of code changes, documentation tasks and deterministic pipelines with pre-registered oracles. Use the same initial tree, access limits and acceptance criteria for every run. Compare a fixed Sol route and fixed concurrency against the full controller and isolated ablations. Use controller feature flags for supported switching, recruitment and memory ablations. Record the exact model identifiers and declared effort, provider and tool versions, cache state and account-window timing. Separate warm and cold memory conditions and randomise the order of paired trials.

Collect pass rates, accepted output quality, number of retries and model calls, uncached and output tokens, elapsed time, paid cost and externally measured account usage. Account deltas need isolated samples and should be reported in their own units. Retain failure modes and publish uncertainty intervals across task families. Publish synthetic fixture data, commands and oracle definitions with the study.

Earlier probes and offline regressions establish selected mechanisms. Evidence for systematic efficiency or scientific novelty needs a controlled comparison. Automatic decomposition is currently restricted to a deterministic sum. Generation quality, quota resets and rates can vary by provider and environment. [Implementation audit](../reports/implementation-audit.md)
