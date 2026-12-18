# 内置适配器

CO-RSI 按 Benchmark、Target、Worker 和 Trainer 四种角色组织内置适配器，并通过 `shared/` 提供跨角色公共工具。正式配方和可导入的组件引用都随 wheel 分发。

| 角色 | 维护位置 | 职责 |
| --- | --- | --- |
| Benchmark | [benchmarks/](benchmarks/) | 准备公开任务和私有评分资料，计算成绩 |
| Target | [targets/](targets/) | 执行候选并交回结果，包括 CANNBench、游戏、论文和六种 Harness 的任务入口 |
| Worker | [workers/](workers/) | 调用指定后端处理提问和编辑任务，按后端协议接回已有会话 |
| Trainer | [trainers/](trainers/) | 接入具体外部模型训练/微调后端（如 SFT/RL/Merge），实现 `TrainerAdapter` 协议并产出 `ModelRef` |

跨适配器复用的公共辅助（如远程任务投递）放在 [shared/](shared/)；公共任务派发、隔离、工作区交接、Trainer 基类与检查点管理在 [src/corsi/adapters/](../src/corsi/adapters/)；Harness 的 runner、种子和环境声明在 [src/corsi/agents/](../src/corsi/agents/)。

约束边界：`src/corsi/` 属于框架核心与公共契约层，禁止新增对顶层 `adapters.*` 具体后端实现的反向引用；第三方或专用外部 Trainer 统一落在 `adapters/trainers/<backend>/`。

新配方使用本目录下的实现路径。六个具体 Worker 的 Python 导入和直接模块引用使用 `adapters.workers.<后端>`，旧配置中显式填写的 Worker 模块路径需要同步更新。Broker 优先选择镜像内当前入口，旧镜像可沿已登记的历史入口启动。

接入步骤见[开发 CO-RSI](../docs/zh/how-to/develop-corsi.md)。
