# 查看、恢复和比较已有运行

运行中需要调整算子、Worker 或资源额度时，使用[轮间配置热修复](hotfix-run.md)。

## 读取基线报告

打开 `runs/searchqa-baseline/README.md`。先确认报告标为基线并使用初始 LiteAgent Harness。然后看「最终成绩」中的 Hard 和完成题数。完成题数说明有多少题得到可评的答复，Hard 才是严格匹配成绩。最后看「用量」中的实际答题模型和 Token。这份报告给演进提供比较起点。

也可以在终端运行 `uv run corsi report --output ./runs/searchqa-baseline` 读取这份报告。

直接 Recipe 运行或检查点接续分支完成后，运行 `uv run corsi report --refresh --output 分支目录` 生成或刷新阅读页。首页链接到最终 Test 的逐题成绩与候选相对父本的改动。命令只读取已提交归档，沿用同一目录恢复。

冻结 Test 或最终 Test 审计中，若其余题均已完成评分，已结算的单题执行失败会按 Benchmark 规则计入全题集成绩。报告同时显示实评题数与失败计分数。历史实验也可通过 `corsi report --refresh --output 实验目录` 更新阅读页。

## 比较最终版本

当前 Experiment 返回 `final_complete: true` 时，最终 Test 已完成，累计用量包含这次评测。两次运行都获得完整的 Test 结果后，用比较命令核对初始快照、Test 任务、评分协议和实际答题模型。条件一致时，再读两份报告的最终 Hard、完成题数和用量，并核对 `selected_version` 对应哪个版本。 [评估与版本比较](../explanation/evaluation-and-comparison.md)

```sh
uv run corsi report --output ./runs/searchqa/evolution --compare ./runs/searchqa-baseline
```

也可以把接续分支作为 `--output`。比较结果包含分支来源和检查点。SWE-bench 比较还核对评分轨迹记录的实际 Task 镜像，镜像不一致时会报告两边的镜像身份。

一份实际生成的离线报告可以这样写。「第一次尝试改了 `prompts/system.md`，候选 Validation 从 0% 升至 100% 并被采用。基线和选中版本在同一题上的 Test 分别为 0% 与 100%，已知累计用量分别是 6 和 72 Token。」这份归档使用本地模型替身和一题 Test，结果用于演示怎样阅读报告。

如果选中的仍是初始版本，可以写成「本次演进没有采用候选，最终 Test 评测的是初始 Harness」。演进报告的总用量还包含搜索阶段。比较单次答题成本时，查看报告中单列的最终 Test 用量。

## 评估冻结 Harness 的迁移

冻结迁移从一次已完成的演进中取出选中版本的 Harness 资源，在目标 Benchmark 的同一批 Test 上比较初始 Harness 和迁入资源的 Harness。

1. 在工作区准备目标基线和迁移两份 Experiment。两份配置使用相同的初始 Harness、答题模型、执行预算、Test 成员及顺序和评分协议。目标 Benchmark 可以只提供 Test。 [自备问答数据](../tutorial/01-first-evolution.md#使用自己的问答数据)
2. 基线配置设 `mode: baseline`。迁移配置设 `mode: transfer`，用 `transfer_from` 指向已完成的源运行归档，例如 `runs/source/run`，相对路径以配置文件所在目录为基准。用 `transfer_resources` 指定迁入的组件，涵盖源选中版本中所有发生变化的组件。两份配置都设 `loop.max_attempts: 0` 和 `training: null`。
3. 在两个独立输出目录运行评估。确认两份报告的 `final_complete` 都为 `true`，再执行配对比较。迁移目录中的 `input/transfer-provenance.json` 记录源运行、选中快照及迁移文件。

```sh
uv run corsi evaluate --config target-baseline.yaml --output runs/baseline
uv run corsi evaluate --config target-transfer.yaml --output runs/transfer
uv run corsi report --output runs/transfer --compare runs/baseline
```

### 历史迁移配方和数据

历史配方覆盖 SearchQA → MRQA NQ、SearchQA → MRQA TriviaQA 和 HotpotQA → MuSiQue。固定包依次为三个目标提供 75、75、30 道 Test。抽样配方从 FlashRSI 发布题池按各配方的切分参数取样。恢复既有运行时使用创建该运行的 Co-RSI 版本与冻结输入。 [历史配方与路线表](https://gitcode.com/Agent_RSI/CO-RSI/tree/9084a0fa153125acc68f0e8dcc5f3f30c872bed1/experiments/transfer) · [发布题池的版本、校验值与切分记录](https://gitcode.com/Agent_RSI/CO-RSI/blob/9084a0fa153125acc68f0e8dcc5f3f30c872bed1/src/corsi/adapters/benchmarks/context_qa/assets/sources.json) · [固定包来源](../../research/harness-method-comparison/README.md#历史基线与主表对照)

## 恢复或另开一次运行

演进中断时沿用原输出目录。恢复会复用已提交的阶段和评测，仍需完成的调用可能产生模型费用。回到同一份报告，检查新保存的尝试和最终 Test。 [执行与恢复](../explanation/execution-and-recovery.md#中断发生在哪一步)

使用自动 Broker 时，恢复会复用归档中的 Docker、各角色镜像和模型策略。需要更换模型端点、凭据或镜像时，为新实验选择另一个输出目录。

```sh
uv run corsi run --output ./runs/searchqa/evolution --resume --audit-final
```

调整方法、题量或预算时，将派生配置保存到新文件，并给新运行独立的输出目录。例如，将覆盖配置保存到主机的 `runs/searchqa-next.yaml`，保留原基线和演进目录。

```sh
uv run corsi run --config ./runs/searchqa-next.yaml --output ./runs/searchqa/next --audit-final
```

准备阶段中断时，运行 `corsi prepare --help` 查找恢复命令。需要按快照追加评估时，运行 `corsi evaluate --help`。

## 按需调整运行设置

- **限制每题步数**。在自己的 SearchQA LiteAgent 配置中设置 `agent.target.max_turns`。例如设为 10，所有题各有 10 步。一次模型回答和它触发的工具调用共用一步，子 Agent 的模型回合也从这 10 步扣除。传输重试沿用当前逻辑步，实际请求另由网关计量。重试成功后按最终答案评分，缺失的模型用量会在报告中标出。
- **调整模型请求额度**。实际请求次数包含重试。本机自动 Broker 优先使用 Experiment 的 `broker.max_calls`，其次使用宿主环境的 `CORSI_BROKER_MAX_CALLS`。两者都未设置时，Target 默认每题最多发送 11 次请求。此时可通过 `agent.target.max_calls` 申请更多请求，例如设为 12。容器 Worker 使用 `agent.worker.max_calls` 或该角色的有效轮数申请额度。设置本机上限后，Target 和 Worker 的超限请求在启动 Broker 前被拒绝，错误会列出请求值和允许值。连接外部 Broker 时，CLI 按服务公布的网关额度核对请求。
- **选择 AHE 编辑器**。内置 AHE Experiment 选择 `AHELiteAgentMutator`。通过 `agent.worker.edit_max_turns` 和 `agent.worker.edit_timeout` 调整编辑预算，默认每次编辑 30 轮、1200 秒。诊断使用 Worker 的 `max_turns` 和 `timeout`，答题使用 Target 每题预算。命令编辑选用 `AHEAgenticMutator`，在 `orchestrator.operators.optimize.config` 下填写 `agent` 和 `timeout`。[AHE WorkSwarm 模板](../../../library/algorithms/ahe/recipe.yaml)
- **复用已有环境**。已有 Broker 服务时，设置 `CORSI_BROKER_URL` 和 `CORSI_BROKER_SECRET_FILE`。 CLI 会在派发前读取服务公布的请求限额。缺少限额信息时，请先升级 Broker。自行提供任务镜像时，将已加载的完整镜像名填入 `CORSI_TRUSTED_TASK_IMAGES`，多个名称用逗号分隔。恢复由本机 Broker 创建的实验时，清除外部 Broker 的两个环境变量，CLI 会核对原 Engine 和 Broker。
- **使用本地缓存**。`--offline` 使用已有题库及镜像，模型服务仍需可访问。
