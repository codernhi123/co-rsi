---
id: S-26-artifact-recipes
title: RSI Lab 产物 Recipe 接入契约
type: S
author: guoyork
author_email: yongkang_guo@pku.edu.cn
modules:
- rsi-lab
files:
- corsi/lab/tools/rsi_lab_core.py
- corsi/lab/tools/rsi_lab_api.py
- corsi/lab/static/app.js
- corsi/lab/tools/rsi_lab_records.py
- corsi/lab/tools/rsi_lab_snapshot_export.py
- corsi/lab/tools/rsi_lab_cannbench.py
- corsi/lab/tools/rsi_lab_cannbench_runtime.py
- examples/paper_refinement/rsi-lab-artifact.yaml
- examples/cannbench/rsi-lab-artifact.yaml
updated: '2026-12-01'
---


# RSI Lab 产物 Recipe 接入契约

模块机制与相邻边界见[Design](../designs/D-20261123-rsi-lab/design.md)。

RSI Lab 从官方案例清单发现 `examples/<id>/rsi-lab-artifact.yaml` 产物模板。通用模板引用其目录内的完整 CO-RSI YAML Recipe。插件先查找 `platform_root`，再查找安装配置中的可选 `artifact_runtime_root`。同名模板以首个运行时为准。模板和生成配置使用 `artifact:` 标识，与 Harness 的相对 Experiment 路径共存。

模板声明可提供显示信息、除 `target.source` 和 `target.context` 外需重定位的字段、作业内的写入路径、非密钥 Recipe 环境映射、所需变量及回退、运行镜像和可选子容器镜像。模板格式与示例见插件 README。目标资源从所属 checkout 以只读方式挂载，作业目录提供输出和缓存位置。需要执行生成代码的 Recipe 由自身的 Target 或评估适配器提供隔离。

`POST /api/experiment` 接收 `optimization_object: artifact`、`base`、`name`，以及可选的尝试次数、Token 预算、`operators` 和 `editable_paths`。场景目录的 `operator_choices` 按阶段列出该运行时注册的算子。继承阶段保留 Recipe 中原有的绑定和参数。`editable_files` 列出目标已管理、未排除且允许编辑的现有文件；提交 `editable_paths` 可收窄范围，其余可选文件转为只读参考。原有只读和保护规则继续生效。`preview-yaml` 返回只读的生效草稿，预览、保存和启动使用相同覆盖。框架初始化时校验组合，凭据通过环境变量传入。Harness 的高级 YAML 编辑适用于其 Experiment 配置。

`POST /api/start` 使用生成配置标识规划或启动对应作业。预演不创建运行目录，执行需要 `confirm: true`。产物运行在 Docker Linux 环境执行通用 `corsi init/run`，归档的身份、评估、尝试和快照沿用 S-11/S-12。已有准备结果的恢复使用原目录和固定的 Recipe。

`POST /api/artifact/export` 以运行名定位选中快照，在运行目录的 `exports/` 写入 ZIP 并返回本机路径。页面和 API 以同一份归档结果定位选中版本。导出包括该快照声明管理的产物文件和相对目录。

### 论文候选预览

产物实验详情的「论文产物」通过 `GET /api/artifact` 按运行名查询快照和相关评估、Filter 与 Gate 记录。指定 `snapshot` 后，`view=file` 读取所选文件及相对父稿的差异，`view=pdf` 读取该快照的构建状态。未找到缓存时返回 `built=false`，显式提供 `compile=1` 才请求在该运行绑定的产物运行环境中构建缺失的 PDF。页面显示构建错误或已有页图。PDF 缺失时下载返回 `PDF_MISSING`，渲染依赖缺失导致无页图时仍可下载已生成的 PDF。快照、差异及缓存身份见 [S-23](S-23-paper-refinement.md#5-候选差异与构建产物)。 [预览实现](../../../corsi/lab/tools/rsi_lab_core.py)

`GET /api/artifact?view=list` 按归档顺序读取可识别的快照、评分和阶段事件。读取时跳过无法解析为 JSON、顶层不是对象或缺少对象形式 `event` 的行。坏行前后的有效记录继续参与列表构造。

### 首页连接与目录就绪

首页使用 `GET /api/bootstrap?light=1` 读取平台连接设置，响应以 `catalog_pending` 标记目录尚未就绪。概览和实验记录可立即请求。完整模板、算子目录和环境检查在后台加载，新建实验与数据集导入等待完整目录。未指定 `light` 时返回原完整 bootstrap 结果。

场景目录按优化对象呈现。概览从已保存的产物模板标识读取场景名，并用固化 Recipe 的 `evaluation.primary_metric` 显示评分与趋势。相同运行的初始化和执行使用相同的容器主机名；评估器仍按自身契约校验运行环境。


CANNBench 场景通过 `runner: cannbench-product` 使用专用启动绑定。首个配对为 `level1/exp`，轮数在预览和启动时一致。启动依赖来自场景所属 checkout 的本机配置，缺项会阻止实际启动。正式结果与源码快照位于独立 Linux 命名卷。宿主公开状态包含阶段、官方评分和选中版本标识。结果导出从原卷物化选中源码并生成 ZIP。恢复核对原运行配置和输入指纹，并使用同一归档。


### CANNBench 手动算子选择

阶段候选由所属 checkout 的 examples/cannbench/config/operator_options.json 提供，继承项保留原有绑定和参数。通用诊断可选 artifact_agent_diagnoser 或 raw_passthrough，须搭配 artifact_agent；旧专用 CANNBenchMutator 已退役。ProductGate 的官方全用例正确性要求保持固定。预览、保存与启动包含同一选择，详情不再写死默认算子名。

自定义选择固化在运行 input/operators.json，通过只读挂载传入正式产品 CLI 的 --operators-config。选择只在 create_run 前装配，最终仍由框架 normalize_recipe 校验并归档；resume 使用原归档。启动说明明确通用 Worker 不隐含提供专用 profiler 工具。

prepare_seed 在 context/ 放入统一任务知识与目标；实际 CLI 准备时将验证后的任务知识包复制到 context/knowledge/，作为只读快照资源。generic Agent 继承既有 Worker 配置、超时及 UID 隔离，不改变任务评分、密钥传递、正式评估与恢复身份。

群体策略通过 artifact_group 编排，通用方法模板绑定 artifact_single_agent 并通过 config.session.enabled 启用按角色续接。普通单体配方的下拉候选不展示这些依赖 agent_id 的内部角色绑定或 group_lexicographic。构建群体 Recipe 参见 examples/tetris_group/README.md；本插件未新增一个绕过原 Recipe 的群体启动协议。

阶段候选由所属 checkout 的 examples/cannbench/config/operator_options.json 提供，默认继承 config/operators.yaml 的通用绑定。诊断可选 artifact_agent_diagnoser 或 raw_passthrough，实施为 artifact_agent，Filter/Gate 默认调用案例 `src/checks.py` 与 `src/gate.py` 中的任务函数。仅保留正式模式，准备完整知识与任务文件；Gate 保持官方全量正确性和性能增益要求。预览、保存与启动包含同一选择，详情展示实际绑定。旧专用实现已退役，引用其身份的旧运行不直接恢复，新任务新建实验。

### 通用群体方法与任务表单

corsi/orchestration/artifact_methods/artifact_group.yaml 注册为 artifact 专用方法模板 artifact_group，独立于游戏；方法只提供群体编排与执行默认值。任务须提供 context/task.json 多角色目标/编辑范围及 Target/Benchmark 群体评价接口。单体任务未声明多角色时方法显示不兼容。config/official_cases.json 登记 examples/tetris_group/rsi-lab-artifact.yaml，默认提供原六方向俄罗斯方块任务；任务仍拥有知识、规则、指标和原生运行镜像。

POST /api/experiment 的产物表单支持 method=artifact_group、orchestrator_config 和 operator_configs（按阶段的 JSON 参数补丁），以及并发字段 max_operator_calls/max_active_workers。参数逐层合并、拒绝明文凭据，预览/保存/启动共用同一路径；运行状态目录按 manifest.run_paths 固定到当前 /work 内。input_fingerprint=task_snapshot 在装配时按声明纳入的任务文件生成摘要。恢复继续使用原冻结输入。表单隐藏群体 Recipe 中未派发调用的 Select、Rollout、Diagnose 绑定。可选执行策略和参数来自运行时注册表及方法模板。 [群体绑定规则](S-11-recipe-assembly.md#39-显式绑定准备与冻结)

方法选择保留任务已有 Filter，匹配的原生会话与 Gate 配置继续继承任务参数；默认通用 Gate 使用 {agent}.score 最大化，其他任务应在算子参数里指定其实际指标及方向。俄罗斯方块继承自己的 rank/survival 标准。前端展示任务方向文件位置及编排/算子 JSON 参数编辑区。外部试跑按 [S-33 接管与作业控制](S-33-run-control.md#接管已有容器) 登记。

群体实验详情的逐角色成绩和原生用量见 [S-33 结果读取和同步](S-33-run-control.md#5-结果读取和同步)。

群体曲线统一使用实线，以颜色区分角色；全部显示时曲线及点的不透明度为 0.55，单独查看时为 1。相同成绩允许几何重合并混色，不偏移或改写数据。点击角色图例可单独查看，再次点击恢复全部；切换实验重置选择。

### 单体方法与任务函数装配

artifact_single 是通用单体产物方法。manifest 可通过 method_operators.<method> 覆盖任务的阶段绑定，并通过 method_runtime.<method> 覆盖该方法的运行资源映射（字段整体替换，不保留失效的原算子参数路径）。预览、保存、启动使用相同装配。方法目录输出任务方法阶段名，前端据此展示实际 Filter/Gate。

Paper 正式 Recipe 绑定 `artifact_diagnoser`、`artifact_patch`、`task_function_filter` 和 `task_function_gate`。选择通用单体 Agent 方法时，诊断和优化使用受管 Agent 协议，继续按同一任务 Filter、Gate 和 Benchmark 验证。生成配置把 `orchestrator.operators.filter.config.parameters.cache_dir` 指向本次运行的缓存，论文预览读取同一配置。已有预览可读取旧配方的平铺缓存字段。 [论文优化与裁决规约](S-23-paper-refinement.md)

目录查询在 Windows 宿主也须能加载 Harness 配置、编排元数据及方法范围；POSIX 锁与运行迁移依赖仅在执行相应能力时导入。配置查询不代表宿主支持 POSIX 受管执行，真实运行仍由 Linux 容器承担。[目录可移植性回归](../../../tests/unit_tests/plugins/rsi_lab/test_catalog_portability.py)中的 `test_harness_templates_and_method_availability_without_fcntl` 检查缺少 POSIX 锁模块时仍可查询模板和方法。

## 同方法与任务运行环境

新建表单选择与任务 Recipe 相同的通用编排方法时，继承任务已有的编排参数与阶段绑定，再应用用户覆盖，保留混合 Worker 和任务 Gate。群体任务分别配置 rollout_workers 与 optimization_workers。

任务 manifest 可用 runtime_python 指定容器内解释器，prepare/run/export 使用此值；未指定时沿用平台默认值。狼人杀模板登记为 artifact:werewolf_arena，编辑目标为 Harness 文件，不将狼人杀规则写入通用算子。



## CANN 多父本并行优化入口

CANN 任务在方法目录提供 `tree_exploration`，显示“多父本并行优化”；默认4个探索分支和4个测评Worker。表单分别提供 exploration_workers 与 evaluation_workers，均要求正整数，预览、保存和启动使用相同值。探索数绑定父本槽位、方向数及实现并发，测评数绑定批量评测派发。多父本选择与联合诊断只允许该方法；普通串行方法不接受这些不兼容绑定。新建CANN容器内存4GiB、无额外swap，旧运行恢复只使用冻结配方。

插件把方法、算子选择及并行数冻结在运行输入，将runtime-settings.json只读挂载给容器运行入口，传入正式CLI的optimization-flow/exploration-workers/evaluation-workers；恢复不重新覆盖这些CLI参数。当前CLI外部实验使用已有adopt能力按不可变容器ID与归档路径接管，不重启实验。列表、详情和自动刷新同步原归档。并行流程进度按逻辑轮次计数，控制步骤及多个分支不会增加轮数；每个分支的调用记录仍单独展示。


## 并行实验演化树展示

实验详情按归档的 optimization_flow 选择图形：tree_exploration 展示版本演化树，串行流程保留成绩折线。图形横轴为实际演化轮次（根为0，第一个探索轮为1），纵轴为所选split的primary_metric成绩；每个候选点仅以直线连接真实父代点，允许跨轮连接，不以树深度或布局行号代替数据坐标。无成绩节点只列状态，不绘制虚构零分。前端消费独立的 evolution_tree 公共投影，不加载框架实现类或私有产物。节点以探索 attempt 标识，重复快照也保留独立分支；selection / joint diagnosis 控制 attempt 不作为版本节点。父子关系由启动父本快照及首个生产该快照的 attempt 确定。

已提交状态以 evolution-round:*:commit 归档为准，未完成轮次保留虚线节点。当前选中版本来自运行终态或最后轮次提交记录。Train / Validation 成绩按节点归属展示，配对 parent-val 不充当候选成绩，无成绩显示待测评。图下方不再逐个列出节点按钮；自定义HTML悬浮卡沿用终端主题显示版本、轮次、分数、父本、相对父代分数差及提交状态；不使用浏览器原生title框，正文转义。悬浮卡不可捕获鼠标，视口边缘自动换边，支持键盘聚焦和Esc关闭，离开点位或滚动时隐藏。初始父本为中性色，各根分支有独立颜色，后代继承所属谱系色，连线同色。长图可滚动，同轮同分不扰动坐标。成绩需对应节点自身snapshot，不能使用该轮实现之前的父本Train结果冒充候选成绩。


## 模板目录缓存与刷新

bootstrap完整目录复用同平台根目录的成功缓存，缓存不含API随后附加的模型配置与凭据。60秒内直接返回，过期先返回旧目录并后台单次重建；首次等待构建。core版本变化使持久缓存失效。refresh=1等待完整刷新，导入模板/应用数据集/手动连接使用该入口。展示缓存不替代启动时配置校验。
