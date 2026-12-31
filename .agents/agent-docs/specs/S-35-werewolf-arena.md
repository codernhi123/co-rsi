---
title: 六席三框架狼人杀 Harness 场景规约
author: guoyork
author_email: yongkang_guo@pku.edu.cn
type: S
id: S-35-werewolf-arena
modules:
- werewolf-arena
files:
- corsi/adapters/benchmark/games/werewolf/context/game/game.py
- corsi/adapters/benchmark/games/werewolf/context/game/harness.py
- corsi/adapters/benchmark/games/werewolf/context/game/players.py
- examples/werewolf_arena/src/arena.py
- examples/werewolf_arena/src/optimize.py
- examples/werewolf_arena/src/server.py
---


# 六席三框架狼人杀 Harness 场景规约

模块机制与相邻边界见[Design](../designs/D-20261123-werewolf-arena/design.md)。

## 范围

默认场景为六人守卫局，复用 artifact_group、artifact_single_agent 和 group_lexicographic。游戏规则、身份和本地探测工具由 corsi/adapters/benchmark/games/werewolf/context 提供。各方向的起始 Harness、目标与优化器设置位于 examples/werewolf_arena/seed。旧八人冻结运行使用原源码与原配方；不得将新规则套进原运行恢复。

## 不变量

- W01：默认 2 Jiuwen、2 Mini、2 Codex，各框架有证据推理、策略规划两个目标 Harness。玩家仅见自身身份、合法目标、私有查验和公开记录；狼额外知队友。夜间角色、行动者和私有动作不泄漏公开视图。
- W02：每个玩家一局内使用同一连续 session；下一局重新创建。Jiuwen 使用原生 session ID 和历史回执，Mini 使用内置运行时完整 user/assistant 历史，Codex 使用官方 SDK 的原生thread与私有CODEX_HOME。原生会话可跨子进程续接，不承诺固定 PID。
- W03：玩家与 Harness 优化 Worker 的会话、工作目录和生命周期相互独立。玩家没有文件工具；优化 Worker 只能接收显式训练材料，不能取得或接续玩家 session ID、缓存或目录。历史游戏记录不包含会话状态。
- W04：默认角色 2狼、1预言家、1守卫、2村民。守卫可自守，不能连续两夜守同一人；守护抵消狼刀。死亡预言家不获得当夜查验。死亡不翻牌，平票复投一次，再平票不放逐。
- W05：狼全灭为好人胜，狼数不少于好人数为狼胜；10昼夜或游戏限时为平局。单次非法动作保留故障并合法回退；传输失败/取消使会话禁止继续派发，不能静默建立替代 session。清理不确定必须传播停止，不能当作普通游戏故障。
- W06：正式轮转计划局数为座位数的正整数倍，默认6局，每席覆盖六座位及2狼、1预言家、1守卫、2村民。父子共享本轮计划，仅替换被测角色，本轮结束统一组合晋升。
- W07：两阵营胜率等权，权重由本轮角色数计算；平局作为非胜进入分母。完整评测严格提升才晋升，持平保留父本。局数改变必须新建运行；不混用旧八人分数。
- W08：rollout_workers 与 optimization_workers 分开配置，默认4与6；优化器支持完整中间文件提交。资源限额由运行容器控制，模板不代表已进行真实模型实验。

## 会话与动作接口

守卫 night_guard 使用 {target: 合法座位整数}，索引0..5；发言使用 {speech: 字符串}；其余选择行动使用target。守卫只能从legal_targets选择，不能得知狼刀目标。公开投票仍统一提交后公开。

每个 Player 持有私有 Conversation，在 arena.play 的 finally 中关闭所有玩家。已关闭或失败的 Conversation 禁止再次调用。MiniConversation.ask / CodexConversation.ask 均串行推进同一所有者；Jiuwen 复用平台连续驱动并验证 session ID 和原生消息数。

Codex 玩家复用固定官方SDK的原生thread和循环，使用独立目录及私有CODEX_HOME；复用平台Responses网关强制文本边界，不向模型提供工具，并在模型工具事件到达原生运行时之前拒绝。关闭/取消同时关闭SDK进程与网关，状态不确定时传播ExecutionUncertain。Codex 需要 Responses 接口；Jiuwen/Mini 使用 Chat Completions。配置存在不代表已经验证实网接口兼容。

## 配方和迁移

RSI Lab 按 optimization_object: harness 展示「狼人杀 · 六人 Harness 群体优化」。正式包中的 `examples/werewolf_arena/seed/context/task.json` 声明六个可编辑产品。本机配方 `examples/werewolf_arena/recipe-local.yaml` 和容器配方 `examples/werewolf_arena/recipe-container.yaml` 均绑定六个优化 Worker，并将游戏材料声明为只读。配方在准备时把游戏材料与六个种子 Harness 捕获到同一初始快照。

本次替代 D-20261123-1607-werewolf-harness 的八席阵容与单次独立玩家调用部分；游戏可见性、文件Scope、严格晋升与中间产物机制继续有效。用户明确要求直接开发，不新增或伪造设计批准。
## 玩家增量观察与表达

ContextDelivery 只压缩新增用户消息，原生会话仍保留历史。prepare 接收历史窗口、所有尚未送达的可见事件及私有查验；memory_events 不能掩盖尚未送达的事件。标准事件以seq和原始可见内容核对后去重；未成功调用不推进游标。标准观察中的静态game_id/seat/role/players/rules/teammates未变化时省略，动态字段不因增量传输被删除。上一回复memory与当前prepare输出一致时不重复发送。自定义摘要或改写事件schema保留完整输出，标注full_custom，不擅自删改候选语义。

协议放在会话系统指令中，不在每条用户消息重复。非发言阶段要求最终target与简短memory；发言软建议80字以内，合法上限仍为600字。context_delivery审计记录本条新增消息字符数、全量对照字符数和送达事件数，不能当作整条模型请求或真实token账单。

六人候选集合共享4路正式rollout，优化并发保持6。每候选6局和胜率Gate不变；语句简洁要求的实网胜率影响尚需真实试验验证。

Jiuwen活跃原生会话及workspace在每玩家独立的容器本地临时目录中，避免Windows归档挂载的高频IO；每轮回执、历史计数及审计留在正式证据目录，局终清理临时状态。运行镜像预编译固定源码的运行包及依赖，-B仍读取受信镜像缓存。120秒决策总期限包含准备、回答及前后历史核验；失败后继续禁止自动新建会话。

容器运行的正式归档/out/run使用独立Linux命名卷，受管进程准入锁、pending/PID身份与结束确认随归档保存；不关闭CORSI_EXECUTION_SCOPES来规避IO。主机logs保留启动元数据，RSI Lab通过所属容器读取完整归档，保留归档时必须保留卷。新存储配置使用新目录，不原地迁移已有冻结运行。

官方Codex接入的runtime_id为werewolf-six-guard-official-codex-v3；旧Python-core运行保留其冻结源码与条件，不把42局历史结果移记为新版实网证据。

## 统一游戏归档

狼人杀 Target 现通过 WerewolfGame 与共用 GameTarget 发布身份、摘要和完整标记；preview 用于离线协议验证，native 保持三后端受管调用与用量。回放与其他游戏遵循[S-36](S-36-games.md)，不改写旧冻结运行。
