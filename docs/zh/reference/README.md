# 接口参考

按开发者扩展与集成场景查阅公开 API 契约、配置规范与内置目录。公开 API 仅收录稳定扩展 SPI 与 Python 入口，内部辅助函数不列入参考页；所有符号与签名由 `scripts/verify_docs.py --check` 对照源码校验。

## 公开 API 契约

- [算子契约与受管运行时 API](api/operators-and-runtime.md)
- [适配器、评测与模型演进契约 API](api/adapters-and-harnesses.md)
- [沙箱与准入控制 SPI](api/sandbox-and-isolation.md)
- [实验装配、检查点与热修复 Python API](api/experiment-checkpoint-hotfix.md)

## 目录与规范参考

- [命令行](cli.md)
- [实验配置](experiment-config.md)
- [运行报告格式](run-reports.md)
- [模型报价规范](model-pricing.md)
- [内置 Operator](operator-catalog.md)
- [内置编排器与算法目录](orchestrator-catalog.md)
- [三维支持矩阵](support-matrix.md)
- [正式支持清单](supported-components.md)

## 核心公开符号索引

- **算子与运行时**：[SelectOperator](api/operators-and-runtime.md#selectoperator) · [RolloutOperator](api/operators-and-runtime.md#rolloutoperator) · [DiagnoseOperator](api/operators-and-runtime.md#diagnoseoperator) · [OptimizeOperator](api/operators-and-runtime.md#optimizeoperator) · [FilterOperator](api/operators-and-runtime.md#filteroperator) · [GateOperator](api/operators-and-runtime.md#gateoperator) · [CandidateWorkspace](api/operators-and-runtime.md#candidateworkspace) · [HistoryQuery](api/operators-and-runtime.md#historyquery) · [TrainProbe](api/operators-and-runtime.md#trainprobe) · [OrchestrationRuntime](api/operators-and-runtime.md#orchestrationruntime)
- **适配器、评测与模型演进**：[Harness](api/adapters-and-harnesses.md#harness) · [EvalReport](api/adapters-and-harnesses.md#evalreport) · [EvaluationConditions](api/adapters-and-harnesses.md#evaluationconditions) · [ExecutionArtifactManifest](api/adapters-and-harnesses.md#executionartifactmanifest) · [TrainerPort](api/adapters-and-harnesses.md#trainerport) · [ModelCatalogReadPort](api/adapters-and-harnesses.md#modelcatalogreadport) · [ModelRef](api/adapters-and-harnesses.md#modelref)
- **沙箱与准入**：[SandboxBackend](api/sandbox-and-isolation.md#sandboxbackend) · [SandboxSpec](api/sandbox-and-isolation.md#sandboxspec) · [AdmissionController](api/sandbox-and-isolation.md#admissioncontroller) · [PlacementTicket](api/sandbox-and-isolation.md#placementticket) · [register_admission](api/sandbox-and-isolation.md#register_admission) · [managed_sandbox_session](api/sandbox-and-isolation.md#managed_sandbox_session) · [run_sandbox_stage_a](api/sandbox-and-isolation.md#run_sandbox_stage_a)
- **实验、检查点与热修复**：[plan_experiment](api/experiment-checkpoint-hotfix.md#plan_experiment) · [prepare_experiment](api/experiment-checkpoint-hotfix.md#prepare_experiment) · [preview](api/experiment-checkpoint-hotfix.md#preview) · [create](api/experiment-checkpoint-hotfix.md#create) · [BaseCheckpoint](api/experiment-checkpoint-hotfix.md#basecheckpoint) · [submit](api/experiment-checkpoint-hotfix.md#submit) · [ScopeGuard](api/experiment-checkpoint-hotfix.md#scopeguard) · [ScopeViolation](api/experiment-checkpoint-hotfix.md#scopeviolation)
