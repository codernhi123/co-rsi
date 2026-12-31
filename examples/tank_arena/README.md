# 本地坦克竞技场

根据 [AGX 公开坦克规则](https://agx.cool/#/docs/tank)独立实现的四人游戏，接入 CO-RSI 通用 `artifact_group`，提供本地对战、训练轨迹及独立 Canvas 回放。不是官方引擎，没有使用官方源码或美术；尚未做官方轨迹差分验收。规则与差异见 [RULES.md](../../corsi/adapters/benchmark/games/tank/context/RULES.md)。

## 不调用模型的本地对战

从已安装开发依赖的仓库根目录执行，要求 Python >=3.11,<3.14、Node >=22.13。Windows 可将下列 `uv run python` 替换为 `.venv/Scripts/python.exe`，并设置 `$env:PYTHONPATH="$PWD;$PWD/src"`。

```sh
uv run python -m examples.tank_arena.cli demo --output logs/tank-demo --seed 17
uv run python -m examples.tank_arena.cli serve --directory logs/tank-demo --port 8765
```

打开 `http://127.0.0.1:8765/replay.html`，支持播放、暂停、时间轴、倍速和载入其他回放。观战采用等距2.5D地形与坦克模型，支持四向旋转、角色高亮、平滑移动与实际播放帧率显示；地形缓存保留车辆遮挡顺序。策略仍只接收结构化观察，显示插值不改变规则或评分。也可直接用浏览器打开生成的 `replay.html`，不需要服务端或外网。输出包括 `replay.json`、`training.jsonl` 和 `replay.html`。示例策略是可改进的起点，不承诺最优；demo 不等于群体演进实验。

## 通过正式 Recipe 评测

`baseline.yaml` 只评测，不调用模型。先准备，再用 prepare 返回的实际根快照标识执行评测：

```sh
uv run python -m corsi doctor --recipe examples/tank_arena/baseline.yaml --components --format json
uv run python -m corsi prepare --recipe examples/tank_arena/baseline.yaml --output logs/tank-baseline
uv run python -m corsi evaluate --output logs/tank-baseline --snapshot <SNAPSHOT_ID> --split val --evaluation-id baseline-1
uv run python -m corsi report --output logs/tank-baseline --format json
```

正式 Validation/Test 的 `task-evidence/` 仅保存结果、身份、诊断与进程生命周期，不保存回放或训练轨迹。需要观战时，独立生成指定快照的展示局，再按返回路径转换为页面：

```sh
uv run python -m corsi.application.game_showcase --run-dir logs/tank-baseline --snapshot <SNAPSHOT_ID>
uv run python -m examples.tank_arena.cli render logs/tank-baseline/game-rollouts/<SNAPSHOT_ID>/<EXECUTION>/replay.json.gz --output logs/tank-baseline/replay.html
```

## 群体演进与 RSI Lab

`recipe-container.yaml` 与俄罗斯方块使用同一通用群体方法。研究方向由各自的objective prompt提供：hunter基于规则、collector训练神经网络、guardian基于搜索、tactician最大化期望收益。算法、网络结构、搜索方式和收益模型由优化agent自行选择。每席只可修改自己的 `agents/<role>/**`，可保存训练代码、内嵌权重和简洁证据，对局仍只执行 `policy.js`。

每轮冻结父本，四个 Worker 并行修改；对每个候选只替换一个角色，用相同种子和四种座位对照。Gate 依次最小化本人故障数、最小化名次、最大化积分；严格提升才晋升，失败保留父本。默认3个Valid世界各轮换四席，全部候选有变化时每轮12局基线加48局候选评测。方向符合性依据实际prompt、提案、代码和训练产物另行核对，不将正式得分或自述当作训练证据。

模型使用 `benchmark_practice`，训练脚本通过共享 Python 客户端请求同一宿主练习服务。导出的目录支持人工运行 `python context/probe.py --output <practice-directory>`。正式 Train/Validation/Test 分别使用不同种子域。已提交对局和评分由原框架恢复，不以任务目录是否存在自行判断缓存命中。

神经网络训练配套见 [LEARNING.md](seed/context/LEARNING.md)：共用镜像提供CPU PyTorch，`context/learning.py collect` 从真实玩家观察生成训练数据，`fit` 提供可选的模仿学习示例，输出实际训练报告、JSON权重及自包含JS推理策略。允许agent自主编写其他训练算法；训练中不能用全知回放补齐玩家未见信息，不能用Validation/Test种子调参。

如需在已授权的独立Linux容器里运行一轮真实模型实验，可调用 `python -m examples.tank_arena.run --root /experiment --export /out --model-env /model.env`。它从任务镜像冻结当前源码，执行doctor、prepare、run、report，默认一轮，最多4个优化调用；传入 `--rounds 10` 执行10轮，最多40个优化调用。正式对照局数取决于Valid种子数量、座位轮换和实际候选数，Train、展示及最终Test另计。默认每席优化1800秒，模型与凭据仅从选定环境载入；归档目录应放Linux文件系统并持久化。此入口使用真实模型服务，原无模型demo/baseline保持可用。

每轮各席使用全新的Jiuwen进程，不续接上轮原生会话。私有工作区只含自己策略和公共context；每席使用不同非root UID，并通过Linux Landlock禁止读取其他工作区、平台归档和对手策略。训练与练习只能使用自己的临时目录及平台私有自测API，返回自己的实际观察、动作与成绩。自己的提案、代码、训练和对局证据独立归档，下一轮按只读文件提供，即使候选未晋升也保留；正式反馈仅含本人指标。框架确认受管进程结束，并回收本席UID下遗留子进程和临时工作区，不保留常驻Agent。

免容器 `os_light` 默认入口为 `recipe-local.yaml`（Node.js 24 随 CO-RSI 安装，无需 Docker），可通过 `corsi prepare/run --recipe examples/tank_arena/recipe-local.yaml` 或 RSI Lab 启动；容器强隔离入口为 `recipe-container.yaml`（配套 `docker/Dockerfile`，提供 Linux UID/Landlock 多用户隔离）。

RSI Lab 的产物任务列表提供“坦克竞技场 · 四方向群体优化”。从已有模型环境选择 `MODEL_NAME`、`CORSI_MODEL_API_KEY`、`CORSI_MODEL_BASE_URL`，设置轮数后启动。已有 Tetris 归档无需修改；坦克使用新的规则身份、快照和运行目录。

## 参数与验证边界

| 参数 | 位置 / 默认 | 约束 |
| --- | --- | --- |
| 地图大小 | Target 与 Benchmark config，21 | 17–25奇数，两处必须一致 |
| 对局拍数 | 同上，1200 | 300–1200，10Hz |
| 每席命数 | 同上，3 | 1–5 |
| 单局受管时限 | evaluation.execution_timeout，180秒 | 与剩余时限、Target固定180秒取最小值 |
| 优化并发 / 评测并发 | orchestrator.config，4 / 4 | 受loop并发与运行预算约束 |
| 默认演进轮数 | loop.max_attempts，3 | 可配置 |
| JS执行 | 独立Node权限进程 | 初始化2秒、每次200ms、累计10秒；本地按墙钟，不是官方CPU口径 |
| 进程输出 | Target固定1MiB | 仅捕获结果摘要，完整轨迹写独立文件 |

策略无模块、文件、网络、子进程或线程权限；使用V8而非官方QuickJS。Node权限模式限制宿主能力，VM只隔离每席JS状态，不将其单独称为OS沙箱。策略异常、超时等锁席，格式错误记故障并清空当次队列，比赛继续；所有席位故障仍保存完整本地判罚结果。这与官方“全席离场作废”的天梯处理不同。

规则回归和真实离线对局测试：

```sh
uv run python -m pytest tests/system_tests/examples/tank_arena/test_tank_arena.py tests/system_tests/orchestration/common/orchestrators/test_artifact_group.py
```

测试覆盖基础物理、观察隔离、策略故障、正式群体评测与评分后中断恢复。真实模型优化收益、AGX线上兼容性和跨平台资源上限一致性需要独立验证。


接口、固定数据集、独立展示和用量口径见[统一游戏任务](../../docs/zh/how-to/configure/games.md)。Agent可直接阅读工作区内的 `context/GAME_API.md`。
