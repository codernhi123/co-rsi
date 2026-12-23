# AppWorld 交互式 Benchmark

通过 [experiment.yaml](experiment.yaml) 做冻结评估，或通过 [evolution.yaml](evolution.yaml) 做一轮 GEPA 演进；两者使用 `benchmark.use: appworld`，并复用 `target.backend: liteagent`（`resources: resources`）。AppWorld 交互环境由 Benchmark 通过通用 `interactive_env` 执行契约提供，Agent 使用
`appworld_execute` 多轮提交 Python、观察返回值并继续操作应用。最终文字不参与判分，
执行进程交回数据库状态，Benchmark 在独立受管进程中装配隐藏测试并调用官方 `evaluate_task()`。
正常交互结束但没有最终文字时仍导出状态判分；模型调用错误、工具设施错误和清理不确定仍为失败。

## 准备环境与数据

真实环境使用 Linux/WSL 和 Python 3.11–3.13。AppWorld 0.1.3.post1 的单次代码超时
依赖 `SIGALRM`，因此不支持 Windows 原生执行。CO-RSI 主环境按仓库
[安装指南](../../docs/zh/how-to/setup/install.md)准备。AppWorld 可放在独立环境，避免与 Agent
依赖混装；运行时不会自动下载、安装或启动共享 AppWorld 服务。

```bash
python3.11 -m venv /opt/appworld-venv
/opt/appworld-venv/bin/pip install -r corsi/adapters/benchmark/appworld/requirements.txt
/opt/appworld-venv/bin/appworld install
/opt/appworld-venv/bin/appworld download data --root /opt/appworld
```

复制 YAML 后设置 `benchmark.config.root` 和 `benchmark.config.appworld_python`。
前者指含 `data/` 的 AppWorld 根目录，后者指已安装固定版本及官方应用代码的解释器。
模型连接通过 `OPENAI_API_KEY`、`OPENAI_BASE_URL` 和 `MODEL_NAME` 引用，密钥不写入 YAML。

```bash
uv run corsi doctor --experiment examples/appworld/experiment.yaml --components --offline --format json
uv run corsi prepare --config examples/appworld/experiment.yaml --output runs/appworld --offline
uv run corsi run --output runs/appworld --resume
uv run corsi report --output runs/appworld
```

`doctor --components` 核对配置、资源与公共组件装配，不证明独立 AppWorld 环境已能执行。
默认例子只评测一项 Test、一次重复，最多 50 个模型回合；`run` 会真实调用模型。
`prepare --offline` 不调用模型，且不会联网下载数据。

Docker 构建和 WorkSwarm 启动命令见 [容器指南](../../examples/appworld/docker/README.md)。

## 镜像、任务隔离与目录归属

所有任务复用同一个固定版本运行镜像。官方 SDK、应用代码和数据在构建镜像时下载，
运行时从镜像内的 `/opt/appworld/data` 准备所选题目，不为每题构建或下载单独镜像。
镜像、下载的数据、数据库状态、运行归档和模型凭据均不随代码提交。

```text
共用 AppWorld 运行镜像
└── WorkSwarm 管理的实验容器
    ├── 每次任务：独立 SDK 进程、临时根目录和数据库状态
    └── 每次评分：独立进程恢复任务输入、执行状态和私有评分材料
```

当前的每题隔离边界是进程和目录；没有为每题启动独立容器，也没有使用官方
`appworld serve environment --docker` 服务。官方 SDK 示例同样按题创建 `AppWorld(task_id=...)`，
官方另提供远程环境与 Docker 服务；此处的外层容器与受管进程组合由 CO-RSI 负责。
参见[官方基本用法](https://github.com/StonyBrookNLP/appworld/blob/v0.1.3/README.md#racing_car-tldr)
和[官方执行隔离说明](https://github.com/StonyBrookNLP/appworld/blob/v0.1.3/README.md#lock-code-execution-safety)。

```text
corsi/adapters/benchmark/appworld/
├── data.py          # Experiment 选题、清单、摘要与数据物化
├── benchmark.py     # resolve_config / prepare / create / grade
├── environment.py   # 实现通用 InteractiveEnvironment 双通道协议
├── scoring.py       # 独立官方评分进程的受管调用
├── session.py       # 固定 SDK 环境、状态导出与官方评分入口
└── requirements.txt # 独立环境中的 AppWorld 版本
examples/appworld/docker/              # 可复现镜像构建入口
examples/appworld/                # 冻结评估与 GEPA 单轮演进配置
tests/{unit_tests,system_tests}/adapters/benchmarks/appworld/
```

Benchmark 登记在 `corsi/adapters/benchmark/registry.py`；AppWorld 不再在 `corsi/harness/registry.py`
注册专用 Harness，而是通过通用 `interactive_env` 协议复用 `LocalTarget` 与 `LiteAgent`。共享框架接口保持通用，具体 AppWorld 行为由上述 Benchmark 适配模块维护。
全量运行沿用相同镜像和逐题生命周期；复制示例后按官方题池大小设置 `counts`，并重新设置
模型调用、总 Token 和运行时限。单轮示例中的 1/1/1 规模和额度只用于接入冒烟。

## 数据与评分

| CO-RSI split | 官方题池 | 选择方式 |
| --- | --- | --- |
| Train | `train.txt` | `counts.train`、`seed` |
| Validation | `dev.txt` | `counts.val`、`seed` |
| Test | `test_normal.txt` 或 `test_challenge.txt` | `counts.test`、`seed`、`test_dataset` |

每个题池独立按固定种子选择索引并保留原顺序。数量必须为非负整数，合计大于零且不超过题池。
重复 task ID、跨 split 的同一场景及非法路径会被拒绝。准备过程只复制所选任务及共享
数据库/API 文档；清单记录每个文件的 SHA-256，来源变化会使准备失败。

Recipe 使用 `evaluation.benchmark: {use: appworld, config: {manifest: dataset/manifest.json, appworld_python: /opt/appworld-venv/bin/python}}`。
准备清单必须与同目录 `data/` 配套；可以复用 Experiment 生成的这两项。
`resolve_config` 只校验配置、解析路径，不加载题库。

Benchmark 准备阶段将共享数据库/API 文档和单题初始状态归档为公开执行资源，
将各题 `ground_truth/` 单独归档为私有评分资源。题面只公开 instruction、supervisor 和任务时间。
执行进程使用 `load_ground_truth=False`，既不接收隐藏测试，也不暴露评分接口。
Agent 仅通过受 AppWorld 安全检查约束的代码工具操作应用。可信控制端导出带摘要的最终数据库状态；
Benchmark 核对执行身份与状态摘要后，在独立进程中恢复初始数据、最终状态和隐藏测试，调用官方评分器。
公开执行资源和数据库状态不写入 Agent 候选资源。

| 指标 | 定义 | 汇总 |
| --- | --- | --- |
| `task_goal_completion`（主指标） | 官方 `TestTracker.success` 的 0/1 值 | mean，范围 0–1 |
| `test_pass_rate` | 官方通过断言数 / 官方断言总数 | mean，范围 0–1 |

`test_pass_rate` 是辅助诊断指标。没有把场景级 SGC 冒充为逐题均值；当前不汇总 SGC。
缺少官方报告、断言未完整执行、计数矛盾、证据摘要变化或任务身份不符均属于设施错误，
不作为答错零分。正常完成但未达到任务目标则得到合法的零分。
Benchmark 只发布数值评分，不把隐藏断言、答案或评分日志交给 Optimize。

## 参数与生命周期

| 参数 | 配置位置 | 示例值 / 行为 |
| --- | --- | --- |
| 模型输出上限 | `agent.target.max_tokens` | 4096；每次请求上限，可配置，不代表供应商最大值 |
| Agent 回合上限 | `agent.target.max_turns` | 50；模型与工具的多轮循环 |
| 模型调用上限 | `agent.target.max_calls` | 50；由沿用的可信模型网关执行 |
| 任务时限 | `agent.target.timeout`、`evaluation.execution_timeout` | 1200 / 1500 秒，取更早截止时间，包含环境准备和状态导出；官方评分另受 `evaluation.grading_timeout` 约束 |
| 单次代码时限 | `agent.target.code_timeout` | 60 秒，正整数，受总任务剩余时限约束 |
| 环境交互上限 | `agent.target.max_interactions` | 1000，传入官方环境 |
| 每次代码的 API 调用上限 | `agent.target.max_api_calls_per_interaction` | 1000，传入官方环境 |
| 工具输出长度 | `agent.target.tool_output_chars` | 32000 字符，截断有显式标记 |
| HTTP 请求上限 | 固定运行协议 | 64 KiB，按 JSON 编码后的字节数拒绝超长请求 |
| 子进程输出捕获 | 固定运行协议 | 每路 1 MiB；超限视为设施失败 |
| 工具集合 | 固定候选 `agent.yaml` | 业务工具仅 `appworld_execute`，关闭文件与 Shell 工具；Skill Rail 可提供 `read_skill` |
| 环境变量 | 受管子进程 allowlist | 沿用 LiteAgent 的系统路径、locale 和执行作用域变量；环境进程不接收模型密钥 |
| 用量 | 继承 LocalTarget / LiteAgent | 来自真实模型响应及可信网关，未知值不补零，要求完整用量 |
| context window | 模型提供方 | 上游能力，本适配器不另设上下文窗口 |
| 重试 | Target `retry_safe=False`；Benchmark `retry_safe=True` | 不盲目重跑环境；仅已持久化的执行证据可以重新判分 |

每次执行创建独立的临时根目录、缓存、环回端口和环境进程，使用受管 `ProcessRun`
登记、终止并确认子进程及后代结束。环境不使用固定端口，不连接外部共享世界。
超时、取消或模型失败后同样回收环境；无法确认清理时传播 `ExecutionUncertain` 并保留现场。
宿主模式的 AppWorld 代码安全检查不等于容器或 OS 文件权限隔离。
当前没有 Broker/Docker Task 入口；`container_image`、文件工具和 model-only 网络选项会被拒绝。

恢复使用运行归档内的公开执行包、私有评分包和原评分条件，不再读取原始下载目录或重新抽题。
已提交的 Target 结果包含绑定 snapshot/task/content/repetition 的数据库状态描述与具名 `appworld_state` 工件。
改变数据、AppWorld 版本或执行协议时创建新运行；已有 Benchmark 与运行格式没有迁移。

## 演进资源

此 Harness 只开放 `prompt: prompts/**` 与 `skill: skills/**`。工具桥、运行时、Rails、
`agent.yaml` 和评分通道固定。演进实验必须显式选用另一个 Worker，例如
`agent.worker.backend: liteagent`；AppWorld Harness 自身不提供编辑 Worker。
使用仓库已有演进策略，保留非空 Train/Validation，并设置相应轮数与 Worker 预算。

## 验证范围

离线 UT 验证正式注册、Experiment 数据准备和 Recipe 装配、私有包、摘要变化、
跨 split 场景重复、非法归档，以及任务身份和官方计数校验。
交互 ST 使用真实 LiteAgent 子进程、工具 HTTP、模型网关和受管环境进程；
模型和 AppWorld API 由本地替身提供，检查多轮状态、不同快照、用量和进程关闭。
这类替身证据不代表真实 AppWorld 数据或真实模型已经通过。

2026-12-09 在 Linux Docker 中执行本目录的 UT 与交互/取消 ST，CI 修复后共 **26 passed**。
正式 Dockerfile 已基于兼容框架镜像构建成功，固定版 SDK 的官方数据初始化、执行和关闭已验证。
Runner 的无网络 UT 在进程和 HTTP 边界使用替身及内存调度，验证控制顺序、用量保留和
不确定状态处理，不作为 OS 进程结束证明。wheel 构建、随包资源与 Ruff 检查已通过。
Linux 中的 `scripts/select_ut.py --check-rules` 已通过；新增动态注册和两份示例均绑定到 AppWorld UT。
状态导出使用固定版 SDK 的公开 `save_state()` 检查点接口，再以官方评分器预期的数据库路径归档。
该接口另外用真实 SDK 验证了写入、检查点导出、恢复和官方评分，不调用模型。

同日通过 WorkSwarm RSI Lab、正式 Docker 镜像和本地 DeepSeek 配置完成真实单轮演进。
运行名为 `appworld-gepa-e2e-20261209-v4`，WorkSwarm 终态 `completed`、退出码 0，
已提交 1 轮，`attempt-0` 为 `admitted`，最终 `final_complete=true`，执行容器已退出并移除。
实际 Target 与 Worker 模型均为 `DeepSeek-V4.1-Flash-1017`；凭据只从私有 env 文件注入。

| 阶段 | 任务 | 任务完成率 | 官方断言通过率 |
| --- | --- | --- | --- |
| 父本 Train | `6ea6792_1` | 0 | 5/6 |
| 候选 Train | `6ea6792_1` | 1 | 6/6 |
| 父本 / 候选 Validation | `68ee2c9_2` | 0 / 0 | 4/5 / 4/5 |
| 最终所选版本 Test | `6b6ca61_2` | 0 | 18/19 |

候选只修改 `prompts/system.md`，增加完成前重新查询状态、检查请求范围的通用提示。
Validation 同分，算法保留父本用于最终 Test；本次没有证明 Validation 或 Test 的演进收益。
共记录 116 次真实模型请求、1,324,926 tokens；5 次确定性评分不调用模型，费用因未配置价格而未知。
这三个独立任务用于链路冒烟，不构成完整 AppWorld benchmark 成绩。

验证中修复了公开/私有资源交接、独立解释器路径保留，以及 AppWorld 不依赖最终文字的状态评分。
Worker 输出上限从 4096 提高至 16384，避免诊断响应被截断；演进示例使用 150 万 Token 软上限。
修复前的运行保留在各自目录；数据、协议或实现变化后使用新目录，其他 Benchmark 的配置不变。

```bash
uv run --no-sync pytest -q tests/unit_tests/adapters/benchmark/appworld/
uv run --no-sync pytest -q tests/system_tests/adapters/benchmark/appworld/
```

上游接口依据：[固定发行版](https://pypi.org/project/appworld/0.1.3.post1/)、
[官方环境实现](https://github.com/StonyBrookNLP/appworld/blob/v0.1.3/src/appworld/environment.py)、
[官方评分实现](https://github.com/StonyBrookNLP/appworld/blob/v0.1.3/src/appworld/evaluator.py)。
`appworld==0.1.3.post1` 的 wheel 源码已核对；开发分支 `main` 不作为运行时依赖。
