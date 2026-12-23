---
title: 统一运行事件与观测规约
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: S
id: S-14-runtime-logging
modules:
- observability
files:
- corsi/substrate/telemetry/runtime_logging.py
- corsi/substrate/telemetry/log_redaction.py
- corsi/substrate/execution/output_capture.py
- corsi/substrate/execution/supervisor.py
- corsi/kernel/assembly.py
- corsi/cli/main.py
- corsi/substrate/storage/run_events.py
- corsi/substrate/telemetry/observation_stream.py
- corsi/kernel/dispatch/worker_model.py
- corsi/kernel/runtime.py
- corsi/kernel/dispatch/worker_events.py
- tests/unit_tests/kernel/test_worker_events.py
---


# 统一运行事件与观测规约

本规约定义运行过程日志、SDK 日志和受管进程输出的归属、追加、脱敏及失败行为。正式事实和阶段产物保持原有幂等提交语义，日志用于观察完整执行过程。新增日志契约已确认，接入方案见[运行日志设计（当前设计）](../designs/D-20261105-observability/design.md)。实际实现与验证见[实施记录（当前设计）](../designs/D-20261105-observability/design.md)。

## 1. 范围与职责

框架负责自身过程日志、由框架配置的 SDK 日志，以及受管进程 stdout/stderr 的保存。算子、适配器和外部程序自行选择日志接口；组件直接写入其他位置的文件由组件维护，框架不自动搜索或搬运。

正式记录的唯一性由 [S-04](S-04-version-records.md) 维护，执行恢复由 [S-07](S-07-kernel-runtime.md) 和 [S-10](S-10-managed-execution.md) 维护，实际调用计量由 [S-06](S-06-call-metering.md) 维护。日志读取不改变版本资格、执行状态、恢复次数或用量。

## 2. 数据归属与不变量

一次实际调用包括阶段算子调用、评测任务执行、判分或初始化准备调用。重执行沿用所属业务身份，但使用新的执行序号；同一调用结果的重复保存仍是同一事实。日志可以分别描述多次保存动作，正式记录仍只提交一次。

- I-1：框架管理的日志文件使用 `.log` 后缀，按发生过程追加，恢复不覆盖旧日志，不自动删除历史日志。
- I-2：日志归属确定的运行或执行，工作目录变化不改变已确定的输出位置。
- I-3：日志写入失败不改变业务结果、不触发业务重试，也不重置恢复额度和预算。
- I-4：日志不承担提交凭证；缺少日志不能证明调用没有发生，有成功日志也不能证明结果已经提交。
- I-5：框架日志配置不改变调用方其他代码已有的日志输出行为。

## 3. 日志产生与可见行为

### 3.1 运行过程日志

CLI 与 Python 公共装配入口使用相同的运行日志能力。运行身份和目录确定后，框架记录初始化推进、运行进入与退出、阶段调用、恢复核对、结果复用、重试决定、提交异常和取消等过程。日志包含时间、级别、来源、事件及消息，并携带当时可确定的 run、attempt、evaluation、阶段和执行关联；不适用或尚未确定的身份不伪造。

主进程过程日志追加到运行目录的 `logs/runtime.log`，每行保存一个 JSON 对象，文件后缀为 `.log`。运行身份建立前的错误可以只输出到终端，不为记录错误创建运行身份。只读报告沿用 S-12 的零写入契约，不创建日志文件。默认记录 INFO 及以上级别，详细布局与接入方式由设计维护。

### 3.2 SDK 与受管进程日志

框架配置的 SDK 文件输出进入对应运行目录。各实际执行的日志可以按执行目录分别保存，不要求所有进程共写一份文件。框架创建的独立子进程可以配置自身 SDK；在调用方的 Python 主进程中，框架只管理自身拥有的 logger 和处理器。调用方预先建立的 SDK 输出保持原有归属。

执行器已经按执行身份追加保存 `worker.log`、`supervisor.log`。受控 SDK 输出保存在各执行目录的 `sdk.log`，统一输出通道在落盘前脱敏，日志文件失败时降级。组件选择不用 SDK logger 不影响其运行资格，框架仍收集受管 stdout/stderr；组件自行创建的文件不因此自动成为框架日志。

### 3.3 脱敏与反馈隔离

框架管理的日志在落盘前遮盖凭据字段及运行已知的秘密值，覆盖消息、嵌套字段和异常信息。过程日志记录必要的操作信息，完整提示词、响应和评测证据通过所属产物机制保存。已有 CLI 和正式记录的脱敏规则由统一接入复用，不能只处理主消息而遗漏异常堆栈。

日志可供运行维护者排查，不自动进入优化算子的历史视图。Validation、Test 的反馈边界不因统一收集日志而扩大。脱敏处理不保证识别第三方任意编码或转换后的未知秘密，组件仍负责避免主动输出凭据。

## 4. 生命周期与失败处理

### 4.1 追加和资源释放

进入运行时建立框架拥有的日志输出，恢复时追加后续过程；复用已提交结果时记录本次复用动作，不重放原执行日志。离开作用域时关闭自身处理器，连续运行不得重复挂载或串写。各文件表达自身追加顺序，不据多进程时间戳推断严格全局顺序。

进程突然退出时允许丢失尚未写出的日志。恢复保留已有字节，后续追加与残缺尾部明确分隔，读取方可以报告不完整部分。日志不要求正式记录的持久化强度。持续增长的日志不以固定摘要当作不可变产物发布；需要引用固定诊断证据时，保存独立快照后使用 S-04 的产物机制。

### 4.2 日志失败

文件打开、写入、刷新或关闭失败时，日志通道降级，尽力通过 stderr 提示日志不完整；提示自身失败也不递归记录或影响任务。失败的日志文件不阻止正常计算、取消、终止确认及正式结果保存，不因日志失败重新调用组件。

受管输出必须继续被排空或丢弃，不能因日志文件失败使子进程阻塞。执行器本身无法启动或无法确认执行结束时，仍按 S-10 处理，这与日志落盘失败分别判定。正式记录、恢复事实或用量保存失败时，继续沿用所属规约的停止规则。

## 5. 兼容与验证入口

旧运行没有新日志或补充关联字段时仍可读取，恢复只记录新发生的过程，不补造过去的执行事实。受管输出按行保存，单条超过 65,536 个解码字符 的无换行内容标注省略并继续排空，后续行继续收集；这不删除已保存日志。当前执行器的 POSIX 支持范围保持不变。本主题不增加日志删除、集中检索服务或自动迁移组件日志的功能。

验收场景在[设计第 8 节（当前设计）](../designs/D-20261105-observability/design.md)定义，包括重试、恢复、宿主配置隔离、SDK 路径、脱敏和日志失败。行为入口包括 [日志单测](../../../tests/unit_tests/substrate/test_runtime_logging.py)、[真实进程日志测试](../../../tests/unit_tests/kernel/test_execution_logging.py) 和 [运行日志接线](../../../tests/system_tests/substrate/test_runtime_logging.py) 和 [恢复后的日志接续](../../../tests/system_tests/substrate/test_runtime_logging_recovery.py)，实际执行证据在实施记录中维护。

## 6. 事件基础链路

RunEvents 由运行入口创建、传递和关闭，日志作用域仅适配日志。Runtime、Journal、评估和用量记录器复用所属 run 的服务。没有日志作用域时，正式提交与 Worker 事件收集同样有效；正式提交不通知消费者或同步计算统计。

### 6.1 写入、读取与身份

append_fact(event) 使用 S-04 的可靠校验与幂等提交；append_observation(event) 接收校验后的过程信息，禁止正式类型。flush()/close() 管理存储收尾。read_events(cursor, limit=100, call_id=None, execution_id=None) 提供按流分页，query_events 提供身份过滤的基础读取；不保存消费进度。正式 EventCursor 及兼容读取由 S-04 维护；训练历史继续直接使用 Archive.operator_history，基础管理读取不进入算法反馈。

过程流位于 observability/events-XXXXXXXX.jsonl。默认批量 32 条、刷新间隔 0.25 秒、队列上限 1 MiB、段大小 4 MiB、保留 16 段；队列满或单条超过上限时丢弃新事件并增加 dropped。控制循环定时刷新，模型调用开始等诊断点立即刷新，运行结束统一刷新关闭。过程段裁剪不删除正式事实或日志。

ObservationCursor 包含 run_id、stream=observations、segment、offset。过期段、残缺尾部或无效 JSON 报 ObservationGap；恢复写入保留残缺字节并改用新段，status.json 保存必要存储状态。过程事件不承担可靠结果凭证。

### 6.2 Worker 文件传输

执行器按 S-10 校验授权上下文，在执行期间轮询导入，成功、失败、取消和恢复时最后导入。observability/imports/<execution>.json 仅保存源文件传输位置，目标写入并刷新成功后推进；重读保留 record_id，存储按身份去重，冲突错误指明具体 execution_id。Worker 不能向正式事实通道写入。

### 6.3 生命周期与范围

运行入口为 Archive 绑定唯一 RunEvents，并交给执行器与日志适配。主进程过程事件使用该服务，Worker 使用执行目录的上报存储；所属运行结束统一 close。observability 仅保存过程事件、status 和 imports，不生成消费者状态、费用聚合、时间统计或 Span 投影。已有模型请求/响应产物与关联字段可保存，但不规定 Trace 展示。

RSI Lab 管理消费者见第 7 节；运行视图用正式流和观察流的独立游标解释阶段。评测数量规则见 [CLI 规约的运行进度](S-12-unified-cli.md#运行进度)。报告和用量结算读取正式事实接口。观测配置仍与行为身份分离，log_level 沿用 DEBUG/INFO/WARNING/ERROR/CRITICAL、默认 INFO。事件/日志故障使用独立 stderr，不回调正式提交链。

## 7. 事件消费者

正式记录读者使用 [S-04](S-04-version-records.md) 的归档前缀，过程流读者使用本规约的分页与缺口语义。原 S-14 §7 的产品 API、同步投影和作业控制迁至 [RSI Lab S-33](S-33-run-control.md)。
