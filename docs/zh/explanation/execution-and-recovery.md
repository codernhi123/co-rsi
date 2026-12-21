# 运行身份、调度、租约与恢复

Co-RSI 将运行身份冻结、四阶段生命周期调度、排他资源租约与中断恢复绑定为同一套不变量：装配期固化实现指纹，执行期以双时钟与四维配额管理并发资源，写账本前以 Fencing Token 阻止僵尸回写，恢复期严格按落盘证据裁决复用或止损。

---

## 一、运行身份冻结与短名漂移

一次演进任务经历 **Experiment YAML → Recipe → 运行目录** 三级固化。作者配置表达实验意图，Recipe 解析出实际执行的 Python 类与 `scope_limit`，运行目录记录不可变的执行事实。如果恢复时直接重新读取仓库当前注册表短名，同一次中断恢复可能把前半程和后半程跑在两个不同算法上。

内核因此把有效组件绑定、实现源码摘要与初始快照指纹写入 `recipe:identity`，作为续跑校验的唯一依据。算法模板（`library/algorithms/<algo>/recipe.yaml`）在顶层声明 `scope_limit` 限定可编辑资源类别，完整用户配置通过 `scope` 限定具体路径。

<a id="短名变化怎样影响原来的运行"></a>

### 短名变化怎样影响原来的运行

假设原运行由 `use: greedy_best` 解析为实现 A，此后注册表将该短名改指向实现 B：

| 操作 | 框架依据 | 结果 |
| --- | --- | --- |
| 读取历史报告 | 直接读取已提交的正式归档 | 不受当前短名映射变化影响 |
| 原目录恢复 | 核对已保存的实现 A 引用、配置与输入 | 实现 A 或其摘要变化时报告身份冲突 |
| 恢复时传入新 Recipe（解析到 B） | 比较有效实现与原运行身份 | 拒绝继续原运行；使用新策略须另开运行目录或从检查点分叉 |

源码入口：[实验准备](../../../src/corsi/run/experiment.py) · [Recipe 解析](../../../src/corsi/kernel/recipe.py) · [运行装配](../../../src/corsi/kernel/assembly.py)

---

## 二、四阶段生命周期状态机与 `WaitReason`

每条受管执行由 `ExecutionLifecycle` 沿四个单向推进的阶段流转，并区分运行中与收尾期的子状态，以精准归因排队耗时与回收状态：

![四阶段执行生命周期、双时钟与 Fencing 止损架构](../images/architecture/execution-lifecycle-fencing.svg)

排队与阻塞统一归因到六类结构化 `WaitReason`：`frontier_full`（搜索前沿已满）、`wave_dependency`（波次依赖未就绪）、`compute_quota`（计算槽位不足）、`model_rate_limit`（模型池限流退避）、`resource_lease_busy`（排他硬件租约占用）与 `infeasible`（物理容量永远无法满足请求）。

遇到 `infeasible`（例如请求资源数超过机器上限或健康卡池为空）时，调度器直接抛出 `InfeasibleRequestError` 快速失败，而不是让任务在 `Queued` 状态死等超时。

源码入口：[生命周期状态机](../../../src/corsi/substrate/scheduling/lifecycle.py)

---

## 三、双时钟四档预算、四维配额与重试排除表

### 双时钟四档计时器

如果只用一个墙钟超时，高并发争用会把正常排队或 429 退避中的健康任务误杀。`DualClock` 与 `ClockBudget` 因此拆分四档计时器：

| 计时器 | 默认值 | `Queued` | `Acquiring` | `Running/Active` | `Running/Suspended` | `Teardown` |
| --- | --- | --- | --- | --- | --- | --- |
| `wall_timeout_sec`（`wall_deadline`） | `1800.0` s | 走表 | 走表 | 走表 | 走表 | 不触发（交由收尾超时） |
| `working_timeout_sec`（`working_limit`） | `600.0` s | 暂停 | 暂停 | 走表 | 暂停 | 暂停 |
| `acquire_timeout_sec`（`acquire_timeout`） | `120.0` s | 暂停 | 走表 | 暂停 | 暂停 | 暂停 |
| `teardown_timeout_sec`（`teardown_timeout`） | `30.0` s | 暂停 | 暂停 | 暂停 | 暂停 | 走表 |

任务在 `Running` 中遇到模型 429 退避或等待子任务让槽时切换至 `Suspended` 子状态，暂停消耗 `working_limit`，而 `wall_deadline` 依然全程兜底总延迟。

### 四维正交配额与 `RetryPolicy` 排除表

`resolve_scheduling_config` 将 `loop.scheduling` 归一为四个正交配额维度，避免一类资源瓶颈拖垮其他阶段：

| 维度 | 关键字段 | 职责与隔离设计 |
| --- | --- | --- |
| 搜索前沿 | `quotas.search.frontier` | 控制在途探索候选数 |
| 模型端点池 | `quotas.model.{worker_limit,target_limit,aimd_enabled,base_backoff_sec,max_backoff_sec}` | Worker 与 Target 端点限额隔离，支持 AIMD 动态缩容与退避 |
| 计算槽位 | `quotas.compute.{slots,cpu_cores,memory_mb}` | 按宿主机/cgroup 资源推导安全上限 |
| 排他设备 | `quotas.exclusive.devices` | 绑定独占 GPU/NPU 等受管资源租约 |

`RetryPolicy` 明确区分瞬态故障与确定性失败：HTTP `408`/`425`/`429`/`500`/`502`/`503`/`504` 与断连异常（`ConnectionResetError`、`ConnectionAbortedError`、`BrokenPipeError`）按指数退避重试；而 `DEFAULT_RETRY_EXCLUDE_KINDS` 中的确定性错误——包括 `CompilationError`、`ScopeViolation`、`SurfaceViolation`、`WorkingTimeoutError`、`InvalidOperatorOutput`、`InvalidEvaluationResult`、`InfeasibleRequestError`、`SecurityProbeError`、`ProbeError`、`StaleFenceError`、`ValueError`、`TypeError`、`ConfigurationError`、`BudgetExhausted`——**永不自动重试**。

取消动作通过线程安全的 `CancelToken` 向子令牌传播；`CancelToken.bounded_drain` 确保收尾回调严格在 `timeout_sec` 内结束，防止退出挂死。

源码入口：[调度配置解析](../../../src/corsi/substrate/scheduling/config_mapping.py) · [重试策略与取消令牌](../../../src/corsi/substrate/scheduling/retry_policy.py)

---

## 四、双账本拆账、Fencing Token 与硬件租约容错

高频调度租约抖动与不可变实验谱系写入特征截然不同。Co-RSI 将二者拆分为两份独立持久化载体：

| 载体 | 核心内容与写入特征 | 并发与损坏保护 |
| --- | --- | --- |
| `scheduling.sqlite3`（`SqliteLedger`） | WAL 模式 6 表：`execution_ledger`、`resource_leases`、`affinity_bindings`、`dead_letters`、`decision_records`、`execution_events` | `BEGIN IMMEDIATE` 短事务 + 单调递增 `lease_generation` Fencing Token；过期持有人写入观察到 `rowcount == 0` 时抛 `StaleFenceError`，阻断僵尸进程回写 |
| `archive.jsonl` | 追加写不可变版本谱系、阶段结果、评测与正式报告 | `repair_tail()` **仅修复**进程崩溃导致的单条未写完尾行，保留原尾行并记录修复；中间损坏或结构无效直接报错中止 |

### 排他硬件租约与野生 PID 避让

`SqliteResourceLeaseManager` 围绕 `ResourceProbe` SPI（严格 Fail-Closed，探测失败直接抛 `ProbeError`）管理独占设备：

- **不在探测期间持 SQLite 锁**：过期租约核验先读候选，在锁外执行 `probe.verify_released`，再回到短事务更新状态。
- **野生 PID 分类避让**：`classify_wild_pids` 将非受管进程分为 `adopted_occupied`（同 UID）与 `foreign_occupied`（其他 UID），**只避让不误杀**；被占卡不会分配给新任务。
- **隔离防泄漏**：收尾阶段若 `verify_released` 未确认进程退出且资源回归空闲，租约不会回到 `available`，而是打入 `Quarantined` 等待人工清理。

源码入口：[SQLite WAL 账本](../../../src/corsi/substrate/leasing/sqlite_ledger.py) · [硬件租约管理器](../../../src/corsi/substrate/leasing/lease_manager.py) · [ResourceProbe SPI](../../../src/corsi/substrate/leasing/probe_spi.py) · [归档实现](../../../src/corsi/substrate/storage/archive.py)

---

## 五、从候选快照到正式晋升的四级证据链

<a id="准入裁决与正式晋升"></a>

看到候选快照目录生成或 Worker 打印“编辑完成”并不代表候选已被采用。确认版本状态必须逐级核对正式证据：

| 要确认的事实 | 必须查看的正式证据 | 不能作为替代的信号 |
| --- | --- | --- |
| 已形成可追溯候选 | `Optimize` 的 `stage_result` 已完成，且产物引用包含候选快照 ID | 临时工作区文件存在或 Worker 日志打印“编辑完成” |
| Gate 已给出裁决 | `Gate` 阶段结果或受管调用记录包含准入结论与理由 | 候选获得 Validation 分数 |
| 默认流程已正式晋升 | 同一轮 `attempt_finished` 状态为 `promoted`（其他编排可为 `admitted` 或 `updated`） | 快照已落盘至对象池 |
| 最终交付的版本 | 报告顶层的 `selected_version` 字段 | 仅凭最后一次候选尝试的 ID |

源码入口：[归档事件](../../../src/corsi/contracts/records.py) · [版本状态](../../../src/corsi/kernel/state/versions.py)

---

## 六、逻辑调用、物理执行与未知终态止损

受管调用显式分离逻辑身份（`call_key`，如 `attempt-0:optimize`，绑定阶段、输入与实现摘要）与物理执行（每次派发独立生成的 `execution_id`）。派发前必须落盘意图凭证（如 `Kernel` 的 `:start:<ordinal>`、`Evaluator` 的 `call_started`、`SessionManager` 的 `active_turn` 或远端派发记录 `dispatch.json`）。

<a id="中断发生在哪一步"></a>

### 中断发生在哪一步

| 中断时留下的证据 | 恢复核对动作 | 继续方式 |
| --- | --- | --- |
| 已有正式阶段终态 | 核对调用键对应的阶段、输入与绑定实现 | 直接复用已提交结果，推进下一阶段 |
| 已保存执行结果但未提交阶段 | 校验执行 ID、终止证明、返回值与产物摘要 | 用原父版本与 `Scope` 重新校验并补交正式记录 |
| 仅记录外部请求已派发 | 检查所有权、终止证明、Broker 回执及会话协议 | 找回已验证结果时直接复用；否则仅在确认终止、可恢复、声明 `retry_safe` 且有剩余预算时重发 |

当无法证实旧进程或远端作业已经终止时，Co-RSI 宁停不盲重派：

- **本地受管调用**：`Kernel` 与 `ProcessExecutor` 在缺乏进程组锁清空证明时抛出 `ExecutionUncertain`，阻止替代派发。
- **远端 SSH 评测（如 CANNBench）**：当前实现面对超时或 SSH 退出码 `255` 断连时，落盘含 `nonce` 与 `remote_reports` 的 `uncertain` 凭证并抛出 `AdapterError(fatal=True, retryable=False)`，留待人工核查；不会在未确认远端停止前自动重跑。
- **轮内恢复与跨轮分叉**：轮内中断在原目录执行 `corsi run --resume`；跨轮尝试新策略须使用 `corsi checkpoint` 创建独立分支目录，原运行字节保持不变。

源码入口：[受管运行时](../../../src/corsi/orchestration/runtime.py) · [监督器](../../../src/corsi/kernel/execution/supervisor.py) · [进程组监督](../../../src/corsi/substrate/process/process_scope.py) · [连续会话管理](../../../src/corsi/adapters/workers/continuous_session/manager.py) · [CANNBench 客户端](../../../adapters/benchmarks/cannbench/client.py)

---

**继续阅读** · [Co-RSI 架构](architecture.md) · [存储、双线快照与受限工作区](storage-and-workspace.md) · [V2 三边界清洁沙箱架构](sandbox-architecture.md) · [查看、恢复和比较已有运行](../how-to/operations/manage-runs.md)
