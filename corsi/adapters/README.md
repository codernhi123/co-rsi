# 内置适配器

CO-RSI 按 Benchmark、Target 和 Worker 三种角色组织内置适配器。正式配方和可导入的组件引用都随 wheel 分发。

| 角色 | 维护位置 | 职责 |
| --- | --- | --- |
| Benchmark | [benchmark/](benchmark/) | 准备公开任务和私有评分资料，计算成绩 |
| Target | [target/](target/) | 执行候选并交回结果，包括 CANNBench、游戏、论文和六种 Harness 的任务入口 |
| Worker | [worker/](worker/) | 调用指定后端处理提问和编辑任务，按后端协议接回已有会话 |

公共任务派发、隔离、工作区交接和检查点管理在 [corsi/adapters/](../corsi/adapters/)；Harness 的 runner、种子和环境声明在 [corsi/harness/](../corsi/harness/)。

新配方使用本目录下的实现路径。六个具体 Worker 的 Python 导入和直接模块引用使用 `corsi.adapters.worker.<后端>`，旧配置中显式填写的 Worker 模块路径需要同步更新。Broker 优先选择镜像内当前入口，旧镜像可沿已登记的历史入口启动。

接入步骤见[开发 CO-RSI](../../docs/zh/how-to/develop-corsi.md)。
