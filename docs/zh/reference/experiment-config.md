# 实验配置

[SearchQA 示例配置](../../../examples/searchqa/recipe.yaml)

用户配置统一通过 `corsi prepare/run/evaluate/doctor --config <path>` 加载，不再使用 `schema_version`，并以 `target.kind`（`agent` 或 `workspace`）声明演化对象；旧版 `extends`、`schema_version: 1/2/3` 及顶层 `agent:` 已移除。

规范顶层字段（见 `corsi/application/experiment.py` 的 `TOP_LEVEL_KEYS`）包括：`name`、`target`、`worker`、`scope`、`orchestrator`、`loop`、`evaluation`、`broker`、`sandbox`、`trace_reference`、`audit_initial_version`。

## `target.kind: agent` 与 `target.kind: workspace`

- **`target.kind: agent`**：演化 Agent Harness。`target` 下支持 `kind`、`backend`、`environment`、`resources`、`components`、`system_prompt`、`runtime`；顶层 `worker` 配置诊断/编辑后端；`scope` 限定 `editable`、`readonly`、`no_access` 与 `modules`（纯基线评估可省略）。
- **`target.kind: workspace`**：演化通用工作区或模型配方（直接 Recipe）。通过 `target.source`、`include`/`exclude` 和 `target.adapter`（`module`/`name`/`config`）绑定执行目标，按需声明顶层 `trainer`（例如 `JevDecisionTrainerAdapter`）。模型演进示例见 [jev_4b_model_rsi.yaml](../../../examples/jev_model_rsi/jev_4b_model_rsi.yaml)。

`evaluation.benchmark` 配置 Benchmark 引用、variant、数据划分与抽样参数：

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

本地问答输入使用 `evaluation.benchmark.config.source: local` 和 `splits`（`use` 指定 `searchqa`、`musique`、`hotpotqa`、`nq` 或 `triviaqa`）。自定义实现用 `module` 和 `name` 替代 `use` 与 `variant`。

## SWE-bench

使用 `evaluation.benchmark.use: swebench` 和固定的官方补丁评分。选择 SWE-bench Lite 时，在 `evaluation.benchmark.config.instances` 声明各切分的实例 ID，`counts` 须与名单相符。选择 `source: swebench_verified_v1` 时，可提供同样的实例名单，也可省略名单，按固定数据版本、`counts` 和 `seed` 生成互不重叠的本地 Train/Val/Test 划分。Verified 官方数据只有 Test split；从中划出的开发集不能用于计算标准榜单成绩。使用自备清单时，选择 `source: local_manifest`，将 `manifest` 与其 `sha256` 放在 `evaluation.benchmark.config`，并声明 `counts` 和 `seed`。清单相对路径从实验配置所在目录解析。[配方与环境](../../../examples/swebench/README.md) · [Verified 说明](../../../examples/swebench/VERIFIED.md)

## 最终 Test（`audit_initial_version`）

顶层 `audit_initial_version` 默认为 `true`。演进配方设为 `false` 时，若最终选中初始快照，`run --audit-final` 结束后会在报告中标记跳过 Test。Train、Validation 和已有评估记录照常保留。选中改进候选时仍执行 Test。

## `loop.scheduling` 三层调度配置

内核调度统一使用 `loop.scheduling`（原 `loop.concurrency` 已废除），支持三层渐进式配置：

- **第 1 层（零配置）**：留空 `{}`，由宿主机/cgroup CPU 与内存安全推导并发槽位与 AIMD 模型池。
- **第 2 层（单旋钮）**：设置 `parallelism`（正整数）、`profile`（`conservative` / `balanced` / `aggressive`）与可选 `devices` 列表。
- **第 3 层（专家覆写）**：设置 `quotas.{search,model,compute,exclusive}`、`clock_budget.{wall_timeout_sec,working_timeout_sec,acquire_timeout_sec,teardown_timeout_sec}` 及 `max_staleness`。

```yaml
loop:
  max_attempts: 4
  run_seed: 42
  scheduling:
    parallelism: 4
    profile: balanced
    clock_budget:
      wall_timeout_sec: 1800
      working_timeout_sec: 600
      acquire_timeout_sec: 120
      teardown_timeout_sec: 30
```

`quotas.search` 支持 `frontier`；`quotas.model` 支持 `worker_limit`、`target_limit`、`aimd_enabled`、`base_backoff_sec`、`max_backoff_sec`；`quotas.compute` 支持 `slots`、`cpu_cores`、`memory_mb`；`quotas.exclusive` 支持 `devices`。

## `sandbox` 声明式沙箱配置

顶层 `sandbox:` 由 `corsi/application/sandbox_environment.py` 校验，允许以下键：

| 键 | 含义与取值 |
| --- | --- |
| `backend` | 后端名或插件引用，默认 `os_light`（内置 `os_light`、`docker`、`remote_broker`） |
| `runtime` | 隔离运行时提示：`os_light`、`runc`、`runsc`、`microvm` |
| `isolation_level` | 显式要求隔离等级：`os_light`、`runc`、`runsc`、`microvm`（缺失时 fail-closed） |
| `network` | 网络模式：`no-network` 或 `egress-gateway`（默认） |
| `image_policy` | 镜像策略：`standard`（默认）或 `audited` |
| `allow_loopback_model` | 是否允许 Egress Vault 访问宿主机回环模型端点（默认 `false`） |
| `dev_mount_source` | 是否以只读 bind mount 挂载源码目录到 `/project`（默认 `false`） |
| `options` | 传递给后端工厂的额外选项映射 |
| `vault_bind_host` / `vault_advertised_endpoint` | 自定义 `EgressVaultServer` 监听地址与容器内可访问 URL |
| `admission` / `admission_options` | 准入控制 SPI 名称（默认 `local`）及其构造选项 |

配置与排障示例见[沙箱与隔离配置指南](../how-to/configure/sandbox.md)。

## 本机 Broker 与冻结迁移

`broker.max_calls` 可声明本机模型网关的每题调用上限。运行前会将 Target 和 Worker 的请求额度与该上限核对。

`broker.artifact_stores` 将受信产物目录交给本机 Broker 只读访问。键采用 `CORSI_*_ARTIFACTS` 环境变量名。值可使用 `{dataset_cache: 子目录}` 指定数据缓存下的子目录，或使用 `{target_source: artifacts}` 引用 `target.runtime.source_environment` 下的产物目录。运行记录保存解析后的绝对路径供恢复使用。

冻结迁移通过 CLI `corsi prepare/evaluate --from-run <source-dir> --resources <cats>` 触发，并设置 `loop.max_attempts: 0` 与 `orchestrator.use: evaluation`。

受可信网关管理的 JiuwenSwarm Task 可设 `target.runtime.score_on_execution_timeout: true`。确认单题超时执行已经结束并清理后，按评估的重试配置处理。重试用尽仍只有超时结果时，该题按 Benchmark 规则计分，继续评估其他题。历史未知用量继续保留。共享设施故障和无法确认清理的执行沿用原来的中止规则。

## SWE-bench 源码参考

使用 `AHEJiuwenSwarmMutator` 的双轨迹实验可通过 `trace_reference.source: {checkout_env: CORSI_DSH_REFERENCE_CHECKOUT}`，为 JiuwenSwarm Worker 准备与 DSH Train 轨迹版本一致的源码。环境变量可指定包含固定发行提交的本地 Git 仓库绝对路径。在线准备可从上游获取该提交。准备阶段将归档摘要绑定到 Optimize，Worker 通过编辑器的只读文件操作访问参考。该选项可与在线 DSH Target 或 `archive_env` 配合使用。

`jiuwenswarm-source` 与 `default` 编排组合时，可用 `TraceComparisonDiagnose` 和该编辑器执行逐轮 Validation Gate。将 `code` 放在 `scope.editable` 或 `scope.readonly` 中控制候选源码的写权限，`target.components.code` 限定路径。以 `archive_env` 导入 DSH 轨迹时，每轮仍运行当前 JiuwenSwarm 父本的 Train。[SWE-bench 双轨迹演进](../../../examples/swebench/README.md#逐轮验证的源码能力对照)

## 自监督与三模式混合奖励预设（`reward`）

直接工作区配方（`target.kind: workspace`）支持可选顶层 `reward:` 配置块（`mode: official | self | hybrid`，及可选 `manifest`、`model`、`mechanism_check_ids`、`lessons_log_path`、`max_official_regressions`、`include_coverage_gap`、`quality_weight`、`max_quality_regression`、`native_metric`）。组件校验前，`corsi.orchestration.reward.expand_reward` 会将内层原生二值 Benchmark 自动展开为仅官方（`official`）、纯自监督（`configured`）或混合（`hybrid`）评测，并绑定配套的 `hybrid_coplay_diagnose` 与 `hybrid_coplay_gate`。详见[配置判卷先验自奖励与三模式混合评分](../how-to/configure/hybrid-reward.md)。
