# 固定算子的源码产物调优

当前入口采用通用产物算子，与论文优化案例使用同一套策略：
`artifact_agent_diagnoser` → `artifact_agent`，检查和准入通过
`task_function_filter` / `task_function_gate` 调用案例函数。
仅保留正式优化模式；新运行始终准备完整知识包和任务文件。

## 任务文件与工作链路

`task/CANNBOT.md` 将官方分析、实现角色映射到平台权限与交付格式。镜像按固定提交装载 CANNBot、Skill 和知识库；对应主 Skill 正文预载到 objective，其他依赖由 Agent 按官方引用阅读。任务文件、公开规格和只读知识冻结在 context，源码位于 project。

1. 导入可复现初始源码，剔除构建产物。
2. 完整 Validation 评分提供基线耗时；同源同条件的 Train 复用完整结果。默认不固定预采 profiling。
3. 默认完整流程各自选择一个已验证父本并独立诊断。平台 execution 配置控制并行数和异步补位；显式 tree_exploration 仍保留联合诊断的结构化交接。
4. 分析 Agent 可按需通过受管探针补采硬件证据、测量隔离源码变体；不能修改父本。
5. 实现 Agent 修改源码，可选提交探针和一句 `--purpose`。平台自动保存源码检查点与回执，不要求交付报告、A/B 或交付前全套正确性回执。
6. 每流程只冻结一个正式交付；确认结束的超时或非零退出由平台选择最近完整验证检查点，否则选择最后工作区并标记待验证。正式评估仍要求完整正确性与官方评分；Gate 决定晋升，未评估版本不获得父本资格。异步配置可在交付后继续补位，无须等待其他分支。

评分继续使用官方综合分，没有加速比倍率配置。原始 profiler 数据和验证机凭据留在平台侧；回执标明源码身份、协议、错误及缺失信息。探针不设次数额度，但有单次、累计和阶段截止时间。

正式评估由 CANN Target 上传源码并执行测量，随结果返回 `score_receipt` 和原始报告。
Benchmark 校验源码、任务、条件和报告分数后接纳。有回执不重复测评；无回执时调用
同一测评执行器一次，已有但无效的回执直接报错。执行阶段承担
原测评超时；现成配方生成器已同步预算，手写配方也需将测量时间计入 `execution_timeout`。
恢复已提交的执行回执只重新校验评分。实现变更后新建运行，不修改旧冻结运行的身份。

两角色使用独立受管 Worker 会话。既有具名 Benchmark 工具仍可用于自定义配方，默认 CANNBot 任务通过平台侧车提交探针。已有运行保持原冻结版本，迁移实现后使用新的实验目录。

## 运行

Windows/Docker 用户可直接使用[统一运行镜像与挂载配置](../../examples/cannbench/docker/README.md)，在一个 Linux 容器内运行完整平台 CLI 与独立 UID 的 Agent，无需嵌套 Docker。

复用外部 UID Worker 时，平台在暂存目录发布 root 所有、权限 0444 的 `workspace-access.json`，记录本次实际可见文件的读写权限。Worker 在降权前核对清单与文件集合并固化权限；该清单不进入源码候选。旧配置和已有运行不自动切换 Worker，实现变化使用新运行目录。

在 Linux 宿主上准备项目 Python 环境、可用的 `jiuwenswarm-process` 与模型配置，
以及预先构建的 950DT 知识包；安装 `cannbench` extra。
平台 SSH known_hosts 须包含已核对的验证机公钥。

```bash
export PYTHONPATH="$PWD/src"
# 通过已有终端环境设置 CORSI_CANNBENCH_PASSWORD，不把值写入脚本或配方。
python -m examples.cannbench.optimize_operator run \
  --run-dir local_runs/exp-product-01 \
  --project /path/to/exp-source \
  --dataset-root /path/to/cann-bench \
  --operator level1/exp \
  --resource-root /path/to/resources/950dt \
  --grading-config examples/cannbench/grading.ssh.local.yaml \
  --max-attempts 2 --agent-timeout 1200 \
  --min-relative-gain 0.015 \
  --export-dir local_runs/exp-product-01-selected
```

`--grading-config` 只复用该文件的 eval 配置；dataset_root 和 operator 由命令行指定。
默认复用 verifier.example.invalid 上 `/home/verifier/cannbench_ws/venv`，设备 6，可在配置中调整。
`--model` 可指定已配置的 Workswarm 模型；省略时使用现有配置的默认模型。默认实施时限 2400 秒、
单次评测时限来自配置，默认收益门槛 1.5%。门槛是接纳策略，不等同于多次复测的置信证明。

```bash
python -m examples.cannbench.optimize_operator resume \
  --run-dir local_runs/exp-product-01 \
  --export-dir local_runs/exp-product-01-selected
```

导出目录必须不存在；保留初始化时生成的 `*-seed` 目录。
`product-result.json` 保存最终选中的快照，正式评测 JSON、执行日志、候选及决策
保留在运行归档中。Agent 的交付摘要存为快照中的 `delivery.json`，它不进入待编译工程。
失败或拒绝的候选不覆盖父本。Agent 后端或任务文件发生变化后，需要新建运行。

## 异步优化与评测

新实验可增加 `--max-deliveries 5 --max-pending-candidates 2 --evaluation-workers 1`，生成普通 default 编排与顶层 execution 配置。旧 `--optimization-flow pipeline` 仍接受，但新配方不再选择独立流水线编排。
默认一个生成任务在旧候选评测期间继续下一次优化；`--max-attempts 5` 表示最多五次优化尝试，
失败或无变化也计入。父本只从完整 Validation 已结束且正式晋升的版本中选择。被评测源码已固化，
Agent 继续编辑不会改变已排队版本。评测完成后继续按真实父本执行原 Gate，最终选取已验证最佳版本。

`RUN/receipts/attempt-N.json` 给出尝试终态及评测引用，同名 `.ready` 文件通知脚本读取。
自定义 Recipe 可配置 `execution.receipt_directory`（旧 pipeline 配方仍使用 `orchestrator.config.receipt_directory`） 为平台可写的绝对目录，
回执投递到 `<receipt_directory>/<run_id>/`，脚本按运行与尝试 ID 去重。
容器或远端脚本需要显式挂载或桥接该目录。通知可能重复，恢复不会为投递回执重跑评测。

持续保持四个独立诊断/交付任务、累计交付一百个候选，可使用：

```sh
--parallelism 4 --advancement independent --replenish-after delivery \
--unbounded-pending-candidates --evaluation-workers 1 \
--max-deliveries 100 --max-attempts 1000
```

1000 是失败余量在内的总尝试保护上限，不是交付目标；成功固化 100 个快照后停止生成并等待全部测评和 Gate 收尾。
无快照的 no_change 和生成失败不计交付，Filter/Gate 拒绝的已固化候选仍计交付。尾部按剩余额度减少并发，防止超发。
总预算或总尝试先耗尽时会提前停止并保留原因。父本继续受原 Select/Gate 规则约束，待测快照不能成为父本。

Agent 任务提示提供实时简略树索引的路径，平台副本位于 `RUN/evolution-summary.json`。
索引显示每次尝试的父本、诊断方向、实现说明、改动文件、交付序号、所处阶段及有无正式结果，不包含完整代码或私有评分反馈。
Agent 在选方向、实施和交付前重读，避免重复已尝试或待测机制；诊断报告以 `Direction: <一句话>` 开头。
实现 Agent 可按提示在 sidecar `COORDINATION.json` 中记录一句实际实现或回退说明，平台归档后用于索引；该文件不进入源码候选。
文本摘要最多 320 字符，显示前 12 个改动文件并保留总文件数；完整修改和源码仍从正式归档读取。
尚未声明方向的并发任务仍可能重叠，此索引用于协调，不是语义去重锁。

流水线沿用现有预算、受管执行与恢复；第一版固定启动时配置，运行中提交的 hotfix 不会在
重叠尝试间生效，也不提供轮末 checkpoint 分支。旧 default/tree_exploration 配方与既有运行保持原行为。

## 平台调度与共享工作区

`barrier + terminal` 等待一批任务全部结束；`independent + terminal` 在各任务测评和 Gate 完成后分别补位；`independent + delivery` 交付后即可补位。`--parallelism` 限制生成座位；正式测评数由 evaluation_workers 控制，探针不受这个额度限制。

`--execution-config FILE` 加载完整平台策略，例如：

```yaml
parallelism: 4
advancement: independent
replenish_after: delivery
max_deliveries: 8
limits:
  evaluation_workers: 1
  pending_candidates: 8
workspace:
  references:
    common_docs: /absolute/path/to/public-docs
  contributions: true
```

该文件替代其他调度参数，仍需 `--max-attempts` 覆盖交付目标。相对资料路径以生成种子目录为基准，建议使用绝对路径。原始 Recipe 将同一内容放在顶层 execution，并配置 loop.scheduling.quotas.search.frontier 容量覆盖 parallelism；CANN builder 自动计算容量。省略平台调度配置时维持原串行行为。

每条链路有独立候选和 state。公共资料在准备时冻结，阶段读取固定只读视图；Agent 在提示指定的 SHARED_OUTBOX 发布协作文件，成功后由平台归档供后续阶段读取。共享内容不自动进入候选；显式导入源码后才参与验证。演进摘要仍可实时重读。第一版支持当前 run 内共享和原生 Worker，不自动桥接容器或远端工作区；平台 execution 暂限普通 default 六阶段编排，专用算法保持原义。

## 验证边界

Train/Validation 使用同一算子的公开全量 case；同源完整证据可复用，明确标记
`shared-public-suite`；没有独立保留集，也不作泛化结论。Agent 获得公开分数，
当前不向其开放私有判分日志；Gate 只使用正式报告。

实现 Agent 可在同一 Optimize 内根据可选探针返回的编译、运行及精度诊断修复并复测；不要求先取得完整回执再交付。平台独立做正式全量验证，拒绝候选时保留父本。

两角色的外部 WorkSwarm 用量标记 unknown，不能把平台内部模型计量为零当成总费用为零；
本入口通过 max-attempts、Agent 时限和总时限约束运行。最终全量公开正确性验证由平台完成；可选探针用于提前调试，
它不是禁止 shell 命令的 OS 沙箱。容器 PID 1 有独立到期时间，即使调度者被终止，
Agent 也会在时限后结束；正常结束清理本次容器。

## 历史版本验证

完整 POSIX Kernel 已通过受控两轮验收：首轮接受改进候选，第二轮拒绝退化候选，
下一轮继承已接受源码，恢复不重复调用 Agent。相关旧接入回归 39 项通过，新增产物测试 12 项在 Linux 通过。

2026-11-09 还以宿主驱动相同组件完成真实 Exp 验收：Agent 只交付源码，平台在指定
NPU 机器自动验证。父本和候选均 20/20 正确，官方分数分别为 56.9251 和 56.7970；
候选未达收益门槛，平台拒绝并导出原父本。证据在 `local_runs/product-real-host-02/`。
该真实验收没有运行整套 POSIX CLI；CLI 状态机与真实 Agent/NPU 采用分别验证的证据。

随后已在统一运行镜像内完成真实完整 CLI：`exp-container-real-20261109-03` 经历选题、初始源码、真实 Agent 交付、平台自动 Gate 与最终导出。候选 20/20 正确，父本/候选分数 56.8079/56.9870，增益约 0.315% 低于默认 1.5%，因此拒绝并保留父本。部署和复现见 [统一镜像说明](../../examples/cannbench/docker/README.md)，宿主证据为 `local_runs/container-e2e-03-result.json`。


正式评估由 CANN Target 上传源码并执行测量，随结果返回 `score_receipt` 和原始报告。
Benchmark 校验源码、任务、条件和报告分数后接纳。有回执不重复测评；无回执时调用
同一测评执行器一次，已有但无效的回执直接报错。执行阶段承担
原测评超时；现成配方生成器已同步预算，手写配方也需将测量时间计入 `execution_timeout`。
恢复已提交的执行回执只重新校验评分。实现变更后新建运行，不修改旧冻结运行的身份。


## 平台维护尝试与经验

通用 AgenticMutator 可配置 `delivery_policy: platform`，CANN 新配方默认启用；未配置的自定义配方保持 `strict`。`checkpoint_bytes` 默认每阶段64MiB，源码按内容去重，达到配额后继续记录元数据并显式标记未保存；不能把未保存版本当作可恢复检查点。

每阶段归档 `attempt-source-<摘要>`、`attempt-trial-<序号>-started/result` 和 `attempt-index`。探针目的可选；不提交探针也能通过通用 `platform_checkpoint` 工具或 CANN `probe.py --checkpoint` 保存尝试。开始和最终工作区由平台自动保存。记录不要求 Agent 维护报告，不等于正式演进节点。一个版本可关联多个探针，只有最终选择的一份进入该流程的正式评估。

启用 `execution.workspace.contributions` 后，平台自动发布 `platform-experience.json`。共享视图提供最多20条、约16KiB的 `EXPERIENCE_INDEX.json`，默认阅读索引并按需查看相关详情。完整源码和试验档案留在平台归档，不直接塞入提示词。历史摘要默认只注入最近12轮。负面记录保留来源与适用条件，不把超时、编译失败或单例结果推断为整个方向无效。

源码检查点和工具记录组件不依赖 CANNBench，其他任务可复用；每个实验仍隔离自己的经验。跨实验复用通过显式导入公开经验文件或共享引用，不自动混入不同任务的记录，也不改变父本权限。用户取消、结束状态不明或越权文件变更不能通过超时恢复路径导入。平台主进程整体退出仍须按原冻结配置核实执行状态再恢复；本机制不伪造结束证明。

已有冻结实验继续使用原实现和提示词；升级实现后使用新配置和运行身份。

## 远端独立测评与回执

SSH 配置可设置 `eval.remote_execution: detached`（默认兼容值 `attached` 复用平台已有的脱离执行与短轮询路径），
`eval.receipt_poll_interval: 5` 设置补偿查询间隔，单位为秒。平台使用短连接提交固定
任务 ID，服务器保存不可变请求并独立执行，远端自身负责截止时间及子进程清理。
重复提交同一请求不会重复执行，任务 ID 相同但内容冲突会被拒绝。

结果先保存在远端 outbox，再携带任务身份、清理证明和有界正式评分报告回传平台。
回执接收器鉴权并持久化后才确认接收；任务最终更新和判分仍由平台完成。当前 SSH
接入通过只绑定测评机 loopback 的反向转发回传，不要求开放平台公网端口；此连接
中断不会终止测评。回传不可用时，平台以短连接查询同一任务并在落盘后确认接收。
缺少结束证明继续保持 uncertain，不以断线或退出码代替清理证明。超大报告或额外
profiling 工件不内嵌回执，仍通过独立短连接获取。

同一运行内完整、同源、同条件的父本公开成绩可供 Train 复用。已有完整 Train 报告
时 Rollout 直接引用，CANN 的同公开套件 Validation 成绩也可复用；缺少自动 profiling
只补采诊断，不重测完整分数。不同运行、源码或评分身份不自动复用。

新平台交付模式把 `delivery.json` 与 `project/DELIVERY.md` 的新说明单独归档，不作为
源码变化。源码未变时回执标记 `no_change` 并引用父本已有正式成绩，既不重复测评，
也不声称产生新版本或优化收益。通用收件箱与远端任务 spool 可被其他适配器复用。
