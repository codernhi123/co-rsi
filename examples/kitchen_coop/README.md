# 合作厨房

独立实现的 `local-kitchen-v2`，参考 AGX 公开 `rsi-kitchen-3.3` 文档；不是官方引擎，尚无官方轨迹一致性验证。

公开来源（2026-11-30）：[完整规则](https://agx.cool/docs/kitchen.zh.md)、[地图](https://agx.cool/docs/schema/maps/kitchen.html)、[动作 schema](https://agx.cool/docs/schema/kitchen.action.schema.json)、[观察 schema](https://agx.cool/docs/schema/kitchen.observation.schema.json)。`corsi/adapters/benchmark/games/kitchen/context/maps` 保留原始公开地图数据，`PUBLIC_RULES.md` 保留参考说明。引擎和种子策略独立编写，没有复制官方示例策略。地图资料的版权归原作者；未发现其明确开源许可证，本案例不将第三方资料重新声明为本仓许可证。

三关共6300拍，四名厨师同队。统一入口 `act(observation, actionSpace)` 返回 `{action: gameAction}`，测试入口 `python context/probe.py --output <new-directory>`。四个中性身份player_1至player_4共用同一个`context/OBJECTIVE.md`和逐字相同的初始策略、展示元数据。规则、搜索、网络训练和收益规划只作为所有席位相同的可选方法参考；不指定算法、岗位、工作台或signal含义。种子不发送预设signal编码，按当前位置选择可达工作台。身份、可写路径、座位和本人历史可以不同，任务提示与方法要求相同。

四份提案在固定队友、同一任务种子和四次座位轮换下分别评估。以团队faults优先、团队score其次比较；复用通用artifact_group与group_lexicographic，每个Agent相较自己的父本独立判断晋升，同轮可接纳多个改进并按各自目录合并。未晋升尝试与训练轨迹保存在本人历史中，各轮新建隔离Worker并回收UID/进程范围。其他厨师公开状态是合法观察，其他策略和决策记录不可读取。

默认Valid为3个固定世界、每个世界四席轮换；数据集配置、固定种子、自测与展示的共同约定见[统一游戏任务](../../docs/zh/how-to/configure/games.md)。

观察合作分化时结合真实调用轨迹与回放检查分工、交接、争用与信号使用，不能仅凭分数上涨宣称涌现协作。四份代码保持相同也可能形成对称协作；本实验不要求代码或算法必须分化。

正式游戏规则配置为 `{}`，Benchmark仍可通过 `seed_sets` 设置数据集。练习允许300–6300拍片段，不能参与正式准入。本地碰撞兜底投影、进度事件间隔和计算限制的执行方式与官方未证明一致；物理规则的已验证范围见行为测试。播放器为本地2.5D绘制，按记录帧插值播放，页面不会触发新对局。

免容器 `os_light` 默认入口为 `recipe-local.yaml`（Node.js 24 随 CO-RSI 安装，无需 Docker），直接通过 `corsi prepare/run --recipe examples/kitchen_coop/recipe-local.yaml` 或 RSI Lab 启动；容器强隔离入口为 `recipe-container.yaml`（配套 `docker/Dockerfile`，提供 Linux UID/Landlock 多用户隔离）。实验入口 `run.py --rounds N` 会冻结源码并执行doctor、prepare、run、report，凭据通过独立只读环境文件挂载，不进入源码或归档。

## 公开事件还原（v2）

按[官网规则](https://agx.cool/docs/kitchen.zh.md)补齐32类事件的发出位置与负载，包括分组争抢、取放、切配、组合与倒出、烹饪/火势、投掷、清洗、订单和换关。策略观察仅保留最近批次中非belt_move的最后64条；回放保留完整事件流。初始signals为空，0有效，省略即清空；普通操作失败不添加虚构的错误码或成功标志。

切配/清洗进度采用每5次成功use报告一次，25次完成时必报；官网仅说明定期及完成时报告，未公布具体间隔。事件字段按公开schema验证，但未取得官方逐拍轨迹用于比对，不能据此声称完整物理或事件序列一致。

## 单策略四席自博弈 baseline

`run.py --self-play --rounds 10` 使用 `selfplay.yaml`，直接加载 `seeds/self-play/`。
采用通用 `default` 编排、共享策略的隔离 Agent 优化和严格 `simple_hillclimb_gate`，仅维护
`agents/team/policy.js`；正式评估和私有测试均在四个独立JS实例中加载该文件。
各实例根据自己的seat/me行动，可以自行演化分工和通信，不混用旧队友。

任务要求先同条件自行验证再提交；正式晋升比较三个固定Validation种子的平均团队分，
任何厨师fault使该局评分为0。训练seed17；101、211、307、1009仅供Validation/Test，
私有API拒绝这些种子。测试导出候选时也替换四席，并核对四个源码摘要相同。
物理、完整局6300拍、观测/动作及观战UI沿用厨房v2。

## 两种评测协议

`run.py` 默认从 `seeds/team/` 加载四份策略，使用 `kitchen/team`，加 `--self-play` 使用 `kitchen/self-play`。
启动脚本按配方中的 Benchmark 名称和变体准备计划。两套配方将库中的引擎、地图和回放模板冻结为只读 `context/`，案例提供初始策略和优化提示。

团队模式独立加载四个角色的策略文件，并在每个正式留出世界安排席位轮换。
自对弈模式让四个独立的厨师进程加载同一个策略文件。任一厨师故障时，该场的自对弈分数和完成度归零。
正式比赛均跑满 6300 拍。正式任务和赛果都须显式声明与所选变体一致的阵容。此次迁移移除了旧案例导入路径，使用旧路径的运行需要按当前配方重新准备。

两套优化配方均向隔离 JiuwenSwarm Worker 开放 `benchmark_practice`。训练脚本可调用
`corsi.adapters.target.games.client.practice`，两条入口共用宿主预算、留出种子限制和席位反馈规则。
`context/probe.py` 也可在包含完整阵容的导出工作区中手动试跑。
