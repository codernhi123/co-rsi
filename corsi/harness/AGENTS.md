# CO-RSI Harness 适配

本规范适用于 `corsi/harness/` 下的 Harness 实现、资源声明与注册边界。[统一 Target](../adapters/target/agent.py) · [ACP 传输](transport/acp.py) · [运行时](runtime) · [注册表](registry.py) · [范围校验](components.py)

## 候选与资源边界

- **执行时必须读取被评估的候选版本。** `seed/` 仅用于准备初始候选；任何可优化资源都须从 `materialized_dir` 读取并在上游生效，不得回退读取仓内 `seed/`。
- **权限与网络隔离。** 工具从运行时注入配置读取服务地址和凭据；可编辑资源不得扩大网络授权或绕过[组件声明](jiuwenswarm/resources.yaml)及本次实验允许范围。

## 用量、异常与取消回收

- **用量事实禁止臆测补零。** 模型后端通过 `UsageStats` 返回实际可见用量，未知字段保持未知，不得补 `0` 或按字符数估算；`requires_usage=False` 仅放宽校验，不关闭已知用量记录。[用量检查](../substrate/metering/external_usage.py)
- **取消与未知状态处置。** 收到取消时停止新派发、清理本轮进程与容器并传播取消信号；遇到 `ExecutionUncertain` 或归属不明时保留现场与目录，不得降格为 `retryable=True` 或直接删除临时目录。
- **环境选择变更。** 变更环境或依赖解析逻辑时，须验证已有 Recipe 仍能按归档身份加载原 Target 与 Worker。

## 固定内核与源码角色

源码实验使用独立 Target 注册名，准备时绑定固定来源与构建身份；已登记产物丢失或损坏不得静默重建替换。源码 Target 不自动提供 Worker，配方须单独选择修改者；JiuwenSwarm 具体身份与发布契约见[Agent 组件规约](../../../.agents/agent-docs/specs/S-15-agent-components.md#jiuwenswarm-统一-broker-worker-与源码-target)。

## 变更验证

按[全仓测试规范](../../../docs/testing.md)确定可观测断言，从[Harness 专项验证](../../../tests/README.md#harness-专项验证)选择复测入口。
