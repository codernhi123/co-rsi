---
name: corsi-algorithm
description: 为 CO-RSI 评估并接入新的演进算法（Operator、Orchestrator 或完整算法方法）；用于用户要求接入论文算法、移植外部演进策略、排查算法效果无提升或补齐算法所需底座能力与 Benchmark 的场景，覆盖能力评估、规范接入、离线契约测试、Benchmark 对照验证与文档沉淀。
---

# CO-RSI 算法接入

接入新算法前，先判断当前仓库底座能力能否承载目标算法，再按“能力评估 → 规范接入 → 对齐审计 → 离线契约验证 → Benchmark 效果对照 → 文档沉淀”推进。核心开发规范见[开发 Co-RSI](../../../docs/zh/how-to/develop-corsi.md#1-新增算法operator-与-orchestrator)，能力对照与集成点速查见[能力评估与内置集成速查](references/capability-checklist.md)。

## 工作边界

输入是目标算法说明（论文、伪代码或参考实现）、期望演进对象及验收目标。输出是能力评估结论、必要时的底座/Benchmark 缺口清单、算法实现、离线与真实对照证据及同步文档。

- 未完成能力评估前，不直接堆砌绕过底座的私有逻辑；仅属该算法私有的状态机、打分公式与提示词保留在 `corsi/algorithm/<algo>/`，不下沉到 `corsi/` 通用底座。
- **三个强制确认门禁**：
  1. **缺失通用底座能力（分两档处理）**：
     - **阻断性缺口（算法主干无法跑通，或必须修改 `corsi/` 通用底座代码）**：先停止直接改内核，列出缺口清单、对算法效果的影响与补齐方案（按 [corsi-design](../corsi-design/SKILL.md) 明确设计与兼容取舍），经用户确认后再由 Agent 按 [corsi-dev](../corsi-dev/SKILL.md) 开发补齐底座及单测。
     - **非阻断性缺口（不改底座即可用现有机制等价跑通主干闭环）**：以“能先接入先接入”为目标，可直接按简化方案完成接入与离线验证，但能力评估结论须如实说明存在待补齐底座缺口（不得自相矛盾），并在算法 `README.md` 六列表格及[跨算法底座能力缺口登记清单](../../agent-docs/notes/N-20261212-algorithm-substrate-gaps.md)中完整记录。
  2. **缺失合适 Benchmark**：先列出所需 Benchmark 规格（任务、数据源、评分协议及环境依赖），经用户确认数据来源与范围后再由 Agent 按 [corsi-adapter](../corsi-adapter/SKILL.md) 接入。
  3. **真实 Benchmark 运行**：Agent 准备对照配置、预算估算与执行命令，经用户明确授权（模型、预算、环境）后再由 Agent 启动实验并回收分析结果。
- **默认严格对齐原则（仅允许 3 类明确豁免）**：迁移论文或官方仓库算法时，算法逻辑、超参面、核心提示词模板、上下文构造、调度/并发语义、输出解析与重试、评估聚合与同分裁决、Scope/工具面及准入与选版规则**必须严格对齐原实现**；仅允许以下 3 类豁免，且必须在算法 `README.md` 未对齐六列表（见第 6.1 节）逐项登记并标注对应动作前缀：
  1. `**底座能力补齐**`：框架底座能力暂不支持（经门禁确认先简化实现，或已登记非阻断缺口、后续单独立项补齐底座）；
  2. `**刻意不对齐（隔离契约）**`：破坏公平对比或反馈隔离契约的内容（如泄露私有测试/答案补丁、将 Validation 的逐题输出/轨迹/诊断文本或任何 Test 信息送入模型诊断/优化阶段、绕过 Scope 或计量）；**注意**：依据 [S-05 三分评估引擎规约](../../agent-docs/specs/S-05-evaluation-engine.md)，Validation 的**汇总标量指标**（如 `val_score`）与接纳建议允许在 `Select` / `Gate` 阶段用于父本采样、Pareto 选择或准入（如 GEPA、HyperAgents 的 `select_parent`），不得误判为隔离违规而刻意不对齐；
  3. `**Benchmark 补齐**`：独立的数据集 / Benchmark 接入（归属 `corsi/adapters/benchmark/` 单独管理，不耦合在算法包内）。
- 不能仅凭单次真跑“涨分”判定接入正确，也不能在未做离线协议核对前直接归因于算法无效。

## 接入流程

### 1. 算法拆解与仓库能力评估

将目标算法拆解为 **演进对象、阶段策略、编排控制流、信息流与执行/计量需求**，对照[模块地图](../../agent-docs/README.md)与[仓库能力四维评估表](references/capability-checklist.md#一仓库能力四维评估表)逐项核对：

1. **判断接入粒度**：
   - 仅替换部分阶段策略 → 复用现有通用编排器（`default`、`multi_candidate`、`tree_exploration`、`artifact_group`、`composite`），只实现对应 `Operator`。
   - 需要新的种群/树状态、分支调度或停止条件 → 新增 `Orchestrator` 及算法专属 `Operator`。
2. **判断能力缺口与定档**：
   - **能直接接入，或仅存在非阻断缺口**：直接进入第 2 步，并按「工作边界」如实登记非阻断缺口。
   - **缺失阻断性通用底座能力**：触发顶部确认门禁 1，暂停直接改内核，待用户确认补齐方案后再开发底座及单测。

### 2. 规范接入实现

按 [corsi-dev](../corsi-dev/SKILL.md) 与[新增算法指南](../../../docs/zh/how-to/develop-corsi.md#1-新增算法operator-与-orchestrator)实现并装配：

1. 在 `corsi/algorithm/<algo>/` 组织 `config.py`、`orchestrator.py`（如需）、`checkpoint.py`（如需持久化 `archive` 或自定义分支/评分兼容性）、`operators/<stage>/<name>.py`、`recipe.yaml` 与 `README.md`；可独立复用的通用算子放 `corsi/orchestration/operator/<stage>/`。`recipe.yaml` 顶层须声明 `scope_limit`（`editable` / `readonly` 取 `"any"` 或闭合类别集合 `prompt` / `skill` / `tool` / `plugin` / `code` / `config` 的子集）、`orchestrator` 与 `loop`（`method_recipe()`、`corsi/orchestration/scope_limit.py` 与 `agent_lint` 严格校验；完整用户实验/运行配置中则**禁止**出现顶层 `scope_limit`），并在顶部注释写明算法可优化对象与 Scope 前置要求（算子支持时在算子 `config` 中同步标明 `optimization_object` 等目标字段）。**若参考了官方或外部代码仓库，在算法入口模块（`__init__.py` 或 `orchestrator.py`）顶部 docstring 标注仓库地址、具体版本（`commit SHA` / `tag` / `release`）及核心参考文件路径。**
2. 算子继承 `corsi/contracts/interfaces.py` 对应阶段基类，在 `normalize_config` / `prepare` 中完成装配期校验；算子随机性使用显式 `seed`，编排器模块须声明 `RETIRES_ORCHESTRATOR_SEED = True` 并从 `ctx.runtime.run_seed` 读取运行种子（`config["seed"]` 默认 `None` 仅作冻结旧归档恢复兼容，**不得在 `recipe.yaml` 或新实验 YAML 中写 `orchestrator.config.seed`**，统一用 `loop.run_seed`；外层轮数统一用 `loop.max_attempts`，不再写入 `max_steps` / `max_generation` / `max_iterations` 旧别名）。所有外部文件、模型与历史访问均通过框架注入能力完成。**移植论文/外部仓库算法时，应保持算法语义、数学公式与核心提示词协议等价，但 Python 实现代码（数据结构、控制流、辅助函数与注释）须按 CO-RSI 风格洁净室独立编写，避免逐段照搬上游源码却仅标 Huawei 版权而触发 openLiBing SCA `copyright` 告警；如确需原样复用上游受许可文件（如原版 Prompt 资产），须保留原作者版权声明并附上游 `LICENSE`（参考 `corsi/algorithm/skillopt/prompts/LICENSE`）。**凡因框架契约或范围取舍未能对齐的部分，必须如实登记。
3. 编排器使用 `runtime` 受管调用与稳定 `key`（按需选用 `call` / `submit_call` / `search`），通过 `record_candidate`、`commit_candidate_decision`、`finish_selected` 等接口提交完整证据链。若实现并发校验钩子 `validate_loop(config, loop)`，通过 `resolve_scheduling_config(loop.get("scheduling"))` 校验 `search_frontier` 与 `compute_slots` 配额；对照示例 YAML 开启并发时同步配置匹配的 `loop.scheduling.quotas.{search,compute}`。
4. 按交付入口完成注册：
   - **Recipe 交付**：通过 `module` / `name` / `config` 直接装配即可。
   - **仓库正式内置**：按[集成点速查](references/capability-checklist.md#二仓库内置集成点)登记 Operator/Orchestrator 短名、Experiment 方法、Checkpoint 与 Scope 约束（在 `recipe.yaml` 声明 `scope_limit`，由 `corsi/application/recipe/policy.py` 统一消费而不再逐算法硬编码；在 `corsi/application/native_methods.py` 与 `corsi/application/evolution.py` 中补充方法映射、算子编译及模块/网关适配；在 `corsi/kernel/checkpoint/binding.py` 登记 `checkpoint.py`，并补齐对应单测与对照配方）。

### 3. 对齐审计门禁（进入测试前必须完成）

实现完成后、进入测试前，逐项对照原论文与官方仓库核心源码做对齐审计；**若参考了官方或外部代码仓库，先锁定并记录所对照的仓库地址、具体版本（`commit SHA` / `tag` / `release`）及核心参考文件路径**，作为本次审计与未对齐清单的基准：

1. **逐项核对八个维度**：
   - **超参与开关**：原实现每个算法超参是否均有对应配置且被实际消费（禁止声明了却未生效的假参数）；
   - **提示词模板**：逐一核对核心 Prompt 文件，确认保真移植（含输出格式、约束条款与元目标分支），未私自大幅压缩改写；
   - **上下文与状态**：核对输入给模型的历史、轨迹、祖先补丁链与轮次状态是否与原实现一致；
   - **控制流与语义**：核对采样公式、并发执行（非假并发串行）、过滤/准入阈值、停止条件与选版规则；
   - **输出解析、编辑与容错重试**：核对模型输出格式解析、编辑动作及解析失败/空改动/报错时的重试或跳过语义；
   - **评估口径、聚合与同分裁决**：核对分数聚合方式、同分（tie）归属、重复评测与失败计分，以及 Train/Val 各自承担的角色；
   - **演进对象与阶段工具面**：核对面向的可编辑对象类别、阶段所需工具与改动上限是否在 `Scope`、`Filter`、`Optimize`、`recipe.yaml`（顶层 `scope_limit`、顶部 Scope 注释及算子支持时的目标配置）与 `native_methods.py` / `evolution.py` 装配约束中准确体现且相互一致；
   - **其他算法特有机制（通用兜底）**：逐段对照原论文方法章节与官方仓库入口代码，排查任何不落入上述 7 项的特有启发式、去重/缓存规则、外部钩子或边界处理，确保无遗漏。
2. **阻断与豁免登记**：
   - 发现未对齐项且**不属于 3 类合法豁免** → **阻断进入下一步，必须先补齐代码**；
   - 属于 3 类合法豁免 → 登记到算法 `README.md` 的未对齐六列表（见第 6.1 节），并在最后一列**先写明动作类型**（如 `**底座能力补齐**`、`**Benchmark 补齐**`、`**刻意不对齐（隔离契约）**`）。
3. **复杂算法只读复核**：对结构复杂或核心算法，可按 [corsi-review](../corsi-review/SKILL.md) 对照原仓库做一次只读复核。

### 4. 第 1 层验证：离线确定性契约测试

在运行真实模型前，按 [corsi-test](../corsi-test/SKILL.md) 完成离线 UT 与 ST，证明代码忠实于算法协议与框架契约：

- **UT**（`tests/unit_tests/corsi/algorithm/<algo>/`）：覆盖配置校验（含越界 `scope` / `scope_limit` 路径与类别组合；实现并发校验时覆盖 `validate_loop(config, loop)` 对 `loop.scheduling` 中 `quotas.search.frontier` / `quotas.compute.slots` 配额不足与充足的用例）、算子输入输出边界、随机种子确定性（基于 `loop.run_seed`）、关键非默认模式开关与故障注入（模型/Val 评测抛 `FAILURES` 不打崩、无 Val 证据候选不入池、异常与越权拒绝）。
- **跨模块契约回归 UT**：正式内置时须同步更新预期内置名单并运行 `tests/unit_tests/kernel/test_registry.py`（算子名单）、`tests/unit_tests/orchestration/common/test_operator_layout.py`（算法名单与默认配方校验）、`tests/unit_tests/kernel/test_recipe_scope_and_fields.py`（`scope_limit`、`RETIRES_ORCHESTRATOR_SEED` 与配方往返）、`tests/unit_tests/checkpoint/test_algorithm_checkpoint.py`（`checkpoint.py` 契约）、`tests/unit_tests/test_agent_lint.py`（`ALGORITHM_SCOPE_LIMIT` 与 `EXAMPLE_CONFIG_SEMANTIC`）与 `tests/unit_tests/scripts/test_st_markers.py`；修改 `.agents/agent-docs/` 受管文档时同步运行 `tests/unit_tests/test_managed_documents.py`；修改底座文件（如 `corsi/harness/transport/acp.py`、`corsi/harness/runtime/`）时必须同步运行对应底座 UT。
- **ST**（`tests/system_tests/corsi/algorithm/<algo>/`）：每条用例须显式标注 `replay_e2e` 或 `live_env` 之一（纯离线闭环用 `replay_e2e`），保持用例精简但必覆盖完整演进闭环、准入/淘汰（含**未做 Validation 的被拒绝候选**触发后续控制/反思收尾的路径）、**0-based `round-1` 落盘与末尾状态持久化、`attempt_started == attempt_finished` 零孤儿、`grade` 私有字段及 Val/Test 哨兵零泄露**、预算停止，以及**轮中中断 `--resume` 计量复用与 `branch(..., max_attempts=1)` 推进**（如需 HTTP 模型桩须复用 `tests/support/replay/`，禁止手写 LLM `BaseHTTPRequestHandler` 假桩）。
- **配置静态契约自检**：对新增的对照实验 YAML 运行 `corsi doctor --config <yaml> --components`（不发模型请求），提前排查必填算子参数（如 `direct_llm_patch` 的 `objective`）与组件绑定错误。
- **分级内核契约只读复核**：若本次接入**新增了独立 `Orchestrator`、`checkpoint.py` 或修改了 `corsi/orchestration/` 共享层**，在离线测试通过后必须按 [corsi-review](../corsi-review/SKILL.md) 执行一次独立只读复核，对照 `corsi/` 源码核查 S-05 脱敏通道、checkpoint 0-based 轮次与分支预算、`finish_attempt` 终态证据及异常兜底（单算子接入保持轻量可选）。

### 5. 第 2 层验证：Benchmark 效果对照

离线验证通过后，按 [corsi-experiment](../corsi-experiment/SKILL.md) 用真实 Benchmark 依次完成以下 4 项验证：

1. **Benchmark 适配确认**：查阅[正式支持清单](../../../docs/zh/reference/supported-components.md#可用的-benchmark)；已有匹配 Benchmark 直接选用，若缺失则触发顶部确认门禁 2，经用户确认后先按 [corsi-adapter](../corsi-adapter/SKILL.md) 完成接入与验收再继续。
2. **前置环境核对、授权与深度连通性探测**：
   - 在请求用户授权前，Agent 必须先**只读核对**运行前提是否就绪：项目独立 Python 环境（`.venv`）、模型凭据配置（`.env` / `CORSI_MODEL_ENV_FILE` 及所需环境变量如 `OPENAI_API_KEY`、`OPENAI_BASE_URL`、`MODEL_NAME`、`WORKER_MODEL_NAME`），以及（仅在显式启用容器隔离的配方中）Docker 与可选 `corsi-liteagent:latest` 镜像；有缺失时明确列出并请用户先补齐；
   - Agent 准备好对照配置（Baseline 与新算法使用**同任务、同切分、同模型、同预算**）、**分项列账的调用量/预算估算**（分别列出 Train 题次、Val 题次、Test 题次与 Worker 次数；对周期性验证的 `offline` 算法，检查示例 YAML 的 `eval_steps` 是否与每 epoch 步数 `ceil(N_train / batch_size)` 对齐，避免 Val 题次远超 Train 题次）及执行命令，提交用户确认授权（一次授权默认覆盖连通性探测、小规模冒烟与正式对照；若用户希望分阶段确认，则冒烟完成后先汇报再启动正式对照）；
   - 获得授权后，先通过 `corsi doctor --config <yaml> --components --deep --probe-model --model-ref <path>` 一次性验证组件与模型服务连通性（若配方显式启用容器隔离，再追加 `--image corsi-liteagent:latest`；`<path>` 须指向归一化配置中含 `api_key_env` 的路径，如 `worker.client.config` 或 `target.adapter.config`）。
3. **小规模端到端冒烟与公平对照实验**：
   - 先执行小规模端到端冒烟（参考规模：Train 4 / Val 2 / 1 轮），核对 `prepare` → `run` → `report` 全链路无设施故障，且日志、结构化报告、`README.md` 与 `changes.md` 产物完整；**同时核对冒烟的 Target 执行记录（trace / 请求日志）中，新演化的候选资源已被实际加载或调用（如 `read_skill` 触发或修改后的 prompt 生效）**，确认后再进入正式对照；
   - 确认冒烟无误后启动正式公平对照实验（**仅需 `Baseline` vs 新算法**，无需额外跑其他已接入算法的横向对照；启动前先检查本地是否已有同模型、同切分、同初始快照的 Baseline 归档可直接复用，新建 Baseline 建议使用算法无关目录名如 `local_runs/<case>/<variant>-baseline`；分别列账记录 Target 推理与 Worker 开发消耗）并回收报告（若用户偏好自行运行，则交付配置与命令并等待报告路径）。
4. **效果与产物核查**：
   - **有提升且产物合理**：确认 Test 分数提升、无数据泄露、无计量异常且 `changes.md` 改动可解释，视为接入成功。
   - **无提升或回退**：按以下顺序排查，修正后复测：
     1. 核对协议还原度（提示词模板、反思上下文、编辑步长、准入阈值、历史顺序与去重）；
     2. 核对候选资源是否实际生效于 Target 执行；
     3. 核对实验设定（Baseline 是否已饱和、样本过少导致方差过大、预算是否足以完成有效迭代）。
     4. 确认实现与实验设定无误后，如实记录算法在当前场景下的效果边界，不强行调参粉饰结论。

### 6. 文档与工程资产沉淀（提交前硬门禁）

只要完成第 4 步离线验证、准备提交代码或阶段性交付（**即便第 5 步真实 Benchmark 因模型服务/外部环境暂缓**），都必须在提交前先按 [corsi-doc-writing](../corsi-doc-writing/SKILL.md) 与 [corsi-test](../corsi-test/SKILL.md) 逐条完成以下 4 项收尾：

1. 编写或更新 `corsi/algorithm/<algo>/README.md`，且**必须包含以下四部分**：
   - **「算法简介与演进对象」专节**（置于文档靠前位置）：
     - **来源与参考版本**：写明论文名称/链接；**若参考了官方或外部代码仓库，必须写清楚仓库地址、参考的具体版本（`commit SHA` / `tag` / `release`）及核心参考文件路径**（与入口模块 docstring 保持一致），便于后续溯源与对齐复核；
     - **算法原理与核心流程**：简明说明核心思想、主要演进闭环（如选父本 → 诊断/反思 → 修改生成 → 筛选/评估 → 归档/选版）、关键配置参数、适用场景，以及**成本与调用量估算公式**（按样本数、轮数/分支数给出单轮或全程 Target 任务评估次数与 Worker 调用次数的简洁估算式，并注明另计开销如 Worker 多轮工具调用与最终 Test）；
     - **演进对象（RSI 重点）**：重点写清该算法在 RSI 中演进的具体对象是什么（例如：产物代码 Artifact、Harness 的 Prompt / Skill / Workflow / Agent 源码、是否包含自指演进的 Meta Agent / Worker / 父本选择器 / 集成脚本，或模型/跨层协同对象），以及在 CO-RSI 中如何映射到 `Scope` 可编辑路径与 `Target` / `Worker` 角色；
   - **「使用」专节**：
     - **接入方式与对照配置**：写明单文件实验配置与 Recipe 组合接入方式及对照示例配置说明；
     - **三类前置约束**：**数据切分约束**（Train/Val/Test 各自角色及非空/格式要求）、**Worker 能力要求**（纯模型 `direct_llm_patch`、文件编辑 Agent Worker 或自指 `candidate_snapshot`）、**Target 与 Scope 边界**（明确提示“当接入具体数据集/新 Benchmark 进行测试时，注意该算法仅支持/适用于优化哪些组件”，并写清必填可编辑路径、只读边界及是否需要 `trusted_model_gateway`）；
     - **常用命令与终态判定**：提供可复制执行的自检/启动/断点续跑/查看报告命令（`corsi doctor`、`corsi run`、`corsi run --resume --output ...`、`corsi report`），以及成功与正常淘汰的判定说明；
   - **「与原论文/官方仓库未完全对齐项」专节**：基于上述参考版本，用表格逐项写明「未对齐内容、原论文/官方仓库行为、CO-RSI 现状、原因、对算法效果的影响、如果要对齐需要做的事情」（最后一项须先标明动作类型，例如 `**底座能力补齐**`、`**Benchmark 补齐**`、`**刻意不对齐（隔离契约）**`）；若包含 `**底座能力补齐**` 项，同步在[跨算法底座能力缺口登记清单](../../agent-docs/notes/N-20261212-algorithm-substrate-gaps.md)中认领或新增记录；
   - **「合理适配说明」**：凡在迁移中对原实现做出的**任何合理变化**（包括提示词泛化适配、省略特定数据集变体、修正原仓库已知 Bug、以及评估/选版/存储路径向 CO-RSI 契约的适配），也须在 `README.md` 中显式说明。
2. 正式内置时同步更新 `docs/zh/reference/`（及对应 `docs/en/reference/`）下的 `supported-components.md`、`operator-catalog.md`、`orchestrator-catalog.md`。
3. 保留遵循统一 Schema 的可复现对照配置（如 `examples/searchqa/recipe.yaml` 及 `examples/<case>/variants/`：必填 `target.kind: agent` 或 `workspace`，使用 `target` / `worker` / `scope` / `orchestrator` / `evaluation.benchmark` / `loop`，禁止 `schema_version` / `agent` / `evolution` / `benchmark` / `training` / `mode` / `extends` / `artifact_stores` / `transfer_*` 等已移除顶层键，且通过 `agent_lint` 零告警校验），并在算法 UT 中校验其可加载性；如需纳入 RSI Lab 官方目录则同步登记 `corsi/application/catalog/catalog.yaml` 并更新 `tests/unit_tests/plugins/rsi_lab/test_rsi_lab.py`；涉及新增 `checkpoint.py`、动态注册或新测试组时更新 `scripts/ut_selection.json`。
4. 确认 Ruff、AST CodeCheck 与文档引用已通过 Stop hook 校验，另须人工核对[Python CodeCheck 规则](../../rules/python-codecheck.md)中无法静态判定的约束（如 `G.TYP.07`），并运行 `uv run --no-sync python scripts/select_ut.py --preview` 核对测试选例命中。

## 交付清单

交付时明确说明：

- 算法基本信息与参考基线（演进对象、核心原理与流程；若参考官方代码，注明仓库地址、具体版本 `commit SHA` / `tag` / `release` 及核心参考文件路径）；
- 能力评估结论（及已补齐或待补齐的底座 / Benchmark 缺口）；
- 接入范围（Recipe 入口或正式内置，新增/修改的注册点）；
- 两层验证结果（离线 UT/ST 命令与结果；真实 Benchmark 对照条件、Baseline vs 新算法指标与产物观察）；
- 文档与选测规则同步状态。
