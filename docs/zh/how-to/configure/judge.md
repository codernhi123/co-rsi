# 配置声明式裁判与混合评测

本指南说明如何在没有标准答案（或需要将原生代码评分与附加质量检查结合）的任务中，配置 `ConfiguredBenchmark`、`HybridBenchmark` 与声明式 Gate，并通过离线复评核验结果。

## 适用场景与前置条件

- **适用**：文档、报告、PPT、多产物等开放式任务验收，或在 HumanEval+ 等原生评分上叠加规则/LLM/VLM 必过检查。
- **不适用**：原生客观指标已完全覆盖验收要求的任务（如标准 SWE-bench）继续直接使用原 Benchmark。
- **前置条件**：准备好可运行的 Target/Worker 配置、任务要求原文；若使用 LLM/VLM 检查或 PPT/PDF/表格渲染，需准备模型凭据环境变量与预构建的本地 `renderer_image`（如 `corsi-artifact-pilots:local`）。

## 操作步骤

### 1. 准备任务检查清单（`tasks.json`）

清单每项包含 `plan`、`split`、`evidence` 与 `references`（完整样例见 `examples/configured_judge/tasks.json`）：

- `plan`：`task_id`、原始 `requirements` 与 `checks`（每项声明来源原文、方法、证据 ID、`required`、`weight`、`params` 与 `feedback`）。
- `evidence`：`id`、`source`（`answer` / `artifact` / `reference`）、`name`、`format`、`selector`、`public`。`artifact` 的 `name` 必须对应执行阶段发布的 `result_artifacts`。
- `references`：参考名到 `{text, public}` 的映射；私有参考仅冻结在私有准备产物中，不进入任务输入。
- `split`：`train` / `val` / `test`。仅 `train` 输出按权限投影的逐项公开反馈。

支持 `equals`、`number_close`、`contains`、`llm`、`vlm` 与只读多步 `agent` 检查；证据格式覆盖文本、JSON 路径、CSV 行区间、DOCX、PDF 页文本/版面、XLSX 单元格与重算数值（`xlsx_recalculated_number`）及 PPTX 页图/表格/图表（`pptx_page`、`pptx_table`、`pptx_chart`）。

推荐使用草稿审阅流生成并冻结清单：

```sh
PYTHONPATH=src:. .venv/bin/python -m corsi.adapters.benchmark.common.judge.planning draft --input tasks.json --output draft.json
PYTHONPATH=src:. .venv/bin/python -m corsi.adapters.benchmark.common.judge.planning confirm --input draft.json --output confirmed.json --reviewer '<复核者>' --digest '<draft.digest>'
```

### 2. 在 Recipe 中绑定 `ConfiguredBenchmark` 与 Gate

将以下片段合入现有实验配置的 `evaluation` 与 `orchestrator`（完整字段见 `examples/configured_judge/README.md`）：

```yaml
evaluation:
  benchmark:
    module: corsi.adapters.benchmark.configured.benchmark
    name: ConfiguredBenchmark
    config:
      manifest: confirmed.json
      model:
        name: <实际模型名>
        base_url_env: CORSI_JUDGE_BASE_URL
        api_key_env: CORSI_JUDGE_API_KEY
  primary_metric: quality_lower_bound
orchestrator:
  operators:
    gate:
      use: task_function_gate
      config:
        function:
          module: corsi.adapters.benchmark.common.judge.policy
          name: admit
```

纯规则任务将 `model: null`，不会调用模型并返回零调用计量回执。模型高分不能抵消任何 `required: true` 检查项失败。

### 3. 组合原生评分与附加检查（`HybridBenchmark`）

当需要保留代码测试等原生主指标并附加质量检查时，使用 `HybridBenchmark`：

```yaml
evaluation:
  benchmark:
    module: corsi.adapters.benchmark.hybrid.benchmark
    name: HybridBenchmark
    config:
      native:
        module: corsi.adapters.benchmark.humanevalplus.benchmark
        name: HumanEvalPlus
        config:
          dataset: frozen-data.jsonl
          task_ids: [HumanEval/0]
          image: corsi-evalplus:0.3.1
      checks:
        manifest: checks.json
      native_requirements:
        correct: 1
  primary_metric: native.correct
```

如需正式正反双向文本或多产物盲评，可在 `evaluation.pairwise` 配置 `corsi.adapters.benchmark.configured.pairwise.ConfiguredPairwiseEvaluator`（支持 `paths` 或 `sources`）。

### 4. 容器产物离线复评

两阶段容器任务产出的 `ArtifactManifest` 支持通过 `regrade_from_manifest` 在隔离 Stage B 沙箱无重跑复评（记录 `agent_execution=None` 并绑定 `source_execution_id`）。调用前自动核验源执行已完成、`task_id` 匹配、必填产物齐全及磁盘 SHA-256 摘要一致；缺少运行态现场时抛出 `RegradeError` 拒绝复评。

## 验证成功

执行 `corsi report --output <run-dir> --format json` 并核对关键指标（不要仅凭 `quality_lower_bound` 判晋升）：

| 指标 | 含义与判定要点 |
| --- | --- |
| `quality_lower_bound` | 固定权重分母下的已确认质量下界；未知或错误项不计入得分 |
| `coverage` | 获得确定判断的检查项比例（`pptx_page` 仅覆盖被引用页） |
| `judgment_ready` | 全部检查项均已获得确定判断 |
| `required_pass` | 所有必过检查项均通过；失败项不可被高分或 Pairwise 胜出抵消 |

## 相关参考

- [配置型裁判完整案例](../../../../examples/configured_judge/README.md)
- [评估、版本比较、复评边界与双轨计量](../../explanation/evaluation-and-comparison.md)
- [模型报价规范](../../reference/model-pricing.md)
