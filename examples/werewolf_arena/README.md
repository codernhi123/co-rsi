# 六人狼人杀 Harness 优化

默认阵容为 2 Jiuwen、2 Mini、2 Codex，每个框架各有证据推理、策略规划两个独立 Harness。角色为 2 狼人、1 预言家、1 守卫、2 村民。守卫可自守，但不能连续两晚守同一人；保护抵消狼刀。预言家夜间死亡不获得查验，死亡不翻牌，平票复投一次，再平票不放逐，狼数不少于好人数即狼胜。

## 会话与优化角色

每个玩家每局创建一个独立连续会话，后续决策延续自己的原生对话历史。Jiuwen 使用平台原生 session ID、持久化历史和回执；Mini 使用内置运行时的完整 user/assistant 历史；Codex 使用平台固定版本的官方 Codex SDK 原生 thread，独立 CODEX_HOME。文本决策复用平台 Responses 网关，移除模型工具声明并在转发给原生运行时之前拒绝工具调用。

Jiuwen 与 Codex 的活跃会话数据放在容器本地临时目录，局终清理；每轮审计、历史计数和进程回执仍归档。不要把原生会话目录放到 Windows 挂载盘。使用本案例 Dockerfile 预编译的 Jiuwen 运行包镜像，避免每次回答和检查点查询重复冷编译；120 秒决策限时继续覆盖准备、回答及历史核验。

正式归档 `/out/run` 也使用独立 Docker 命名卷：进程受管调度会持久化准入锁、PID 身份和停止回执，不能只把玩家数据库移出 Windows 挂载盘。`run-experiment.ps1` 在主机 `logs/<name>/launch.json` 留启动信息，完整归档保存在 `<name>-archive` 卷中，RSI Lab 通过所属容器读取。容器与卷需共同保留，不能只保留主机日志目录。

会话连续不要求操作系统 PID 相同：Jiuwen 和 Mini 可以跨进程续接同一对话，Codex 保留同一官方 SDK thread。此改造尚未提供三个框架都保持固定 PID 的能力，也未测量真实模型加速倍数。

玩家只具有文本决策能力，无文件工具。会话按对局与座位隔离，局终关闭并保存生命周期记录。失败或取消的会话禁止自动重建。修改 Harness 的 Worker 在独立会话/工作目录运行，不接收任何玩家 session ID、目录、缓存。优化器可以读取显式交付的已结束游戏记录，并提交完整中间文件，继续修改后再交最终版本。

## 配方与评分

`corsi/adapters/benchmark/games/werewolf/context/` 提供阵容和规则，`seed/context/` 提供六个优化目标和优化器设置。配方从 `seed/agents/` 读取初始 Harness，并将只读游戏材料纳入同一快照。`recipe-container.yaml` 绑定通用 `artifact_group` 与 `artifact_single_agent`；游戏规则不进入通用算子。

默认每阵容评估 6 局，完整轮转六个座位，使每方向覆盖 2 次狼人、1 次预言家、1 次守卫、2 次村民。父子共享本轮计划，仅替换被测角色。狼人/好人胜率等权平均，严格提升才晋升，平局进入分母。默认 rollout 并发 4、优化并发 6，分别配置；最多每轮 6 局基线 + 6×6 局候选评估，共 42 局，实际取决于提交情况。

每个方向只可修改自己的 `agents/<id>/harness.json`。配方按 `seed/context/task.json` 将六份产品与各自的目标文件绑定。运行时从 Benchmark 加入只读规则、玩家接口与本地探测工具。已完成的受管运行可使用 `corsi run --resume` 恢复。

## 运行

RSI Lab：Harness 优化 → 狼人杀 · 六人 Harness 群体优化。也可使用 `python -m examples.werewolf_arena.cli serve --output logs/werewolf-preview` 预览或 `run-experiment.ps1 -Games 6` 启动独立运行。真实启动前核对镜像、资源和模型预算；Codex 需要 Responses，Jiuwen/Mini 需要 Chat Completions。仅有现有 Chat 接口配置不足以证明 Codex 实网可用。

旧八人实验仍使用各自冻结源码、配置和归档，新规则必须新建运行目录。源码裁判保留显式八人旧角色输入的回归支持，默认入口为六人守卫局。

## 已验证范围

三个后端均使用本地 HTTP 模型替身验证连续历史及玩家隔离；六人轮换、守卫规则、公开/私有观察、通用群体晋升与恢复通过定向测试。已完成一轮正式模型实验：6局基线及6个候选各6局，共42局，两个候选晋升；仍存在少量Jiuwen超时、解析或失效会话故障，以及部分用量缺失，不能视为完全稳定。每候选6局的胜率结果需后续复测。

## 候选共享4路与增量观察

候选通过Filter后，全部候选对局交给现有平台Coordinator，共享同一个4路rollout上限。每个候选仍有独立评估ID、6局轮转、评分及Gate；优化并发仍为6。基线在优化前独立完成。候选评分后、Gate前中断，恢复复用已提交报告和对局。

每个玩家的新用户消息只追加新可见事件与当前动作状态，旧静态信息保留在本局会话历史。prepare仍能读取历史窗口及全部未送达事件；自定义事件schema保留全量。规则协议只放在系统指令，非发言阶段要求目标与简短记忆，发言软建议80字，合法上限仍为600字；不新增token硬上限。

本地验证完成18局preview，Target并发峰值4且不同候选实际重叠，评分后中断恢复没有重跑已完成对局。实际本地模型请求中第二条新增用户消息从全量对照2366字符降至308字符；这不是整个原生请求的token或耗时降幅。正式实网一轮已完成，不能将上述字符缩减比例解释为实网加速或胜率提升的因果证据。

当前提交版默认提供免容器 `os_light` 入口 `recipe-local.yaml`（使用内置 `LiteAgent`，Node.js 24 随 CO-RSI 安装，无需 Docker，直接通过 `corsi prepare/run --recipe examples/werewolf_arena/recipe-local.yaml` 或 RSI Lab 启动）。`recipe-container.yaml`（配套 `docker/Dockerfile`）提供容器强隔离三后端模式（需要已配置的 Jiuwen 与官方 Codex SDK 0.172.0，运行条件标识为 `official-codex-v3`）；旧 Python-core 版本的 42 局实验仅属于原冻结源码，不作为新版官方 SDK 的实网胜率证据。
