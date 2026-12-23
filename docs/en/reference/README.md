# Reference

Look up public extension APIs, configuration schemas, and built-in registries by task. The API reference covers public SPIs and stable Python entry points only (internal helpers are excluded); symbols and signatures are verified against live source by `scripts/verify_docs.py --check`.

## Public API contracts

- [Operators and managed runtime API](api/operators-and-runtime.md)
- [Adapters, evaluation, and model RSI contracts API](api/adapters-and-harnesses.md)
- [Sandbox and admission control SPI](api/sandbox-and-isolation.md)
- [Experiment, checkpoint, and hotfix Python API](api/experiment-checkpoint-hotfix.md)

## Catalogs and schemas

- [CLI](cli.md)
- [Experiment configuration](experiment-config.md)
- [Run reports](run-reports.md)
- [Model pricing specification](model-pricing.md)
- [Built-in operators](operator-catalog.md)
- [Built-in orchestrators and algorithms](orchestrator-catalog.md)
- [Support matrix](support-matrix.md)
- [Supported components](supported-components.md)

## Key public symbols

- **Operators and runtime**: [SelectOperator](api/operators-and-runtime.md#selectoperator) · [RolloutOperator](api/operators-and-runtime.md#rolloutoperator) · [DiagnoseOperator](api/operators-and-runtime.md#diagnoseoperator) · [OptimizeOperator](api/operators-and-runtime.md#optimizeoperator) · [FilterOperator](api/operators-and-runtime.md#filteroperator) · [GateOperator](api/operators-and-runtime.md#gateoperator) · [CandidateWorkspace](api/operators-and-runtime.md#candidateworkspace) · [HistoryQuery](api/operators-and-runtime.md#historyquery) · [TrainProbe](api/operators-and-runtime.md#trainprobe) · [OrchestrationRuntime](api/operators-and-runtime.md#orchestrationruntime)
- **Adapters, evaluation, and model RSI**: [Harness](api/adapters-and-harnesses.md#harness) · [EvalReport](api/adapters-and-harnesses.md#evalreport) · [EvaluationConditions](api/adapters-and-harnesses.md#evaluationconditions) · [ExecutionArtifactManifest](api/adapters-and-harnesses.md#executionartifactmanifest) · [TrainerPort](api/adapters-and-harnesses.md#trainerport) · [ModelCatalogReadPort](api/adapters-and-harnesses.md#modelcatalogreadport) · [ModelRef](api/adapters-and-harnesses.md#modelref)
- **Sandbox and admission**: [SandboxBackend](api/sandbox-and-isolation.md#sandboxbackend) · [SandboxSpec](api/sandbox-and-isolation.md#sandboxspec) · [AdmissionController](api/sandbox-and-isolation.md#admissioncontroller) · [PlacementTicket](api/sandbox-and-isolation.md#placementticket) · [register_admission](api/sandbox-and-isolation.md#register_admission) · [managed_sandbox_session](api/sandbox-and-isolation.md#managed_sandbox_session) · [run_sandbox_stage_a](api/sandbox-and-isolation.md#run_sandbox_stage_a)
- **Experiment, checkpoint, and hotfix**: [plan_experiment](api/experiment-checkpoint-hotfix.md#plan_experiment) · [prepare_experiment](api/experiment-checkpoint-hotfix.md#prepare_experiment) · [preview](api/experiment-checkpoint-hotfix.md#preview) · [create](api/experiment-checkpoint-hotfix.md#create) · [BaseCheckpoint](api/experiment-checkpoint-hotfix.md#basecheckpoint) · [submit](api/experiment-checkpoint-hotfix.md#submit) · [ScopeGuard](api/experiment-checkpoint-hotfix.md#scopeguard) · [ScopeViolation](api/experiment-checkpoint-hotfix.md#scopeviolation)
