---
id: S-31-broker-lifecycle
type: S
title: Broker 资源与审计生命周期规约
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
modules:
- sandbox
files:
- corsi/kernel/evaluation/managed.py
- corsi/substrate/sandbox/audit.py
- corsi/substrate/sandbox/client.py
- corsi/harness/transport/acp.py
- corsi/harness/runtime/protocol.py
- corsi/substrate/sandbox/git_workspace.py
- corsi/substrate/execution/supervisor.py
---


# Broker 资源与审计生命周期规约

本规约承接原 [S-10](S-10-managed-execution.md)的容器资源与审计交接，保持原署名。档位与权限见 [S-28](S-28-profiles-and-payloads.md)，机制见 [D](../designs/D-20261114-sandbox/design.md)。

## 1. 身份与操作

控制请求使用绑定 run/execution 的 HMAC 身份。业务操作为 create、start、wait、logs、delete；health 查询能力与就绪状态。没有通用 Engine API 代理。

| 条款 | 条件 | 行为 |
| --- | --- | --- |
| SB-L1 | 同身份同请求重复 create | 核对请求摘要后返回已记录资源；creating 中断状态报告不确定 |
| SB-L2 | 同身份不同请求 | 冲突，不能覆盖原执行 |
| SB-L3 | delete 先于 create 到达 | 保存关闭记录，随后 create 不得启动任务 |
| SB-L4 | 清理已有资源 | 核对 run/execution/task 及角色标签与资源记录，不凭名称推断归属 |
| SB-L5 | Worker 退出后的恢复 | 继续使用原作用域和 Broker 地址，仅补清理/审计，不重跑业务 |

客户端在 create 前通过框架指定目录保存 sandbox-scopes 回执。资源创建意图先持久化，再建立网络、网关和 Task；创建或启动回执丢失时按原身份对账。

## 2. 两个完成点

| 已有事实 | 允许动作 | 仍不成立的结论 |
| --- | --- | --- |
| Worker 已确认结束，cleanup 未确认 | 通过原 Broker 清理并核对所属资源 | 不能启动替代执行 |
| cleanup_confirmed=true，audit_saved 缺失 | 读取并保存原执行 logs 审计 | 不能认为用量已经收齐或正式结算 |
| Broker 明确报告审计缺失 | 保存缺失状态，交计量模块记录 unknown | 不能推导零调用或零消耗 |
| cleanup 与 audit_saved 均完成 | 交给调用方按业务条件恢复 | 不自动代表业务成功或可重试 |

原 Broker 对从未准入的作用域发布清理墓碑，记录无资源和镜像，并拒绝迟到的创建。该证据确认无模型调用。Target 连接被拒绝时，评估核实原执行结束、所有作用域已清理，且每个作用域提供未准入证据或完整且无违规的模型账单，才按原预算重新派发。已回收账单计入原执行，缺失审计的已准入作用域继续视为用量未知。

[reconcile_scopes](../../../corsi/substrate/sandbox/client.py)仅在所属 Worker 已确认停止后调用。Broker 地址变化、清理未确认、审计读取或保存失败时保留阻断；已保存审计可复用，不为补账重发模型请求。

## 3. 错误与有限恢复

logs/delete 对暂时 HTTP 408、429、500、502、503、504 及指定连接异常最多尝试三次。create/start/wait 不因传输不确定自动重发；鉴权失败或非法响应不由这条重试规则恢复。每次连接超时为 15 秒，不能将业务固定 deadline 在重试时重置。

超时、取消、网关故障及控制连接断开都需执行有界收尾；部分成功保留资源身份、已知审计和失败。无法建立所选档位条件时停止任务，不改用 process，也不删除归属未知资源。业务恢复资格归 [S-07](S-07-kernel-runtime.md)。

## 4. Experiment Broker 流结算

Experiment 使用 `corsi-stream-settlement-v1` 能力，客户端在 Task 启动前核对能力。可信镜像和模型许可来自 `corsi/substrate/sandbox/broker.yaml`；本次调用自己的轮数与输出上限仍参与校验。

Task 结束后最多进行 30 秒的有界结算，回收已经派发请求的事实，不延长原回答 deadline、不新增请求、不接纳迟到答案。取消或结算到期保留 unsettled/target_exit 与清理义务。流式配置固定在载荷中，协议校验不完整时保留失败回执，不自动补发或填零。

> 注：旧版 `experiment_broker.py`、`broker_task.py` 与 `local_broker.py` 已随统一 ACP 架构退役，本规约中旧 Broker 生命周期条款仅作历史归档对照。

当前统一传输与运行时生命周期由 [ACP 传输](../../../corsi/harness/transport/acp.py)、[RuntimeProvider](../../../corsi/harness/runtime/protocol.py) 与 [沙箱 Agent Target](../../../corsi/adapters/target/sandbox_agent.py) 维护；本规约不改变主动安装、下载或真实模型调用的授权范围。

### Git 工作区能力

以下 Broker 约束适用于历史受管任务。当前本地 ACP 路径按[工作区与评分契约](S-38-swebench.md)独立核对归档、导出补丁并标记用量来源。

历史 Git 工作区调用要求 Broker 提供 `task_workspace_v1`，并使用含所选 Harness 工作区入口的 Task 镜像。Broker 从 `CORSI_GIT_WORKSPACE_ARTIFACTS` 指定的受信工件存储核对回执和摘要，只读挂载工作区归档。沿用旧部署时也可从 `CORSI_SWEBENCH_WORKSPACE_ARTIFACTS` 查找受信工件。两个目录均配置时，优先使用当前配置，工件回执缺失时查询旧目录。Task 在自己的运行目录准备可写副本。[工作区与评分契约](S-38-swebench.md)

Harness 的工作区回调解释后端原生终态。Broker 确认容器回收与可信网关审计，并核对本次应回收的产物。补丁导出错误按失败保留。工作区的停止原因归档为 `workspace_stop`。

### 可信模型流传输

`upstream_stream` 是 Task/Worker 的 Chat Completions 可选布尔项，Task 使用它必须启用可信模型网关。上游请求 `stream_options.include_usage`；网关将文本、reasoning 和工具调用交接为下游约定的回执。合法 finish_reason、DONE 和完整非负的终止用量分别核验；缺失、HTTP 错误或协议截断保留失败回执，不自动重发或填零。诊断仅保留安全枚举 error_kind/error_stage、已获得的状态码、响应字节与耗时，不包含端点、凭据和原响应正文。

### 本地 Broker 与旧运行

本地 Broker 使用 Docker CLI 选择的 Linux amd64/arm64 Engine，启动时核对挂载 socket 对应的 Engine ID。凭据目录只读交给 Broker，持久状态使用命名卷；Windows 检查凭据 ACL，Linux/macOS 检查属主及权限。凭据文件要求单链接普通文件，Broker 专属目录禁止符号链接。就绪探测对缺失身份密钥返回待准备，对无效密钥拒绝，探测本身不创建准备锁。

旧直接 socket 路径不因此获得 Broker 保证；当前沙箱不回退旧路径。旧运行缺少归属证据时，不伪造资源标签或清理回执。清理只恢复资源、结果与审计交接，不恢复容器内调用栈。必要事实包括固定请求摘要、镜像 ID、实际档位、资源标签/ID、状态时间、退出状态、审计引用与残留。

### 容器资源与角色策略

`create` 可携带 `container_resources`、`model_request_timeout` 和 `model_roles`。Broker 校验部署上限后才创建 Task，并在回执中提供有效规格。省略容器规格时沿用内存和进程数默认值与部署约束。请求截止时间继续由 Task 生命周期执行。

需显式资源和角色能力的运行通过 `health` 验证 `task_resources_v1` 和 `model_role_policy_v1`。网关只执行请求已声明且部署批准的角色绑定。角色省略 `upstream` 时使用 Task 默认上游，声明别名时使用部署配置的模型、地址和凭据。角色可指定 `temperature`，随 Task 已选的 Chat Completions、Responses 或 Messages 协议发送。部署凭据仅供网关使用。显式上游或采样参数要求 `model_role_upstreams_v1`。一次物理请求在派发前占用共享额度，有角色子额度时同时占用该角色额度。网关回执区分额度耗尽与上游超时，Task 回执区分执行到期、OOM 和非零退出。

共享额度仍可用时，角色子额度拒绝返回 HTTP 429、`model_role_call_budget` 和 `model_role`。网关在 `role_budget_rejections` 中按角色累记原因和次数，被拒请求不进入物理调用计量。只在共享额度用尽且拒绝请求时设置 `budget_exhausted`，具名角色策略同时在 `task_budget_rejections` 记录请求角色和次数。角色用量根据网关实际派发的模型与角色归档。适配器交付成功输出与编辑工作区时保留角色拒绝明细。

### 执行产物

自动 Broker 可从 `CORSI_BROKER_ROLE_UPSTREAMS_FILE` 指定的 YAML 加载角色别名、模型地址和凭据环境变量名；未设文件时兼容原环境映射。

具备 `execution_artifacts_v1` 的 Broker 接受 `execution_artifacts` 映射。每次执行采集合并日志和最多八个相对于 `/tmp/task` 的普通文件，单项默认保留开头最多 64 MiB。运行与部署的产物限额接受字节数或正整数乘积，解析后按字节校验。部署可以设置 `CORSI_BROKER_MAX_ARTIFACT_BYTES`，Target 可通过 `max_artifact_bytes` 申请部署额度内的单项字节上限。显式申请要求 Broker 提供 `artifact_size_limit_v1`，超出部署额度的申请在派发前拒绝。产物超过留存上限时，清单记录原始长度、保留长度、保留前缀的摘要及原因 `size_limit`。可选产物截断可随成功结果归档。内联日志、文件及消息保护继续使用既有传输上限。Broker 在启动 Task 前连接输出流。采集连接中断时清单报告已保留的日志前缀。缺失、截断、执行中断及留存过期分别记录。必需文件证据不完整时，该次评测不得标为完整。

`artifact` 使用既有执行身份认证，单次读取最多 1 MiB。确认资源清理后仍可重试下载。归档校验长度和摘要并发布私有清单后，客户端调用 `release_artifacts`。Broker 创建执行时固定留存期，资源清理确认后开始计时，缺少客户端确认时在到期后清除副本。默认 24 小时，可在外部 Broker 的 `sandbox.artifact_retention_seconds` 设置，也可通过 `CORSI_BROKER_ARTIFACT_RETENTION_SECONDS` 覆盖。旧执行缺少固定留存期时使用 24 小时。清理已经确认的旧执行沿用当时记录的清理时间。已提交评测引用永久清单和已发布文件，Archive 按记录 ID、路径及字节范围读取。摘要用于内容校验，访问资格由记录关联和授权控制。

### 编辑 Worker 历史查询

`worker_history_v1` 仅允许显式绑定的 LiteAgent 容器编辑执行。为 NativeOptimize 启用该查询时，本地和外部 Broker 都须在运行准备阶段通过能力核对。Broker 以现有执行身份认证，核对正在运行的 Task 归属、固定路径和请求序号。单次请求最多 16 KiB，响应最多 128 KiB。响应先写入内容再发布就绪标记，已发布响应可按原序号重试。查询由调用侧通过既有 HistoryService 处理。快照查询返回当前 Scope 可读路径或脱敏文本，执行证据查询返回 Benchmark 显式发布的 Train 文本页。编辑 Worker 仍通过有界 mailbox 消费响应，归档目录和 Broker 凭据留在受信宿主。

### 外部 Target 原始容器任务

Target 类可通过 `broker_requirements(config)` 声明 `container_image`、`gateway_binding`、`max_calls` 和适用于原始 Chat Task 的附加能力。组件检查验证声明并冻结在既有组件身份记录中。外部部署的 `health` 需提供 `external_tasks_v1`、镜像许可及所选网关额度。缺能力或镜像许可时不派发。原始 Task 的 `max_calls` 由 Broker 依据网关配置校验并由可信网关执行。注册 Harness 继续沿用自己的载荷和预算。

## 5. 验证入口

旧版 Broker 生命周期测试（`test_sandbox_broker.py`、`test_sandbox_audit_recovery.py`、`test_control_retry.py`、`test_experiment_broker.py`）已随 Legacy Broker 退役。当前统一 ACP 传输与运行时验证见：

| 检查 | 入口 |
| --- | --- |
| 运行时生命周期与隔离 | [test_runtime_providers.py](../../../tests/unit_tests/harness/runtime/test_runtime_providers.py) |
| ACP 命令传输与取消回收 | [test_command_transport.py](../../../tests/unit_tests/harness/transport/test_command_transport.py) |
| 零 `corsi` 容器 MCP 中继 | [test_mcp_relay.py](../../../tests/unit_tests/substrate/sandbox/test_mcp_relay.py) |

真实 Docker 与模型传输验收须单独注明环境和实际执行范围。
