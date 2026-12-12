# Task–space–route: experimental computational adaptation

The starting point is Bruns and Lomakin, *Biologically Inspired Control and State Switching in Collective Robotics: A Critical Review*, Biomimetics (2026), §2.1, §4.3. TSR in that paper is an untested engineering hypothesis for repeated ground missions. The ANTOS transfer is a separate hypothesis; a software benchmark cannot establish the robotic effect.

## State ownership

| Process | Owned state | ANTOS implementation |
| --- | --- | --- |
| T | Task state and admissible actions | Existing durable dependency graph, task statuses, admission and ready-work selection |
| S | Continuing duty and release conditions | Time-limited logical project-scope leases, not a live model or exclusive file lock |
| N | Route memory and estimated quality | Bounded, project/profile-isolated recipes of verified task-to-route sequences, with recency and reward |

The experimental controller is enabled explicitly in a job JSON using the `tsr` configuration documented in [ANTOS.md](../../ANTOS.md). It never creates work beyond the registered graph. Scope can be explicit or derived from unambiguous declared paths; available Graphify neighborhood hints participate in the structural recipe signature. Versioned contracts must be identified by the operator's revision string. Changing a contract without changing the graph requires a revision change. No recipe grants permissions, skips dependencies or replaces acceptance.

## Edges and ablations

| Edge | Named optional read | Decision changed | When masked |
| --- | --- | --- | --- |
| T_S | Remaining scoped work state | Early release of duty | Finite lease and terminal events remain |
| S_N | Active duty and horizon | Retention in fixed-size cache | Ordinary recency-based retention remains |
| N_T | Verified recipe quality and route sequence | Ready-task order and bounded route preference | Ordinary graph order and route ranking remain, with logical scope preference |

The current transfer implements *soft* reversible specialization, not hard task exclusion, and does not retain model sessions or learned hidden state. Route sequences are observed verified stage-to-route choices, not automatic command replay. The existing independent Completion Gate still governs completion. N learns only from accepted completed jobs and penalizes matching verification failures in blocked runs. Insufficient evidence, stale entries and unavailable routes must not trigger unsupported reuse.

## Experiment

Use the same registered graphs, model family/effort constraints, permissions, cache capacity, deadline and quota envelopes; reset or seed independent databases identically for each variant. Keep all ordinary graph, safety, completion and failure signals. Mask all three reads for the modular baseline, then each combination (2^3). Run decision replays separately from closed-loop performance comparisons. Keep a second pinned-model/guidance baseline to separate model-version and scaffolding effects.

Scenarios:
- Repeated maintenance in a stable project scope (context acquisition and replanning cost).
- Demand shift across scopes before a lease expires (uncovered work, release latency and throughput).
- Cache pressure with a persistent duty (recipe reacquisition, missed deadlines).
- Failure of a previously successful route; stale graph/revision; rapid changes of demand (recovery cost, harmful commitment).

Measure externally verified acceptance, skipped/unattempted obligations, retries, switching and retention events, model tokens and exclusive account quota deltas, wall time, monetary cost, and overhead. Keep model version and reasoning effort in the ledger. Treat each independent mission as the experimental unit; do not treat individual calls as independent samples. Report failed and blocked runs, uncertainty and counterexamples. Fixed-cost/version baselines and resource-matched comparisons are required before claiming efficiency or synergy.

The current tests establish software behavior using deterministic fixtures only. They do not measure quota savings or establish TSR performance. No Freehand dependency is included: the independent adaptive-guidance policy is inspired by the general principle of minimizing unnecessary control of strong models, with identical permission and acceptance boundaries.
