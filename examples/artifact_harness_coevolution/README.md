# Artifact × Harness 轻量协同演进参考案例

本案例是一个**零第三方依赖、纯 Python 标准库**的最小参考样例，用来演示如何仅靠 Co-RSI 内置算子配置 **Artifact（目标源码）与 Harness（指导手册）交替协同演进**，供后续接入真实业务工程时直接参照改写。

## 任务与目录

初始工作区位于 `seed/`，包含一个刻意保留典型内存与 CPU 瓶颈的日志批量聚合函数 `summarize_logs(lines)`：

- `seed/src/pipeline.py`：待优化的 Artifact 源码（`stage_artifact` 可写，`stage_harness` 只读）
- `seed/agent_harness/playbook.md`：待演进的 Harness 优化手册（`stage_harness` 可写，`stage_artifact` 只读）
- `seed/context/task.json` 与 `seed/context/KNOWLEDGE.md`：固定任务定义与接口契约（双阶段只读）
- `src/evaluator.py`：纯标准库 `PipelineTarget` 与 `PipelineBenchmark`，在隔离子进程中运行 `summarize_logs`，统计 `correctness`、`peak_kb`（`tracemalloc` 峰值内存）、`elapsed_ms` 与综合 `score`

## 流程与内置算子分工

主配方 `coevolution.yaml` 使用 `orchestrator.use: composite` 交替执行两个阶段（共 2 个外轮）：

1. **`stage_artifact`（`phase: artifact`）**
   - `scope.editable: ["src/**"]`，仅允许修改目标源码；`agent_harness/**` 与 `context/**` 以只读上下文提供。
   - 使用 `artifact_diagnoser` → `artifact_patch` → `resource_guard` → `simple_hillclimb_gate`（严格提升才晋升）。
2. **`stage_harness`（`phase: harness`，`handoff_policy: latest_promoted`）**
   - `scope.editable: ["agent_harness/**"]`，仅允许提炼优化方法论与避坑清单，不能改业务源码。
   - 使用 `harness_policy_guard` 约束文件大小、非空、章节结构和禁止绕过校验的策略词。
   - 使用 `noise_tolerant_gate`（`relative_tolerance: 0.05`，`non_regression_metrics: {correctness: maximize}`）容忍不改源码时的微小计时波动，同时硬拦正确性退化。
   - 借助 `handoff_policy: latest_promoted` 将本轮晋升的 `agent_harness/playbook.md` 交接给下一轮 `stage_artifact`。

若希望在 `stage_artifact` 中接入多轮 Coding Agent（如 Codex / Claude / Pi / JiuwenSwarm），可参考 `variants/agentic.yaml`，其中示范了 `artifact_agent` 的只读指导注入（`harness_globs`、`max_harness_bytes`）与运行时缓存过滤（`ignore_untracked_runtime_paths: true`）。

## 运行方式

配置模型接口环境变量后（例如 `CORSI_MODEL_API_KEY`，并在 YAML 中填入实际 `api_base` 与 `model`），可直接检查、准备并运行：

```bash
uv run corsi doctor --config examples/artifact_harness_coevolution/coevolution.yaml
uv run corsi prepare --config examples/artifact_harness_coevolution/coevolution.yaml --run-dir runs/coevolution
uv run corsi run --config examples/artifact_harness_coevolution/coevolution.yaml --run-dir runs/coevolution
```

离线端到端验收测试（无需真实 LLM API Key）：

```bash
uv run pytest tests/unit_tests/examples/artifact_harness_coevolution/ tests/system_tests/examples/artifact_harness_coevolution/
```

## 产物与成功判据

- 运行归档默认保存在 `--run-dir` 指定目录下（含快照历史、各阶段评估摘要与最终选中版本）。
- 成功判据：`correctness == 1.0` 且 `score` 相对初始快照提升；各阶段严格遵守各自的 `scope.editable` 隔离边界；`stage_harness` 晋升后的手册会被下一轮 `stage_artifact` 读取。
