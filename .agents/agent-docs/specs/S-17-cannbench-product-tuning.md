---
title: 固定 CANNBench 算子产物调优
author: guoyork
author_email: yongkang_guo@pku.edu.cn
type: S
id: S-17-cannbench-product-tuning
modules:
- cannbench
files:
- corsi/adapters/benchmark/cannbench/benchmark.py
- corsi/adapters/benchmark/cannbench/tools.py
- corsi/adapters/benchmark/cannbench/feedback.py
- corsi/adapters/target/cannbench/product.py
- corsi/kernel/state/run_state.py
- corsi/orchestration/operator/optimize/agentic_mutator.py
- examples/cannbench/knowledge/build_bundle.py
- examples/cannbench/knowledge/knowledge_query.py
- examples/cannbench/src/optimize_operator.py
- examples/cannbench/docker/compose.yaml
- examples/cannbench/docker/Dockerfile
- examples/cannbench/src/checks.py
- examples/cannbench/src/gate.py
- corsi/orchestration/operator/diagnose/artifact.py
- corsi/orchestration/operator/optimize/artifact.py
- corsi/orchestration/operator/filter/task_function.py
- corsi/orchestration/operator/gate/task_function.py
---


# 固定 CANNBench 算子产物调优

模块机制与相邻边界见[Design](../designs/D-20261109-cannbench/design.md)。

## CANNBot 角色与只读资源

平台编排替代 CANNBot 主 Agent。镜像按 `examples/cannbench/docker/cannbot.lock.json` 固定官方 cannbot、skills 和 knowledge 提交，原文、参考文件及许可证保留在 `/opt/cannbot`。构建时完成知识索引及校验，会话中不安装或更新资源。`stages/` 复制官方 perf 插件与其 Skill 依赖，保持相对引用可解析；index 打包不得改写知识卡内容。

装配将分析与实现的官方主 Skill 正文预载到对应 objective，并附加 `task/CANNBOT.md` 的权限、工具和交付映射。缺少已声明角色文件时失败；仓外离线装配没有资源目录时保留显式加载路径指令，不构成真实运行已加载证明。`prepare_seed` 冻结平台映射和可获取的 CANNBot manifest，其他技能与知识由 Agent 按官方引用读取。旧 `resource-root` 知识包继续只读提供，不上传验证机；验证侧只接收源码和平台测量脚本。

`examples.cannbench.knowledge.build_bundle` 保留上游 checkout 原件，从 cannbot-knowledge 选择 stable 且 platforms 包含 950/agnostic 的 Ascend C、公共和工具卡；draft、平台未定位、其他后端、旧代专属路径、实验脚本与 PR 标定不进入生产阅读面。17 项 skill 从已有本地资源和固定上游组成，性能、API 检索与 tiling 入口按本任务适配；去除“用满 UB”的目标及旧环境假定。混合平台文档只采用明确适用部分，950 系列不代表 950DT 实测，SDK/资源缺口必须明示。只读 knowledge_query.py 返回路径与摘要，Agent 再阅读完整卡与来源；查询不运行实验，也不写索引。

bundle manifest 保存上游 commit、筛选排除项和内容摘要；bundle 全部字节加入后端身份，内容变化后新开实验。第三方 checkout 与生成 bundle 位于被忽略的 resources/；不改写外部 RSIagent 和 CANNBench 资产。独立来源许可证保留于 bundle/licenses。

bundle manifest 保存上游 commit、筛选排除项和内容摘要；bundle 全部字节冻结进目标快照与 Recipe 身份，内容变化后新开实验。第三方 checkout 与生成 bundle 位于被忽略的 resources/；不改写外部 RSIagent 和 CANNBench 资产。独立来源许可证保留于 bundle/licenses。

目标保持 Ascend950DT 和任务声明的后端。父本是比较起点，不限制算法、数据流、分块和硬件映射探索；诊断区分观察、假设和证据缺口，并给出方向、必要约束和验证目标，具体实施交给实现 Agent。

## 显式公开诊断反馈

诊断消费 [S-16 的官方评分及公开投影](S-16-cannbench-grading.md#官方结果的公开反馈)，使用公开逐例性能、正确性和编译诊断选择下一轮优化方向。原始报告和私有证据继续留在平台。

启用 experience 时，已结束轮次的 Train、父本 Validation 和候选 Validation 公开投影进入结构化 evaluations 与只读 HISTORY。拒绝和失败候选同样保留可用证据，无需模型摘要重造逐例数据。串行正式接纳要求全量正确性与评分增益；并行探索采用下文的探索准入规则。

专用 benchmark 在 grading conditions 固定 feedback_policy=cannbench-public-v1。成功评分或判分终态失败可显式发布 public_feedback：仅公开规格中可定位 case 的 shape/dtype/attrs、elapsed_us、baseline_perf_us、speedup、perf_score、t_hw_us、精度通过状态及聚合误差、已知失败类别与编译诊断行。编译失败可返回固定 _compile.log 的至多 16 KiB 脱敏尾部及结构化诊断；路径和凭据脱敏，不公开 checker 原始日志。未知 case、张量值、checker 自由文本、原始日志、嵌套原始 profiler 对象均不公开。无流水指标时明确 profiler.available=false。

### 编译失败日志回执

普通探针与 A/B 正式评分路径在识别编译失败后，读取本次工程固定 `_compile.log` 尾部（最多 16 KiB），脱敏凭据和路径并拒绝符号链接；通过 `compile_log` 与 `compiler_diagnostics` 返回。A/B 日志归属各 arm。编译失败不依赖最终性能报告存在。任意评分 stdout/stderr、参考输出及张量不直接投影给 Agent；运行与正确性失败附带 `failure_log`：stage、filtered text、available、truncated，以及可获取的退出码/超时信息。只保留异常、调用栈帧、运行时错误和精度诊断行；凭据与路径脱敏，张量/参考输出与任意打印不投影。逐 case 日志与聚合误差同时保留，A/B 回执保留各 arm 和 case 的失败日志。普通 Python 异常即使没有硬件错误码也判为运行失败；设备初始化失败的正确性仍为 unknown。日志不可获取时不得宣称回执完整。

## 实现归属

当前配方选择通用产物算子和任务函数。旧 CANNBench 专用类、注册项与 Node 桥已退役；旧冻结运行按原实现读取，不能直接切换为新配方恢复。

## 通用算子与任务文件

固定算子沿用论文产物案例的通用能力。config/operators.yaml 绑定 greedy_best、full_or_random_sampler、artifact_agent_diagnoser、artifact_agent、task_function_filter、task_function_gate。领域策略、实现要求和知识入口分别由 task/DIAGNOSIS.md、IMPLEMENT.md、KNOWLEDGE.md、task.json 提供；检查和准入由案例的 `src/checks.py` 与 `src/gate.py` 实现。配方直接绑定 `src` 下的实现。

仅保留正式模式。新运行必须准备完整知识快照，不支持 smoke/profile 快捷切换，不以仅正确性通过代替正式收益准入。CLI 要求 resource-root，prepare_seed 将知识与任务文件复制到 context，运行消费冻结副本。


## 对象、阶段和交接

prepare_seed 接受源码目录或 tar.gz，要求 build.sh、setup.py、cann_bench/__init__.py，排除构建产物、二进制、环境文件和符号链接。project/** 为可编辑源码，context/** 为只读公开规格、任务和知识；delivery.json 为可编辑摘要。不得修改初始源码原目录。

平台完成父本 Validation 和公开 Train 评估。Diagnose 和 Optimize 分别使用通用 WorkSwarm Worker、独立会话、时限和受管记录。默认诊断只读父本并提出简短方向；.diagnosis/REPORT.md 和 project/DELIVERY.md 均为可选。缺少诊断文字时平台从已记录事实生成交接，不伪造结论。显式联合诊断仍保留槽位结构化协议。

当前产物配方通过受管会话侧车提供探针。`CANNAnalysisProbeSession` 只测平台分配的父本，或只修改已有 csrc 源码的隔离变体，不写回父本；联合诊断必须带 parent-slot。工具支持 Torch profiler、msprof 和 msopprof 的声明指标，原始采集数据留在私有归档，缺失指标明确标记。探针结果不是正式评分。

新配方为通用 AgenticMutator 启用 delivery_policy=platform；CANNPublicValidationSession 提供可选调试探针，不要求交付前全套 PASS、A/B、报告或手工维护摘要。平台按实际源码去重保存检查点和关联回执，每流程只返回一份候选；确认停止的超时或非零退出优先选择最近完整验证检查点，否则保留最后工作区为待验证。用户取消、结束状态不明及越权修改不能经此路径导入。阶段、探针和完整用例的结果分别记录；单例通过不等于完整正确性。正式评估仍核对全量正确性、条件与性能，再由 Gate 决定晋升。

尝试记录由任务无关的 AttemptJournal 维护，目的注释可选；提供无探针检查点，开始和结束自动保存。源码配额耗尽时明确记录未保存，不能假称可恢复。启用共享发布后自动生成事实摘要及最多20条约16KiB的经验索引，完整档案按需读取；不将超时或单例失败推广为方向失效。跨任务复用代码组件，跨实验只通过显式公开导入共享，父本资格仍由正式策略决定。未配置的自定义配方维持 strict；已有冻结运行不升级实现。


探针不设调用次数额度，受阶段截止时间、单次及累计耗时约束。远程终止状态不明时记录证据并阻止继续派发；不回退到 Agent 直接 SSH 或修改评分端。原始日志保留在评分侧，公开回执仅包含允许投影的诊断。

Filter 拒绝非 project 变更（根 delivery.json 除外）、构建产物、缺失工程入口或只有说明文档的变更。Scope 独立约束可访问路径。Target 只打包指定快照，Benchmark 负责官方编译、精度、性能评测；Agent 自报结果不决定准入。

Gate 要求父子条件相同，评估非空且完整，候选每项 graded 且 correct=1，父子 score 均为有限数。父本正确时，候选 score 严格提高且相对增益至少 min_relative_gain（默认 0.015）才接受；候选正确且父本不正确时允许正确性恢复。性能退化导致 rejected_gate 属于正常闭环，不能称为性能提升。

接纳后才更新可选版本。拒绝保留父本，归档仍保存候选、报告、反馈和裁决。导出仅包含选定快照的 project。恢复通过公共 resume_run 复用已提交步骤，切换任务、知识或实现后新建实验，新配方不回写旧运行。


## 运行与隔离

CLI 要求 POSIX，可在统一 Docker 运行镜像内启动。两 Agent 使用选定模型配置，会话独立，默认诊断/实施时限为 1800/2400 秒；CANN 运行 wrapper 在 Agent 私有配置副本中设置单次最大输出 65536；GLM-5.4 流空闲限时为 300 秒，阶段限时不随之改变。时限、模型上下文和服务端限制仍有效。经验默认 facts_only，可通过 experience-config 选择经验模型。

宿主模型配置只读挂在平台私有目录，启动时复制到 Agent 临时 home；Agent 以指定 UID 启动并清空继承环境，不继承验证机密码。平台 runs 为私有 Linux 命名卷目录。Scope 在导入时复核真实差异。外部回执缺少用量时标记未知，不捏造 token 数。

Benchmark 仅支持单个 operators 元素、official 模式、train=1/val=1/test=0；Train/Validation 使用同一公开全量 suite，不代表持出集。Val 保留全量官方结果；同一运行、源码和评分身份的完整结果可被 Train 复用，不复用跨条件或不完整结果。官方报告身份按 spec_dir 核验。


正式配方使用 `use: cannbench` 和 `variant: fixed-operator`。选择一个 `config.operator` 后，Train 与 Validation 使用相同公开用例，归档保留独立评估及复用凭据。正式评分和测量客户端随 [S-16](S-16-cannbench-grading.md) 维护。

## Benchmark 测量能力

Rollout 默认提供完整基线耗时和必要证据，不固定预采流水指标。详细 profiling 由诊断按需请求；显式 automatic 配置仍可选择原代表性采集。具名工具和隔离微工程的实现由 Benchmark 维护。

数值投影、请求预算、隔离微探针、公开 case 白名单、非 root 设备访问和日志隔离由 Benchmark 强制执行。探针不能替代正式全量正确性、评分或 Gate，接口不可用不伪造测量数据、不回退为 Agent 直接访问验证机。


## 可选并行探索配置

显式 optimization_flow=tree_exploration 使用 task/parallel 的诊断/实现文件及原只读知识包。Select 默认使用 batch_function_selector 的四权重策略；一个 JointArtifactAgentDiagnoser 联合比较全部父本并分别分配方向，Optimize 默认四个并行 Agent。诊断可提交只读父本或隔离变体探针。实现可选通过侧车 `probe.py --public-suite` 提前调试，官方 run_evaluation.sh --no-perf 验证全部公开用例并核对算子身份、完整覆盖、准确性、退出状态及最终源码摘要；单 case、A/B 或自行编写声明不能产生完整交付凭据。探针回执只对应当次源码；修改后不再证明新源码。新配方由平台正式验证最终交付，不以预先探针通过作为导入条件。回执保留公开编译、运行及正确性失败日志。

完整交付验证按所配设备策略执行，动态模式不使用占用锁。正式性能评测在所有分支交付与 Filter 结束后统一运行。admit_exploration 保留所有正式完整、正确且分数有限的候选，不要求超过父本；系统按正式分数选择交付版本。串行与并行的新配方都由平台完成最终全量正确性验证，Gate 保留各自规则。


## 无锁动态分卡与 batch

新 tree_exploration 配置默认 evaluation_workers=4，eval.device_selection={policy: least_busy, devices: auto}；允许显式数字卡池。适配器查询 npu-smi info 的健康状态、利用率和空闲 HBM，按利用率升序、空闲显存降序分配。批次内不同 dispatch_group 使用不同卡，卡不足分 wave；组内多次测量按 phase 串行，父本/候选固定同卡。本策略没有占用锁，也不承诺排除其他批次或外部进程。独立公开验证与探针按调用时负载选卡；A/B 对固定同卡。回执记录实际设备及分配观测，策略进入冻结评分身份。

动态官方调用保留官方评分入口，每次使用独立 venv（共享系统依赖但不共享候选安装）和独立 OPP vendors。只移除识别出的全局 evaluation.lock 包裹，避免跨卡串行；旧固定配置身份与命令保持。动态 batch 当前限每次评估一个算子。遥测为空、异常或查询失败时，在原截止时间内最多尝试三次；耗尽后返回可重试错误并保存有界 stdout/stderr。允许池没有健康可测卡时明确失败，不选择未知卡。



## 并行诊断的证据与验证职责

并行任务DIAGNOSIS.md要求联合比较明确区分源码/公开回执观测、待验证假设及证据缺口；同一父本重复分配仅形成不同探索方向，不形成版本优劣证据。每槽位聚焦一个主要机制，在direction/rationale/verification_plan现有文本字段中交付最小改动、风险及1至3步可证伪验证，覆盖对照、变体、公开用例、指标单位及支持/反驳/不确定结果。诊断不把流水占比、零值计数器或硬件估计直接当成根因、性能收益或验收阈值；最终正确性遵从官方公开协议，不额外要求复现父本误差或逐位一致。实现可凭编译和公开正确性证据修订或否定诊断细节；性能预测由交付后的系统统一测评检验，不要求实现Agent调用未提供的性能工具或强制AB。


新建tree_exploration配方的Select默认batch_function_selector，绑定通用quality_exploration.select_parents及四权重0.4/0.2/0.25/0.15，count与exploration_workers一致。CLI/插件仍可显式选择agent_tree_selector；串行流程不允许两种批量Select，原冻结运行不自动切换函数策略。


## 无改动交付的判定

新平台交付模式不要求 Agent 为未改源码或仅修改说明的交付补交完整探针回执。平台按实际源码差异判定 no_change 或由配置的 Filter 结束；说明文件本身不构成源码改进。旧 strict 配置仍保留其预交付回执约束。


## 原生Profiler身份与存储失败

msopprof显示名仅在可信测量名单能唯一映射至原始kernel符号时绑定；同名模板或其他歧义不产生目标指标。缺失的指标保持不可用。计时失败后可读取本次设备日志的有界存储错误，明确返回`profiler_storage_exhausted`；保留已通过的正确性、原失败日志及退出状态。同会话不再派发新测量，避免重复消耗时间。该反馈不代表磁盘容量已经恢复。


## 独立远端测评与回执接收

新配置可选 eval.remote_execution=detached，receipt_poll_interval 指定补偿查询间隔。服务器独立执行已持久化请求，重复提交同 ID/同内容不重复运行；同 ID 不同内容拒绝。任务 nonce、请求摘要和正式报告摘要共同绑定回执，远端清理证明仍必需。结果先落远端 outbox，平台鉴权、持久化后 ACK；短查询同一任务可补偿回调中断，不因断流重跑测评。当前回传经远端 loopback 反向转发，不要求平台公网监听。结果读取与评分职责保持原样，缺少证明仍 uncertain。

已有同条件完整分数的父本不重复测量；Train 复用同公开套件的正式 Validation 事实，自动诊断不足只补诊断。可选 delivery.json/DELIVERY.md 的说明另行归档，不构成源码版本。no_change 回执附已有父本的正式评估引用；不伪造新版本、正确性、收益或跨运行成绩。
