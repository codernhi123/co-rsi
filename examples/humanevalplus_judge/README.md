# HumanEval+ 代码裁判场景

复用 CO-RSI 的 Benchmark、公共模型裁判和 TaskFunctionGate。原生测试确定功能正确性；模型判断独立保存，用于校准裁判能力，不覆盖原生失败，也不掺入风格或性能要求。

```text
公开函数要求 + 候选完整源码
  ├─ 公共模型裁判 → 结构化判断、反例理由、证据引用（先冻结）
  └─ 私有原始/增强测试 → EvalPlus 内核 → base_pass / plus_pass / correct
                                             ↓
                              同条件指标比较 → Gate → 原有运行时
```

## 接入

这是 Recipe 模块引用接入，尚未新增 Experiment 名称、自动下载或全量任务生成入口。

```yaml
evaluation:
  benchmark:
    module: corsi.adapters.benchmark.humanevalplus.benchmark
    name: HumanEvalPlus
    config:
      dataset: /absolute/path/HumanEvalPlus.jsonl
      task_ids: [HumanEval/0, HumanEval/1, HumanEval/2, HumanEval/3, HumanEval/4]
      image: corsi-evalplus:0.3.1
      split: val
  primary_metric: correct
  grading_timeout: 150
```

把此片段合入现有完整 Recipe。Target 返回完整 Python 源码，不能包含 Markdown 围栏；函数体补全需要调用方先和题面拼接。`examples.humanevalplus_judge.src.target.CodeFilesTarget` 用于裁判验收：读取已冻结快照中的 `HumanEval_0.py` 等源码，不调用模型生成答案。实际代码生成 Harness 可继续通过现有 Target 返回同类 answer。

Gate 通过 `task_function_gate` 引用 `examples.humanevalplus_judge.src.gate:admit`。它要求同条件、完整 Validation 报告，候选所有选中任务正确且总体正确性严格改善；都正确时不晋升，模型偏好不能覆盖测试失败。Gate 只返回 Decision，不直接提交版本。

## 独立模型判断

```python
from corsi.adapters.benchmark.humanevalplus.judge import judge_solution
report = judge_solution(candidate_id, public_prompt, candidate_source,
                        client=configured_client, timeout=180)
```

函数只接收公开题面和候选源码，不接收隐藏测试及参考实现。复用公共 `EvaluationPlan / Evidence / evaluate`；要求指出有效输入反例，不确定与调用失败分别保留 unknown/error。正式正确性仍由原生测试决定。调用方负责归档、用量和权限；只有通过 Benchmark/正式运行入口才具备框架的归档与恢复保证。

## 评估环境与固定条件

采用 EvalPlus 0.3.1 的 `trusted_exec` 与 `untrusted_check`，按官方原始和增强输入分别执行；不是复制测试断言，也不是运行完整生成榜单 CLI。采用原生默认最小单输入时限 1 秒、参考执行时间倍数 4。当前输出每套测试的状态、输入总数和通过数，`correct=base_pass AND plus_pass`，不计算生成模型 pass@k。

需要本机预先准备带 Python、NumPy、EvalPlus 测试内核依赖及 GNU timeout 的镜像；不自动拉镜像。服务器已准备 `corsi-evalplus:0.3.1`，prepare 固定实际 image ID、选题数据私有摘要和 runner 摘要。源码或固定条件改变后创建新运行，不覆盖旧报告。

候选最多 1 MiB。容器限制为 1 CPU、1 GiB 内存、64 PID、256 MiB 临时空间，无网络，根目录只读。OpenBLAS 和 OpenMP 的线程数均设为 1。只读挂载的 `runner.pyz` 只包含判分代码。私有请求通过标准输入传递，不挂载凭据或 Docker socket。

**只使用可信数据集。** 与旧版不同，可信评测进程以容器 UID 0 运行题面和参考实现。HumanEval+ 接受本地 JSONL，准备阶段固定内容摘要，无法用该摘要确认数据来源。请在准备前核实题面和参考实现。评测器启动时检查 `NoNewPrivs` 及 SETUID、SETGID、KILL 三项有效能力，其中 KILL 用于清理跨 UID 的超时进程。

每套测试通过 `spawn` 新建作答进程。执行候选前先清空补充组、降至 UID/GID 65534，校验身份、`NoNewPrivs` 和能力集。仅在初始化期间保留标准错误诊断。EvalPlus 仍在作答进程内比较期望输出，仅用于受控模型输出。

总评分时限须大于 12 秒，预留 12 秒作清理和复查。短预算下按剩余时长缩短容器内超时宽限期。缺镜像、初始化失败、整个任务超时或报告损坏按评测异常处理。原生测试明确报告的候选超时计未通过。

不将 Python/EvalPlus 内核宣称为已通过对抗验证的防作弊隔离。异常中断后的未完成调用不自动重试（retry_safe=False）；清理无法确认则 ExecutionUncertain 并停止。判分条件一致时可恢复已归档的完成结果；宿主强杀中途的跨进程容器回收尚未验收。

## 从旧版判分脚本升级

HumanEval+ 和 MBPP+ 统一通过标准输入（stdin）传递私有请求。调用方无需手动提供 stdin。

从旧包布局迁移时，HumanEval+ Recipe 的 `module` 请使用 `corsi.adapters.benchmark.humanevalplus.benchmark`。MBPP+ 的模块引用和 CLI 命令见 [MBPP+ 示例](../mbpp/README.md)。

此前挂载 `request.json` 的版本和通过 stdin 传参的单文件 `runner.py` 版本，摘要均与新版 `runner.pyz` 不同。新版加载旧准备记录会报 `grading conditions changed`。旧报告仍可查阅。

- 继续原实验时，使用原代码版本、原镜像和原运行目录。
- 使用新版时，保留原目录，在新运行目录重新准备数据并评测。新版 `runner_sha256` 同时覆盖判分入口和共享降权模块。不要修改归档中的 `runner_sha256` 或混合不同判分条件下的成绩。
- 仅在 `runner.pyz` 摘要和其他冻结条件全部一致时，才能直接恢复准备记录。

## 验证

```bash
PYTHONPATH=. .venv/bin/python -m pytest -q tests/unit_tests/adapters/benchmark/humanevalplus
CORSI_TEST_EVALPLUS_IMAGE=corsi-evalplus:0.3.1 PYTHONPATH=. .venv/bin/python -m pytest -q tests/system_tests/adapters/benchmark/test_humanevalplus_native.py
```

首轮真实证据保存在 `local_runs/judge-humanevalplus-20261209/`：`protocol.json` 固定题目和候选，`model-frozen.json` 固定先于测试的模型判断，`native-reports-final.jsonl` 为最终原生结果，`managed-report-final.json` 为正式 Validation 汇总，`assessment.json` 为混淆统计和 Gate 策略回放。该目录为本机实验记录，不假定会被 Git 收录。

只用 5 题、15 个受控候选验证接入和初步判别，不能证明通用代码裁判准确率；正式评估已验证，不等同于完整生成—修改—晋升演进实验。

来源：[EvalPlus](https://github.com/evalplus/evalplus)、[HumanEval+ v0.1.10](https://github.com/evalplus/humanevalplus_release/releases/tag/v0.1.10)。


## 分划验证和真实候选

可选 task_splits 显式映射选中任务到 train/val/test；未指定仍沿用 split 默认 val。真实闭环使用现有 AgentCoreClient、raw_passthrough Diagnose、direct_llm_patch 和 native Gate，无新增生成服务。独立 Test 必须在候选选择后调用，不向 Optimize 提供其私有报告。

`python -m tests.acceptance.humanevalplus_judge.validate_generated` 从公开题面生成候选及受控隐蔽变异，匿名裁判全部冻结后才运行原生测试。使用新的 --output 目录，--dataset 指向冻结 JSONL，--task-ids 指定题目；凭证从环境读取。不要把裁判与原生分歧直接等同裁判错误：应独立核验给出的反例，并保留原生分数。新一轮调参应使用新的保留样本。
