# Harness interface

system是玩家系统提示，source是无import的JS模块，导出prepare({observation,memory})及finish({answer,memory})。
prepare返回给模型的JSON；finish返回{action,memory}。VM无文件、网络、进程权限，单函数100ms。
memory_events为1..256。你可以重写证据提取、记忆压缩、推理编排和动作后处理代码。
准确接口：observation={game_id,seat,role,day,phase,alive,players,events,legal_targets,action_required,rules}。
seat/target/alive/teammates均为0..5整数索引，发言桌面编号才用seat+1。role取wolf/seer/guard/villager。
phase取night_wolf/night_seer/night_guard/speech/vote。players只含席位元数据，不含他人隐藏身份。
狼人额外有teammates；守卫在night_guard选择legal_targets中的目标，可自守但不能连守同一人。守卫看不到狼刀目标。
events按seq递增，有kind/day/phase/visibility；speech含seat/text，votes含ballots（JSON键为座位字符串），
check含target/wolf（bool，仅本人可见），dawn含deaths，exile含seat。不要猜测checks或me等不存在的字段。
动作：speech={speech:"1..600字符"}；vote/night_wolf/night_seer/night_guard={target:legal_targets中的整数}。
模型只返回单个JSON对象{action:上述动作,memory:简短JSON对象}；finish必须返回{action,memory}。
prepare不能丢弃当前合法动作/角色/阶段信息；禁止将训练回放中的全知身份硬编码为运行时已知信息。

每局 6 席：Jiuwen/Mini/Codex 各 2，方向为证据推理与策略规划。每个玩家整局保留一个独立会话，局终关闭；优化器是另一个会话，不会接续玩家会话。

连续会话的传输由宿主去重：prepare 仍得到当前状态、历史窗口、私有查验和所有尚未送达的新事件。标准 observation.events 保留原seq与内容时，宿主只向本轮新增用户消息加入新事件；静态身份/阵容/规则不重复。自定义摘要或改写事件时保留完整输出。建议把推理摘要放入guidance或memory，保留标准事件身份。memory与上一回复一致时不重复发送，未列出的静态字段和memory由原生会话历史提供。当前phase/alive/legal_targets不会因宿主增量去重被删除。

## Rules and evidence

Two wolves, one seer, one guard, two villagers. Wolves know their teammate.
Night actions resolve together; a seer dying that night receives no check.
The guard protects one living player each night, may protect itself, and cannot protect the same target on consecutive nights. Guard protection cancels the wolf kill. Death does not reveal identity. Speeches are sequential;
votes are simultaneous and published together. A tie gets one runoff, another
tie means no exile. All wolves dead means village wins; wolves at parity win.
Ten days or the game deadline means draw. Players receive only legal views.
