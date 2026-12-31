---
id: S-38-swebench
type: S
title: SWE-bench 评估与双轨迹规约
author: longyongliu
author_email: longyongliu@huawei.com
modules:
- benchmark-integration
- harness-integration
files:
- corsi/adapters/benchmark/swebench/data.py
- corsi/adapters/benchmark/swebench/benchmark.py
- corsi/contracts/benchmark.py
- corsi/application/experiment_run.py
- corsi/adapters/target/agent.py
---

# SWE-bench 评估与双轨迹规约

## 任务与评分

Lab 预检通过表示基础环境可用。默认官方评分器在评分时按题拉取缺少的实例镜像，使用 `local_images` 的配方要求预装并核对镜像身份。首页与新建实验页区分这两种策略，预检不拉取镜像。

原生进程被 SIGKILL 且缺少终止回执时，重试要求进程及作用域已结束、Task 容器已删除、可信网关账单完整且无违规。已结算请求计入原执行。

原生进程报告超时并以 124 退出时，若进程及作用域均已结束、Broker 确认 Task 容器已回收，且可信网关确认无请求和违规，可按原评估预算重试。已派发模型请求时还须满足下文的用量审计条件。

Experiment 通过 `benchmark.use: swebench` 绑定官方评分器。`benchmark.config.source: swebench_lite_v1` 按固定数据修订和配方中的实例名单准备切分。`local_manifest` 接受绝对路径或相对于配置文件的路径，规划和准备均核对清单的 SHA-256。Benchmark 将题面和实例身份作为公开输入，通过 `Task.execution_input.workspace` 交付基础提交和工作区工件回执，并持有参考补丁与官方测试字段。准备结果固定 `workspace.kind: git` 和 `result.kind: git_patch`。研究配方通过配置文件路径选择。

准备基础提交时，Git 拉取超时与其他可恢复网络错误共用尝试额度。耗尽尝试后报告提交和失败原因，且不发布工作区索引。[工作区准备默认值](../../../corsi/substrate/defaults/swebench_workspace.yaml)

配方装配核对所选 Harness 的工作区入口。工作区底座从可信存储核对工件摘要、基础提交和初始状态，为本次执行准备私有可写副本。Harness 在指定目录按后端工具策略运行。JiuwenSwarm 的配置、日志和会话文件写入 checkout 旁的私有运行目录。工作区底座用独立 Git index 导出相对于冻结基础提交的补丁。Target 在结构化执行结果中关联实例身份并发布 `result_artifacts.git_patch`。Benchmark 按名称读取并核对补丁摘要，按官方评分入口要求解析 UTF-8 文本，再核对当前实例和官方报告。成功解析正式报告后记录 `resolved`。空补丁和未解决报告仍可产生零分。无法核验的报告按评分错误处理。

本地 ACP 通过宿主机的独立 Git 工作区生成补丁，由 Docker 运行官方测试。要求可信模型网关、模型专用网络、网关流式转发或模型调用次数硬限制的配方不能使用该入口。历史 Broker 工作区协议使用 `task_workspace_v1`。

本地执行在 Target 和评分记录中以 `usage_source` 区分 ACP 上报的 `acp` 和本次 JiuwenSwarm 会话的 `session`。评分器核对输入、输出及总数后记录 `tokens`，缺失或矛盾时拒绝评分。这两种来源均保持 `external_usage_complete=false`，不得用作可信网关账单。历史网关执行仍按原审计与恢复规则校验。

任务内容身份绑定同一基础提交和工作区工件。归档比较用该身份核对两侧题目及输入。

双轨迹及先导报告从已评分执行的 `workspace_stop` 及历史 `swebench_stop` 事件读取停止原因。 [工作区停止事件](S-31-broker-lifecycle.md#git-工作区能力)

官方评分不调用模型。报告单独说明确定性评分的未计量记录，保留原始账本，并继续提示实际模型用量缺失和价格未知。

新准备的 SWE-bench 数据使用固定版本的官方评分器解析 `environment_setup_commit` 对应的依赖文件及递归引用。所需文件和确认不存在的查找路径按完整提交、路径及摘要缓存。已有工作区归档也可供依赖读取，要求回执、摘要和归档 HEAD 通过校验。`--offline` 时依赖查找仅使用经校验的本地记录，缺失时报告具体仓库、提交和路径。读取既有评估结果不要求重新准备依赖。评分继续使用原冻结数据行、补丁和官方评分器版本。

官方 Python 评分器获取固定依赖时，单请求连接上限为 10 秒，读取上限为 30 秒。连接、代理、读取超时、HTTP 408、429、5xx、指定的 TLS 提前结束和依赖文件查找错误可在预算内重试。重试要求堆栈位于依赖准备阶段且本次尚未生成实例执行日志，保留已完成的 Target 补丁。评分器非零退出时记录退出码和异常类型。平台或模型错误仅在可信审计和清理证据满足相应条件时重试。非交互回合中断需要原生拒绝及回合失败事件、已完成结算的最后模型请求，以及原生进程、作用域和 Task 容器的清理证据。

JiuwenSwarm 的 SWE-bench Task 在超时后满足清理和用量审计条件时，可按剩余恢复预算重新执行同一题和候选。原生超时须有退出码 124、进程退出、作用域关闭和容器移除的证据。Broker 超时须由 Broker 确认，容器须以 137 退出并已移除。可信网关须无违规。已完成的 Chat 请求须返回 HTTP 200，以 `stop` 或 `tool_calls` 正常结束并具备完整用量。仅最后一个请求可因 Worker 或 Target 退出而处于未结算状态，该请求的 HTTP 状态须缺失或为 200，且结束原因和用量均缺失。恢复保留该次请求的未知用量和原超时失败记录，官方评分只接收完成的执行。

正式配方共用同一组 24 道 Test 题及评估设置。组件组与 JiuwenSwarm 冻结基线比较，源码 AHE 组与共用源码环境、布局和初始资源的源码冻结基线比较。基线通过 `evaluate` 记录 `frozen-test`，演进通过 `run --audit-final` 对最终选中的候选记录 `test-audit`。正式成绩使用完整的官方 `resolved` 结果计算。正式配方的单次评估总时限为 16 小时，24 题各执行并评分一次的配置上限为 14 小时。评估与演进的截止时间继续约束重试。已提交报告保留原评估 ID 和结果。恢复复用已提交事实。已提交选版后再次选版须使用新运行。

双轨迹源码正式配方设定 `audit_initial_version: false`。Validation 选中初始快照时，`run --audit-final` 完成演进并记录跳过 Test。已保存的 Test 记录仍可读取。

正式 `test-audit` 已提交不完整报告时，可在同一运行对已选版本发起带 `recover_from` 的新审计。新审计延用冻结条件，复用已官方评分的逐题事实，仅对其余题再次发起执行。验分按审计的完整题集逐项核对来源与补评的执行和评分产物，并要求覆盖全部 24 题。

组件组默认串行编排的 Train 因设施失败停在未完成 Rollout 时，可显式接续该轮 Train。内核核对旧执行已结束，保留旧报告和用量，在同一运行按原计划补评未评分题。双轨迹组件接续沿用原 Recipe 绑定的 DSH 参考，完整 Train 反馈形成后继续该轮 Diagnose。

源码 AHE 在最终选版尚未提交时，可显式接续同一运行内某个保留版本已提交但不完整的正式 Validation。接续使用相同快照和冻结的 12 道 Validation，沿用正式评分与运行条件，保留原报告、评分及用量，只派发缺少官方评分的题。AHE 用完整的可比结果按原规则选版，随后对选中的版本发起 24 道 Test 的官方审计。

## 双轨迹证据

DSH Test 冻结基线沿用正式双轨迹配方的 DSH Target 配置和提示词，单独在父实验的 24 道 Test 题上生成官方成绩。

两个正式源码 AHE 配方启用独立 Validation 选版。双轨迹 AHE 的逐题诊断优先选择 DSH 通过且 JiuwenSwarm 未通过的题，并在题数允许时保留一个 JiuwenSwarm 通过样本。配对轨迹分别记录补丁是否为空、工具结果和官方评分。证据裁剪将调用和回执成组保留，记录保留和省略事件数。整文件读取拒写回执保留原始索引、已读行数、总行数、续读位置与有界错误正文，同时优先保留同一文件后续成功写入。越界读取回执保留原始警告并记录实际返回零行。回执可用 `call_trace_index` 指向原始调用。命令正文超出预算时保留带标记的前缀。

DSH 子评估只执行父实验的 Train 题，并以子评估自己的 Test 切分保存成对参考。双轨迹 Diagnose 按题目、内容身份和重复编号配对已评分结果，从对应的成功执行和评分中提取补丁身份及原始工具事件索引。按工具统计的调用次数取自完整轨迹。模型网关的请求数及末次结束原因与工作区终止原因独立记录。`trace_reference.max_frozen_events` 可限制每项 DSH 参考冻结的事件数，并优先成组保留编辑、明确的测试调用和对应结果。缺省保留完整参考，Diagnose 仍按阶段的字符预算生成摘录。DSH Bash 将工具回执与 Shell 退出状态分开记录。明确的非零退出和中止标记为失败。管道和复合命令的零退出码只记录 Shell 状态，测试结果留空。冻结已有归档时重新核对引用和产物摘要。比较报告使用已提交 Recipe 中的参考身份与逐题证据核对 DSH 子归档。仅有外部历史引用时，报告保留冻结身份，DSH 归档和含 DSH 的用量留空。Validation 用于比较与准入，父实验 Test 用于最终审计。

双轨迹组件 Diagnose 按题目、重复编号、轨迹侧、原始事件索引和请求或回执阶段引用已交付的工具事实。交接前逐项核对引用的观测值。诊断用普通结构化 finding 交付假设，在 `DiagnosisReport.plan` 中用 `swebench-trace-evidence-v1` 按 finding 序号附上经校验的引用。首份完整诊断未通过结构或轨迹引用校验时，Diagnose 可在同一阶段截止时间内用相同 Train 证据请求一次纠正，归档两次回执。启用单题调用额度或执行超时失败计分时，Diagnose 单独记录这两类终态失败，并从其余实际评分的配对中生成诊断。其他缺失配对或无可用配对时，本轮诊断失败。

固定 Target 的双轨迹组件可通过 `trace_reference.archive_env` 导入 DSH Train 参考，首轮及后续轮次在当前运行中评估 JiuwenSwarm 父本。

源码 Target 的双轨迹组件使用 `default`、`TraceComparisonDiagnose` 和 `AHEJiuwenSwarmMutator`。编排逐轮用 Validation 准入。`trace_reference.archive_env` 只绑定 DSH 轨迹，首轮及后续轮次均评估当轮 JiuwenSwarm 父本。评估加载候选中的提示词、Skill 和源码。`code` 可放入可编辑组件或只读组件。`trace_reference.source` 可独立启用只读 DSH 源码，编辑器不启用 AHE 专用 `require_trace_evidence` 校验。

双轨迹配方通过 `trace_reference.target` 选择 DSH 镜像，并引用 `ANTHROPIC_BASE_URL` 和 `ANTHROPIC_API_KEY`。Messages 网关保留供应商路径前缀，并向其 `/v1/messages` 路由发起请求。

未指定外部连接时，DSH 子评估使用本机 Broker 的通用准备流程，预检核对 Messages 网关配置和调用上限。指定外部连接时通过健康接口验证认证、能力和上限。预检无需调用上游模型。使用历史参考归档时无需连接 DSH Broker。

源码 AHE 对照组可只使用 JiuwenSwarm 的 Train 证据。诊断按已评分重复记录官方使用的 `model_patch` 摘要、是否为空及有界摘录。正式编辑阶段在含诊断封装的 60,000 字符预算内接收逐题分数、补丁摘要与摘录、保留原始索引的短动作序列及调试报告。双轨迹组保留各题的配对摘要，优先为已逐题诊断的题保留更多成对动作与回执。完整诊断证据保存在 `ahe-evidence`。

双轨迹组件诊断用 `policy.max_evidence_chars` 约束整批轨迹摘录。双轨迹 AHE 在逐题请求中同时使用该字段和 `orchestrator.config.max_evidence_chars`，按实际参与的轨迹侧分配空间。编辑交接沿用已有总预算，并优先分配成组的关键回执。预算不足时保留可解析的摘要及可容纳的事实。

源码 AHE 对照组和双轨迹组均可编辑 JiuwenSwarm 候选中的系统提示词 `prompts/system.md`、仓库修复 Skill `skills/repository_repair/SKILL.md` 与配方声明的 Python 模块。候选评估加载该快照的提示词和 Skill。

双轨迹源码 AHE 的 `trace_reference.source` 将 DSH 固定 Git 发行提交的源码归档为 `reports/dsh-source.json.gz`，并把提交和摘要冻结到 Optimize 配置。训练轨迹的发行身份须与参考源码一致。JiuwenSwarm Worker 通过受管 `ask` 请求生成编辑动作。宿主编辑器通过 `optimize.config.reference_workspace_root` 提供只读列举、搜索和读取，并在候选 Scope 内执行写入。候选文件不得占用参考目录及其上级路径。源码读取回执按完整编号行分页，下一页从已实际交付的最后一行之后开始。预算不足时交付合法的 JSON 错误回执，保留原续读位置。清单引用须指向该调用中已交付过摘录的参考文件。恢复沿用已冻结的 Recipe 和参考身份。

双轨迹源码诊断将两侧官评和动作回执与待核对的源码路径、验证假设一并传给 Optimize。诊断列出实际 Target 的 `read_file`、`write_file`、`list_files` 以及配方声明的可编辑组件。工作区动作从受管编辑器协议读取。JiuwenSwarm 源码线索来自父本可见且匹配组件声明的文件，实际编辑权限由 Optimize 核对。DSH Bash 线索依据已观察的 Bash 调用产生，源码可用性在编辑工作区核对。文件覆盖记账与拒写保护由冻结依赖提供，修改该机制需要独立实验。报告逐题呈现首次成功写入、拒写次数、补丁是否非空、轮次上限与官评。

启用 `optimize.config.require_trace_evidence` 时，每个实际修改路径都要关联已送入 Optimize 的 Train 事件和一项目标行为。编辑器核对题目、重复编号、轨迹侧、原始索引、事件阶段与观测值，要求存在当前 JiuwenSwarm 的基线，并校验假设只使用冻结 Target 提供的工具。候选 Train 完成后，报告逐题对照父本和候选所观测的行为。要测量 DSH 参考的独立贡献，需使用同条件对照。

候选 manifest 必须逐一覆盖实际修改路径，校验在派发候选评估前完成。源码 Filter 发现指定的共享提示构造函数改动时，对候选派发一道与父本同条件的受管 Train 探测。可信网关将临时工作区身份从首条系统消息中归一化后记录摘要。探测的条件不一致、评估不完整或缺少可核对摘要时，分别报告原因并停止筛选。摘要相同则拒绝候选。

AHE 保留通过 Filter 且完成 Train 评估的候选作为搜索父本。报告显示各轮全量 Train 净得失、预测命中、未声明退化、下一轮实际父本和最终 Validation 选版。

## 来源与署名

承接旧仓的 `D-20261128-0915-swebench-paired-harness`、`D-20261128-1152-swebench-trace-comparison-method`、`D-20261130-1611-swebench-source-evolution`、`F_20261128_0918_swebench_scoring_contract`、`F_20261128_1221_swebench_trace_comparison_method`、`F_20261130_1706_swebench-source-traces`、`B_20261128_1855_swebench-response-stream-recovery`、`B_20261201_1924_swebench-scorer-dependency-fetch`、`B_20261201_2034_swebench-dsh-messages-recovery` 与 `B_20261202_1350_swebench-noninteractive-round-recovery`。原作者均为 longyongliu（longyongliu@huawei.com）。
