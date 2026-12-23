# 在轮次之间修改运行配置

运行中使用 `corsi hotfix` 提交组件配置修订。当前轮保持原配置，下一轮使用新配置。已有候选、评分、版本关系和产物保留，累计用量与轮次不清零。

```sh
corsi hotfix --output runs/my-experiment --patch patch.yaml --reason "调整优化方向与预算"
corsi hotfix --output runs/my-experiment
```

`--output` 接受 Experiment 根目录或直接 Recipe 运行目录。查询输出包含排队修订和每轮固定的修订编号。并发提交时可传 `--expected-revision N`；当前修订已变化则拒绝，避免覆盖他人的调整。多个待应用修订按提交顺序累积。

## 补丁格式

补丁使用**装配后的 Recipe 字段**，不使用实验顶层 `target.runtime`、`scope` 等入口字段。

```yaml
orchestrator:
  operators:
    optimize:
      config:
        policy:
          objective: 优先消除训练反馈中已经确认的错误
loop:
  max_attempts: 20
  stage_timeout: 900
  total_timeout: 86400
  budget:
    token_limit: 2000000
```

上例适用于 ComponentOptimize；其他实现按自身字段填写（例如 DirectLLMPatch 使用 `config.objective`）。`config` 递归合并当前有效参数；指定 `use` 或 `module`/`name` 时替换完整算子绑定，新实现需提供其所需配置。例如：

```yaml
orchestrator:
  operators:
    select:
      use: latest_accepted
```

提交时校验配置和 Diagnose/Optimize 等接口兼容性；编排器固定的阶段继续受其绑定约束。不能增加或删除角色，不能修改编排算法。方法内部的子配方不通过修改外层算子隐式替换。

## 只替换一个组件

修改 Optimize 后，只有 Optimize 的会话和私有状态切换到新目录；Diagnose、Select 等未修改组件继续使用原状态。修改资源上限不重建算子。切回原配置也是一次新修订，不接回旧会话。

`worker` 修改共享优化 Worker，影响其使用者；`workers.<role>` 单独修改一个角色的 Worker。例如只切换 Optimize 的凭据引用：

```yaml
workers:
  optimize:
    client:
      config:
        api_key_env: OPTIMIZE_API_KEY_V2
```

模型、prompt 和后端参数遵循对应 Worker 或算子的配置接口。新环境变量必须在**运行进程**的环境中可用；运行中另一个终端设置的环境变量不会传入已启动进程。可以预先设置新的变量，或者保留待应用补丁、停止后用新环境恢复。补丁不接受明文 API key。只轮换凭据值、保持原引用时，也可以用新的环境变量名触发明确修订。

## 状态与恢复

框架向算子执行上下文提供 `component_state_dir` 和 `component_revision`。自定义跨轮状态写在该目录中，无需声明是否有状态。内置连续会话目录随组件修订隔离。任意实现若自行使用全局文件、数据库或固定远端会话，需改为使用受管目录或由该身份派生资源名；框架不会扫描或迁移这些私有状态。

轮内中断后，从原目录恢复；该轮仍使用原组件组合，已提交调用继续复用，下一轮才应用等待中的修订。算子模块应保持可加载；替换实现使用新的模块/类，不直接覆盖旧模块源码。本能力不负责 Python 源码在线热加载。

允许修改的 `loop` 字段：`max_attempts`、`stage_timeout`、`stage_overrides`、`max_retries`、`total_timeout`、`scheduling`、`budget.token_limit` 和 `budget.cost_limit`。预算为累计总上限；总时间以原运行开始时间计算。增加轮次时，EpochBatchSampler 按原 seed 和批次继续后续 epoch，不重置采样器；修改采样器本身后则从该组件新采样计划起点开始，历史采样结果仍保留。算法自己的评分调用预算或目标分数仍可提前停止运行。

Worker 容器连接修订使用独立的本地 Broker 策略，需具备现有本地 Docker/Broker 运行条件；Target 继续使用原连接。独立部署的外部 Broker 不会被补丁重新配置。

数据集、Scope、Target、被演进的 Harness、评分条件、价格表和既有产物不能通过热修复修改。已终态运行不能追加修订，需要从已有版本或检查点另开运行。

升级前已启动、且运行代码中没有本功能的进程不会消费热修复请求。需要先使用包含本功能的运行代码恢复；若运行冻结了旧源码，则从已有候选或检查点另开运行。

需要自动监视停滞或异常并提交受限的小范围修订时，见 [Meta Agent](monitor-with-meta-agent.md)。

Python 读者可用 `corsi.application.hotfix.configuration(RUN, revisions=inspect(RUN)["revisions"])` 在已读取的修订水位解析有效配置。`preview(RUN, PATCH, expected_revision=N)` 返回同一水位的 `before`、`after` 和规范化 `changes`，不发布请求或 Archive 记录；它可能创建控制锁。预览不预留修订，实际提交仍须使用 `submit(..., expected_revision=N)`，并接受终态和并发修订校验。
