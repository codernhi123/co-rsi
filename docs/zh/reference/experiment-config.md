# 实验配置

[SearchQA 示例配置](../../../examples/searchqa_harness/searchqa.yaml)

用户配置统一通过 `corsi prepare/run/evaluate/doctor --config <path>` 加载，不再使用 `schema_version`，并以 `target.kind`（`agent` 或 `workspace`）声明演化对象；旧版 `extends`、`schema_version: 1/2/3` 及顶层 `agent:` 已移除。

`target.kind: agent` 的规范顶层字段包括 `name`、`target`、`worker`、`scope`、`orchestrator`、`loop`、`evaluation`，按需可选 `transfer`、`broker`、`trace_reference`：

- `target.runtime` — 执行候选的角色配置。
- `target.system_prompt` — Target 指令文本（按 Harness 要求必填或可选）。
- 顶层 `worker` — 负责诊断或编辑调用的后端配置。
- `scope` — 统一作用域边界（`editable`、`readonly`、`no_access`、`modules`）；纯基线评估可省略。
- `evaluation.benchmark` — Benchmark 引用、variant、数据划分与抽样配置。

```yaml
evaluation:
  benchmark:
    use: searchqa
    variant: skillopt-hard-f1
    config:
      source: skillopt2000
      counts: {train: 2, val: 1, test: 1}
      seed: 42
```

本地问答输入使用 `evaluation.benchmark.config.source: local` 和 `splits`。自定义实现用 `module` 和 `name` 替代 `use` 与 `variant`。

## SWE-bench

使用 `evaluation.benchmark.use: swebench` 和固定的官方补丁评分。选择 SWE-bench Lite 时，在 `evaluation.benchmark.config.instances` 声明各切分的实例 ID，`counts` 须与名单相符。选择 `source: swebench_verified_v1` 时，可提供同样的实例名单，也可省略名单，按固定数据版本、`counts` 和 `seed` 生成互不重叠的本地 Train/Val/Test 划分。Verified 官方数据只有 Test split；从中划出的开发集不能用于计算标准榜单成绩。使用自备清单时，选择 `source: local_manifest`，将 `manifest` 与其 `sha256` 放在 `evaluation.benchmark.config`，并声明 `counts` 和 `seed`。清单相对路径从实验配置所在目录解析。[配方与环境](../../../examples/swebench/README.md) · [Verified 说明](../../../examples/swebench/VERIFIED.md)

## 最终 Test

Experiment v3 的 `audit_initial_version` 默认为 `true`。演进配方设为 `false` 时，若最终选中初始快照，`run --audit-final` 结束后会在报告中标记跳过 Test。Train、Validation 和已有评估记录照常保留。选中改进候选时仍执行 Test。

## 本机 Broker 与迁移

`broker.max_calls` 可声明本机模型网关的每题调用上限。运行前会将 Target 和 Worker 的请求额度与该上限核对。

`broker.artifact_stores` 将受信产物目录交给本机 Broker 只读访问。键采用 `CORSI_*_ARTIFACTS` 环境变量名。值可使用 `{dataset_cache: 子目录}` 指定数据缓存下的子目录，或使用 `{target_source: artifacts}` 引用 `target.runtime.source_environment` 下的产物目录。运行记录保存解析后的绝对路径供恢复使用。

冻结迁移通过顶层 `transfer: {from, resources, method?}` 声明，并设置 `loop.max_attempts: 0` 与 `orchestrator.use: evaluation`。

受可信网关管理的 JiuwenSwarm Task 可设 `agent.target.score_on_execution_timeout: true`。确认单题超时执行已经结束并清理后，按评估的重试配置处理。重试用尽仍只有超时结果时，该题按 Benchmark 规则计分，继续评估其他题。历史未知用量继续保留。共享设施故障和无法确认清理的执行沿用原来的中止规则。


## SWE-bench 源码参考

使用 `AHEJiuwenSwarmMutator` 的双轨迹实验可通过 `trace_reference.source: {checkout_env: CORSI_DSH_REFERENCE_CHECKOUT}`，为 JiuwenSwarm Worker 准备与 DSH Train 轨迹版本一致的源码。环境变量可指定包含固定发行提交的本地 Git 仓库绝对路径。在线准备可从上游获取该提交。准备阶段将归档摘要绑定到 Optimize，Worker 通过编辑器的只读文件操作访问参考。该选项可与在线 DSH Target 或 `archive_env` 配合使用。

`jiuwenswarm-source` 与 `default` 编排组合时，可用 `TraceComparisonDiagnose` 和该编辑器执行逐轮 Validation Gate。将 `code` 放在 `scope.editable` 或 `scope.readonly` 中控制候选源码的写权限，`target.components.code` 限定路径。以 `archive_env` 导入 DSH 轨迹时，每轮仍运行当前 JiuwenSwarm 父本的 Train。 [SWE-bench 双轨迹演进](../../../examples/swebench/README.md#逐轮验证的源码能力对照)
