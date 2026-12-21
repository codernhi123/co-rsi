# τ³-bench 基础集

[English](README.en.md)

直接 Recipe 使用 `tau_bench` 和 `TauTarget`。固定 [Sierra v1.0.1](https://github.com/sierra-research/tau2-bench/tree/fc0055dc4e0a316c3f83133267fbd6faaa770992)，包名仍为 tau2。请使用干净的源码和数据目录，虚拟环境与运行输出放在仓库外。适配器按路径和文件内容校验各域、用户模拟器和 SDK。未接入 Telecom Full。

| 域 | Train | Validation | Test | 数据来源 |
|---|---:|---:|---:|---|
| airline | 20 | 10 | 20 | 官方 base |
| retail | 54 | 20 | 40 | 官方 base |
| telecom 或 telecom-workflow | 54 | 20 | 40 | 同一份官方 base，二选一 |
| banking_knowledge | 50 | 20 | 27 | 官方 tasks/task_*.json |
| 合计 | 178 | 70 | 127 | 375 道独立任务 |

前三域保留官方 Test。按 SHA-256 对 UTF-8 字符串 `corsi-tau3-v1/<原始ID>` 升序排列官方 Train，前 10/20/20 题用作 Validation。银行域全量排序后依次分配 Validation 20、Train 50、Test 27。这是 CO-RSI 自定义切分。模型只接收官方角色输入和当前快照的 prompt.md、通用技能、当前领域技能。Workflow 使用 telecom 技能。题目清单仅含不透明 ID、域及模态等元数据。

## 本地准备

在 CO-RSI 根目录执行，设置外部源码路径和 Python 3.12 虚拟环境。上游依赖与 CO-RSI 分开安装。

```bash
export TAU_TEST_ROOT=/absolute/path/to/tau2-bench
export TAU_TEST_PYTHON=/absolute/path/to/venv/bin/python
git clone --branch v1.0.1 --depth 1 https://github.com/sierra-research/tau2-bench.git "$TAU_TEST_ROOT"
test "$(git -C "$TAU_TEST_ROOT" rev-parse HEAD)" = fc0055dc4e0a316c3f83133267fbd6faaa770992 || exit 1
python3.12 -m venv "$(dirname "$(dirname "$TAU_TEST_PYTHON")")"
"$TAU_TEST_PYTHON" -m pip install -e "${TAU_TEST_ROOT}[knowledge]"
python -m pytest -q tests/unit_tests/adapters/benchmarks/test_tau_bench.py
```

集成测试用真实 Python 解释器和 `-I` 启动，在禁网环境中替换 LiteLLM 返回值。它在一条 Airline Train 任务上检查用户、Agent、用户三次请求，确认三个技能与提示标记只进入 Agent 请求，并检查官方评分和模拟用量。两个环境变量缺一即跳过此项。脚本化得分只验证链路。

```bash
d=$(mktemp -d)
cp -R examples/tau_bench/seed "$d/"
sed -e "s|/absolute/path/to/tau2-bench|$TAU_TEST_ROOT|" \
    -e "s|/absolute/path/to/venv/bin/python|$TAU_TEST_PYTHON|" \
    examples/tau_bench/base.template.yaml > "$d/base.yaml"
CORSI_MODEL_API_KEY=offline-placeholder python -m corsi prepare --offline --recipe "$d/base.yaml" --output "$d/prepared"
```

此命令只准备输入。正式运行前在模板副本中配置 worker 模型、地址和凭据环境变量，以及 target 的 `agent_model`、`user_model`、`judge_model` 和相应供应商环境变量。使用新输出路径执行 `python -m corsi run --recipe "$d/base.yaml" --output "$d/run"`。实际运行产生模型费用。

## 运行和判分

- Banking 使用官方 BM25。可缩小 domains，或将 telecom 替换为 telecom-workflow。语音需要上游 voice 扩展、benchmark 的 `mode: voice`、target 的 provider 及实时音频 agent_model。语音尚未实测。
- Train 用于优化，Validation 通过 simple_hillclimb_gate 选版，Test 仅作冻结评估。模板每次抽两道训练题，不能保证覆盖全部域。默认单题超时为 `3600` 秒（Telecom 与 Banking 多轮交互耗时可达 15–30 分钟以上，请按模型延迟调整）。
- 每个 Sierra 子进程限时 3600 秒，单题外层执行限时 3660 秒，预留 60 秒用于启动、收尾与回传计量。准备和算子调用的默认阶段时限为 1 小时。
- 单次评估默认限时 48 小时（`evaluation.total_timeout: 172800`），整个循环默认限时 120 小时（`loop.total_timeout: 432000`）。循环剩余时间不足时，评估可能提前结束。按每题平均 15 分钟串行估算，70 道验证题需 17.5 小时，127 道测试题需 31.75 小时。全量运行前，请按题数、重复次数、实测耗时和并发度调整两项时限，并为多轮验证、选版和优化留出时间。
- 单题用量文件上限为 4 KiB，超限时标记计量不完整。试次结果上限为 64 KiB，超限时中止评估。试次仅保存奖励、终止原因、消息数和数值型奖励分项。
- 每次重复调用官方 run_simulation 和 EvaluationType.ALL。回执绑定快照、题目、切分、种子、重复序号和判分模型。旧版回执不兼容，请重新准备和执行。按试次计算 reward 均值，跨域按题量加权，不等于 pass^k。对比时固定题单、模态、检索、模型、评判模型、依赖、种子和重复次数。
- `agent_error` 按单题失败处理。设施故障、超时、用户模拟器错误、无效回执和缺分会中止评估。查看 valid、failure_scored 和 score_source 区分官方零分与框架填入的失败分。为避免重复费用，不自动重跑整个试次。错误只返回类别、退出码或超时时长，原始日志不会回传。

## 计量边界

输入与输出 token 之和与总数不符或缺少总数时，保留已知分项并标记计量不完整。归档失败会中止评估并在异常中携带已知用量。

Target 与 Benchmark 的 `judge_model` 必须一致，该配置进入评测运行身份。`judge_model` 配置 Sierra 自然语言断言使用的 LiteLLM 模型，默认保持上游的 `gpt-4.1-2025-04-14`。应为该模型配置可用的供应商凭据和路由。自然语言评判发生在 Target 执行期间，其用量计入 Target 的 external 汇总；Benchmark 的 `grade` 只验证回执，不再发起模型调用。

Target 以 external 模式汇总 LiteLLM 可见的输入和输出 token，包括用户、Agent 和通过同一入口的自然语言评判。每次调用结束后保存临时计数。超时或失败时尽量返回已知部分。CO-RSI 结算后按已知 token 检查预算。缺失、默认零值或语音用量标为不完整。SDK 内部重试、进程被强杀前尚未回传的用量和实时音频费用可能不可见。跨模型汇总没有可靠的货币价格，请在供应商侧另设费用上限。

单道 Telecom 或 Banking 任务通常消耗约 280k–370k tokens，运行完整多域实验时请勿设置过低的 `token_limit`（例如 150k）。

## 实测基线参考

以下为四域各 1 道固定 Train 题（`seed=42`，`DeepSeek-V4.1-Flash-1017` 同时作为客服与模拟用户模型，Sierra v1.0.1）的端到端冒烟实测结果：4/4 有效，3/4 成功，平均奖励 `0.75`，共 108 次模型调用、805,687 tokens（计入完整链路验证，未运行 Full、Validation、Test 或 RSI 演进）。

| 域 | 奖励 | 官方检查 | 模型调用 | Tokens |
| --- | ---: | --- | ---: | ---: |
| Airline | 1.0 | COMMUNICATE、DB 通过 | 21 | 106,478 |
| Retail | 1.0 | DB 通过 | 11 | 49,044 |
| Telecom | 1.0 | ENV_ASSERTION 通过 | 52 | 364,635 |
| Banking Knowledge | 0.0 | DB 未通过（4 笔返现争议实际提交 3 笔，真实任务失败） | 24 | 285,530 |
