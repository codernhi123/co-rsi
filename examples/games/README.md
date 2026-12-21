# 接入与配置统一游戏任务

本指南说明如何在 Co-RSI 中配置坦克（`tank`）、俄罗斯方块（`tetris`）、狼人杀（`werewolf`）与合作厨房（`kitchen`）四类多智能体游戏任务，管理固定种子集、私有练习与回放归档。

## 适用场景与前置条件

- 适用：基于现有游戏预设运行群体/单策略演进、替换初始选手策略或自定义固定种子划分。
- 前置条件：准备好对应游戏运行镜像（Node 或狼人杀后端依赖）与模型凭据；详情见各案例目录：[坦克竞技场](../tank_arena/README.md)、[六方向 Tetris](../tetris_group/README.md)、[合作厨房](../kitchen_coop/README.md)、[六人狼人杀](../werewolf_arena/README.md)。

各游戏正式 Target 负责装配引擎输入并校验结果，复用快照物化、进程关停和回放发布操作；Tank、Tetris 和 Kitchen 官方优化配方开放私有练习。

## 配方中的游戏材料

坦克、俄罗斯方块和狼人杀的正式游戏资源位于 `adapters/benchmarks/games/<游戏>/context/`。官方配方从 `target.source` 读取初始选手，从 `target.context` 读取游戏材料。两者在 prepare 时合并为同一个初始快照，游戏材料放在快照的 `context/`。替换选手时可改用另一份 `target.source`，其受管文件须保留原配方的选手路径。厨房案例将选手和 `context/` 一起放在 `target.source` 下。配方须将捕获的游戏材料声明为只读。恢复从已捕获的快照读取选手和游戏材料。

## 策略与私有测试

任务必须提供 `context/game.json`，声明 `corsi-game/1`、玩家、策略路径、观察和动作空间。JS 策略实现 `act(observation, actionSpace)`，返回 `{action: gameAction}`。狼人杀执行原生 Harness，保留三种后端和文本决策接口，不要求改写为 JS。

Agent 从工作区内的 `context/GAME_API.md`、规则和目标说明开始。厨房还提供 `context/ACTION_GUIDE.md`。Tank 和 Tetris 官方优化 Agent 通过原生工具 `benchmark_practice` 练习，训练程序调用共享 Python 客户端。人工在导出目录中运行 `python context/probe.py --describe` 查看接口，指定 `--output <新目录> --seed 17` 可试跑。狼人杀短局入口见案例说明。每轮隔离 Worker 可读自己的策略、公共资料和本人历史，练习返回本人观察、动作、结果和生命周期。

## 固定数据集

`evaluation.benchmark.config.seed_sets` 可分别配置 `train`、`val`、`test` 的种子列表；数量由列表长度决定。各列表非空、无重复、互不重叠，Valid/Test 在 prepare 时冻结。示例：

```yaml
evaluation:
  benchmark:
    use: kitchen
    variant: team
    config:
      seed_sets:
        train: [17]
        val: [101, 211, 307]
        test: [1009]
```

| 默认群体配方 | Valid 世界 / 对局 | Test 世界 / 对局 |
| --- | --- | --- |
| 坦克，4 席轮换 | 3 / 12 | 3 / 12 |
| 俄罗斯方块，6 席轮换 | 3 / 18 | 3 / 18 |
| 厨房，4 席轮换 | 3 / 12 | 1 / 4 |
| 狼人杀，1 cohort、6 席轮换 | 1 / 6 | 1 / 6 |

坦克、俄罗斯方块和厨房 Valid 默认为 101/211/307；前两者 Test 为 1009/2017/3011，厨房 Test 为 1009。狼人杀默认配方 Valid 为 101、Test 为 1009，可配置 cohort 规模。厨房另提供单策略四席对照配方。

公开固定自测种子 17 属于开发数据，反复调参后不能作为留出成绩。私有服务另提供逐轮变化的建议训练种子 `17001 + round_index`，拒绝实际正式 Valid/Test 种子。世界种子只取任务中的 seed，不叠加群体座位计划种子；`evaluation_seed: 17` 固定跨轮座位计划。

通用 group 在同一轮冻结队友，每个候选只替换自己的策略并相较自己的父本晋升；同轮接纳多个候选后，合并阵容成绩未必单调上升。Train 用于训练表现，Valid 用于晋升，通用 Recipe/Experiment 入口完成后对最终选中版本自动运行 Test。Test 不参与选择。

## 优化练习

Tank 和 Tetris 官方优化配方在私有 JiuwenSwarm Worker 中授权 `benchmark_practice`。模型直接调用该工具，传入策略源码、种子、座位和最大 tick。训练脚本通过 `adapters.targets.games.client.practice` 请求同一宿主服务。每个角色每轮默认合计 32 次，服务在接收请求时扣减预算。练习使用冻结的父本对手，返回该角色的观察、动作和单局结果。原生工具直接返回摘要及少量样本，完整轨迹可从工具返回的私有文件读取。正式评分使用另外的受管评估。

导出的工作目录可用 `python context/probe.py --describe` 查看游戏协议，也可指定公开种子和策略手动试跑。优化目标、训练辅助和 Worker 配置随案例保存。准备运行时，案例资源与正式只读资源一同捕获，恢复从归档读取这份快照。狼人杀继续通过案例的 `context/worker.json` 进入短局开发试跑，正式评估使用完整规则和六席轮换。

## 归档体积

四种游戏统一按用途保存数据：Validation/Test 仅保留结果、候选身份、规则、种子、生命周期和必要的调用计量，不保存回放或训练轨迹；训练局保存学习数据；独立展示局只保存播放所需回放，不额外生成训练轨迹。

新回放为 `game-rollouts/<snapshot>/<execution>/replay.json.gz`，由 schema 2 manifest 记录大小和 SHA256。每局只保留一份压缩回放，HTML 在访问时生成。训练轨迹和监督端私有练习历史压缩保存；私有客户端读完响应后清理传输文件。已有 schema 1 回放仍可读取，不自动清理旧归档。

每轮 Worker 只带入本人最近 3 次完整尝试、最近 3 次练习，以及全部尝试的简要状态。完整历史集中保留，避免每轮复制全部历史。模型、训练报告、评分与恢复记录继续保留。

## 展示与用量

展示使用独立随机种子，持久化后复用，标记 `purpose=showcase`。Run 层调用受管 Target 生成回放，展示赛没有正式 split 或评分。打开页面不会发起新对局；原生模型展示也必须受管并计量。产物 manifest 最后提交，记录快照、游戏、种子、split/purpose、完整状态及文件摘要；读取时核对身份和摘要。必须显示选中快照对应的成绩和回放。

RSI Lab 使用可信游戏播放器和沙箱 iframe。团队卡片只显示 team；竞技任务保留自身指标。群体折线图按 Agent 展示 Valid 晋升曲线，Train/Test 通过指标卡展示。尚未完成 Test 时明确显示未完成，不补造数据。

Token 汇总合并框架与原生优化记录并去重。纯本地对局声明零模型调用；狼人杀保留实际逐轮 usage。未知用量不能显示成零，部分用量显示已知数量并标记不完整。

## 验证改动

| 改动范围 | 定向入口 |
| --- | --- |
| 描述、执行限制与发布条件 | `tests/unit_tests/adapters/targets/games/test_game_contract.py` |
| 游戏预设与选中回放 | `tests/unit_tests/examples/games/test_game_presets.py`、`tests/unit_tests/plugins/rsi_lab/test_game_replay.py` |
| 练习执行、评分与回放发布 | `tests/system_tests/examples/games/test_game_interface.py` |
| 用量解析 | `tests/unit_tests/adapters/targets/games/test_usage.py` |
| 最终 Test 收尾 | `tests/unit_tests/run/test_game_finish.py` |
| 四种游戏模板与展示汇总 | `tests/unit_tests/plugins/rsi_lab/test_game_catalog.py` |
| 插件交互 | `node --test tests/plugins/rsi_lab/rsi_lab_frontend.cjs` |
| 游戏规则改变 | 对应游戏的规则测试 |

按实际变更选择入口，不为文档整理跑付费模型或完整演进。共享契约集中测试；游戏测试验证物理和评分，不重复模板字段。恢复覆盖关键提交边界，避免把参数笛卡尔积扩成大量相同场景。权限隔离、进程回收、超时和产物身份检查保留。已有运行沿用冻结实现，本指南用于新运行。
