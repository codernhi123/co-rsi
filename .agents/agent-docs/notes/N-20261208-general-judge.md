---
title: 通用裁判器开发计划与实施记录
author: sun_yuqi
author_email: sunyuqi4@huawei.com
type: N
id: N-20261208-general-judge
designs: [D-20261105-benchmark-integration]
design_note: 外部03/04方案由用户确认；实现归属仓内Benchmark接入设计。
modules: [benchmark-integration, evaluation, paper-refinement]
files: [corsi/adapters/benchmark/ppteval/benchmark.py, corsi/adapters/benchmark/ppteval/runner.py, corsi/adapters/benchmark/ppteval/launcher.py, examples/ppteval/evaluate_files.py, tests/system_tests/adapters/benchmark/test_ppteval.py, corsi/adapters/benchmark/judge/pagination_ocr.py, corsi/adapters/benchmark/judge/gateway_usage.py, tests/unit_tests/adapters/benchmark/common/test_finalization.py, tests/system_tests/adapters/benchmark/test_gateway_recipe.py, tests/system_tests/adapters/benchmark/test_pagination_ocr_integration.py, corsi/adapters/benchmark/judge/planning.py, corsi/adapters/benchmark/judge/retrieval.py, corsi/adapters/benchmark/judge/tool_judge.py, corsi/adapters/benchmark/judge/paper_profile.py, corsi/adapters/benchmark/judge/collection.py, corsi/adapters/benchmark/configured/pairwise.py, tests/acceptance/configured_judge/validate_capabilities.py, tests/unit_tests/adapters/benchmark/common/test_capabilities.py, corsi/adapters/benchmark/configured/benchmark.py, corsi/adapters/benchmark/judge/checks.py, corsi/adapters/benchmark/paper/judge/pairwise.py, corsi/adapters/benchmark/humanevalplus/benchmark.py, tests/unit_tests/adapters/benchmark/common/test_configured_judge.py, tests/unit_tests/adapters/benchmark/humanevalplus/test_humanevalplus.py]
---

# 通用裁判器开发计划与实施记录

## 一、依据与边界

基线 develop@229de10；开发分支 codex/general-judge。用户于2026-12-08授权实施，允许必要重构，不授权提交或推送。
公共能力统一输出评估事实，任务保留领域量表；沿用grade、Pairwise、Gate和版本提交。结果按权限提供给改进端，不另造Train反馈评估器。外部Reward Engine暂不作为依赖。MCTS只作为公共结果的潜在消费者，不改其算法。

## 二、开发单元与验收

| 单元 | 内容 | 验收 |
| --- | --- | --- |
| G1 基线 | 论文、SWE-bench评分、公共评估与Pairwise现有测试 | 记录原有失败；未启动真实容器不称为SWE-bench全量复现 |
| G2 公共机制 | 提取调用、重试、计量、缓存及双向结果归一化；保留论文量表 | 原响应对应原结果；旧导入保留兼容入口但不保留重复实现 |
| G3 通用检查 | 来源绑定计划、证据、规则、LLM/VLM与结构化报告 | 逐项状态与覆盖明确；无效输出不当成功，硬失败不被均分抵消 |
| G4 集成 | 使用已有Benchmark和报告契约，按权限输出 | 原生路径不重复判分；报告归档、上下文身份及关键门禁有效 |
| G5 场景 | 论文迁移、代码原生回归、办公及未预设文本任务 | 工程样例覆盖正常、缺陷、未知与设施故障；效果与工程分开 |
| G6 收尾 | 回归、检视、spec与使用文档 | 明确通过、失败、未验证范围和残余风险 |

## 三、依赖与实现选择

G1→G2→G3→G4→G5→G6。先只读核对复用点，再确定新增模块；普通Python函数和少量数据结构，无新服务、数据库或插件平台。重构不同时改变论文评分提示与阈值。
通用任务依据明确要求配置检查器，不凭任务类别硬编码。缺少能力记录覆盖缺口，不用模型猜测补齐。模型标准提取和自主工具调查不作为稳定判分前提。

## 四、进展与证据

- 已完成仓库盘点，工作区初始干净；已按uv sync --locked建立环境。
- 基线测试：159 passed，12 skipped；跳过均为缺少可选swebench依赖，命令与候选回归范围相同但不包含新增公共测试。
- 公共调用/缓存/双向归一化提取完成；配置型Benchmark、逐项检查、权限投影及Recipe链路已实现。工程验证见第六节；真实模型效果仍未验收。
- 真实模型裁判质量、多格式真实渲染及完整SWE-bench环境：尚未验证，不作效果承诺。

## 五、实现选择与未验证范围

- 提取client/cache为唯一公共实现，旧路径仅模块别名，兼容现有调用和测试。双向归一化公共化，论文提示与维度不迁移到通用默认标准。
- 原生SWE-bench已有完整grade接入，不增加无价值包装层；运行原有评分回归验证。
- 新增configured Benchmark供无原生评估的任务使用；规则、来源、权限冻结，结果复用TaskScore与正式Gate，不修改Evaluator内核。
- 新增提案式标准生成，只校验明确来源/证据/方法，不声称自动生成标准完整；不自动开启反馈权限。
- 办公当前实现CSV求和与PPTX精确定位数值核验，以及已有PNG向VLM传递。不包含内建渲染器、PDF/OCR、Excel公式引擎。
- 服务器无CORSI_JUDGE_MODEL/BASE_URL/API_KEY，也无libreoffice/soffice/pdftoppm。未执行真实模型效果、PPT渲染或专家一致性实验；不将工程样例当作通用效果达标。
- 本轮保留论文现有评分标准，未用未经校准的新主张/实验量表改变正式评分。领域质量打磨需在真实参考样本与模型可用后另行校准。
- 未改MCTS算法；compare_text可由Plan/MCTS调用方使用，但节点价值映射与改进策略仍由消费者负责。

## 六、验证记录与交付状态

候选为codex/general-judge未提交工作区；基线229de10。使用仓库uv.lock建立的Python 3.12环境。未运行格式化、静态检查或全仓无关测试；未提交或推送。

| 范围 | 结果 | 证据 |
| --- | --- | --- |
| 开发前论文、SWE-bench评分、评估恢复与Pairwise接线 | 159 passed / 12 skipped | .cache/validation/general-judge-baseline.xml |
| 实现后同范围加新公共检查及Recipe | 185 passed / 12 skipped | .cache/validation/general-judge-regression.xml |
| 最新公共检查与Recipe专项（含中断恢复） | 27 passed | .cache/validation/general-judge-final-integration.xml |
| 加强中断恢复断言：不新增已归档候选的评分报告 | 1 passed | .cache/validation/general-judge-interrupted-resume.xml |
| Benchmark绑定、注册、论文注册、执行契约 | 49 passed | .cache/validation/general-judge-binding.xml |
| 最终公共单元测试，含视觉缺证据及重复列/键拒绝 | 27 passed | .cache/validation/general-judge-final-unit.xml |

上述范围相互重叠，不相加为独立用例总数。12项跳过与基线一致，因未安装可选swebench；不代表真实SWE-bench容器任务通过。最终公共单元测试在后续小范围加固后重跑，论文调用与归一化实现未再改动。

检视围绕任务/执行身份、私有信息投影、无效模型输出、关键约束与质量分分离、原生评分保真、换序冲突、归档与恢复。已修复JSON重复键、CSV重名列及缺图VLM误走模型的问题。独立源码检视不替代专家效果评估。

可交付：公共机制重构、配置型检查与现有正式链路接线，以及来源/字段/隐私/故障/恢复工程验证。
待验收：真实模型准确性、论文新量表收益、办公渲染质量与未预设领域的专家一致性；不能将字符串规则示例当成跨领域语义能力证明。

## 七、定位入口

- 使用说明：examples/configured_judge/README.md；最小任务清单：examples/configured_judge/tasks.json。
- 当前契约：[S-39](../specs/S-39-configured-judge.md)。
- 对应公共源码：`corsi/adapters/benchmark/judge/`；Benchmark 接入：`corsi/adapters/benchmark/configured/benchmark.py`。
- 论文调用和缓存旧导入地址保留薄兼容，公共实现唯一；未迁移历史评分标准。


## 2026-12-09：真实 L2 小测后的修正与复测

### 原因与处理

上轮真实调用中，同文正向比较虚构缺失表格行，反向判平局，被合并为冲突。当前对完全相同的比较输入添加确定性平局规则，记录哈希，不调用模型；只比较输入文本，不泛化为附件或整体快照等价。论文和公共文本比较均处理同文。纯模型校准允许显式禁用规则；不是调整模型质量阈值或放宽解析。

上轮一个反向输出为 bad dimensions。现细分缺少预定义维度、额外键数量和非法值所在维度；不输出未知键/值或完整响应。不能由旧日志倒推出具体错键；本轮未再出现该错误，不宣称已提升模型格式服从率。

上轮同文样本使用同版本ID，在调用后报告校验失败。输入身份校验移到调用前，校准批次预先检查全部样本和文件。旧目录成功缓存与失败记录对账共7次请求、32284输入token、12279输出token；费用未知。新校验防止本次已知漏记路径，不声称处理了所有进程崩溃计量问题。

### 实际验证

- 论文模块116项通过：`.cache/validation/judge-fix-paper.xml`。
- 增补批次预检与零调用汇总后，校准15项通过：`.cache/validation/judge-fix-calibration.xml`。
- 公共裁判、Pairwise挂点、论文Recipe、配置型Recipe及恢复32项通过：`.cache/validation/judge-fix-integration.xml`。以上范围有重叠，不累加。
- 真实模型为服务器现有 DeepSeek-V4.1-Flash-1017。独立输出目录 `local_runs/judge-acceptance-20261209-fix/`；每方向一次，无自动重试；原记录保留。
- 正常流程：数字修正、反向损坏、两组同文共4组符合预期，其中2组规则决定、2组模型比较；真实请求4次，18448输入token、3040输出token。
- `--probe-model-on-identical`：同样4组均交模型，4组符合预期；真实请求8次，36896输入token、14192输出token。本轮小样本没有复现前轮幻觉，不能归因为模型能力提升。

### 兼容性与剩余边界

新建论文条件增加比较版本与exact_text_rule标记；历史未声明规则的条件保留旧双向行为。规则报告calls为空、decision_basis和文本哈希明确；校准汇总分开记录规则和模型数量。使用纯模型探针继续测偏差，避免规则遮蔽模型缺陷。Gate和量表阈值未修改。

样本仍来自一篇虚构论文，正反数字对并不独立；没有独立人工标注，没有实际运行完整真实L1/Gate演进。本轮修正仅解决可确定的同文判断与已知输入校验问题，非同文的幻觉、证据定位可靠性、跨论文效果仍需进一步验收。没有扩展办公格式，没有提交或推送。


## 2026-12-09：两篇外部示例论文的L1/L2效果验收

复用服务器AI Scientist中的rl_lr_adaptation、weight_initialization_grokking两篇自动生成示例论文。按文内表格固定事实修正、反向退化、等价改写六对；标签与源码哈希在请求前冻结，表格数值通过程序核对。不是独立专家标注，不验证外部实验真值；正反版本对相关。

当前真实模型L2六对均符合预期。四份原稿/修正版各执行General及Experiment五次采样；首轮52次请求，学习率原稿一次响应缺contribution导致L1无效，Gate初次只接受一组修正。仅补该无效样本一次，其他成功采样缓存复用；补测后两组修正均获现有Gate decide函数接受，两组退化均拒绝。学习率2.770→2.970，初始化3.885→3.945。学习率父本有离散标记、候选没有；现有策略仅检查候选离散。本轮保持策略不变。

最终53次请求，输入419713、输出205267 token，费用未知；无传输错误，一次格式无效。实验关闭自动格式及传输重试，评分维度、权重、五次采样和离散阈值沿用原配置；本轮无重试的首次可用率不能当作默认生产配置最终可用率。

证据：local_runs/judge-acceptance-20261209-cross-paper/ 下的labels.json、label-checks.json、implementation.json、l1.jsonl、l2.jsonl、summary.json、l1-recovery.jsonl、recovery.json、metrics.json和ASSESSMENT.md。原始与恢复结果分开保存。该运行是实际模型评分加Gate策略离线回放，没有正式评估报告提交或运行时版本晋升；没有修改生产代码或扩展格式，不另跑无关回归。

下一步优先确认同版本跨批次稳定性、父本离散影响与独立标签；不能凭这两篇样本调阈值或宣称通用效果达标。


## 2026-12-09：SWE-bench Verified三题验收（官方环境阻塞）

数据经HF镜像下载固定版本，选psf__requests-1921、pallets__flask-5014、pytest-dev__pytest-6202，构造参考/破坏/行为保留注释对照共9份补丁并验证可应用。通过当前公共EvaluationPlan/Evidence/evaluate执行9次真实模型判断，在原生测试前冻结报告哈希；模型不读取标签、测试补丁或测试结论。参考补丁中Flask和pytest判pass，Requests判fail；六个其他补丁判fail。Requests分歧源于返回dict破坏原映射类型的附加质量约束，隔离函数复现属实，但尚不能归类为相对于官方成绩的误判。

Docker可用，安装swebench==4.1.0与依赖到现有venv；锁文件与生产代码未改。官方三题实例镜像拉取240秒未完成；DaoCloud白名单拒绝，另一镜像服务180秒超时。真实SWEBench.prepare/create/grade单题冒烟150秒返回AdapterError、score=null，未产出官方报告，未把基础设施失败当作补丁0分。结束检查无测试容器、评估进程或本次拉取进程遗留。官方评分与Gate验证未完成，模型相对官方结果的准确率未计算。

证据位于local_runs/judge-swebench-verified-20261209/，含provenance.json、候选清单、model-frozen.json、model-reports.jsonl、requests-type-probe.json、native-smoke.json、镜像日志、summary.json和ASSESSMENT.md。模型用量9次、输入83604、输出15825token。后续需预置三题官方镜像或可用下载通道，恢复单题冒烟后再跑九份补丁。未commit/push。


## 2026-12-09：镜像重试期间补齐公共裁判边界

用户授权在后台尝试镜像的同时继续实现。此次只修复既有方案内的执行、异常与准入保证，不扩展格式、不调整论文量表或Gate阈值。

- 先执行确定性规则，再执行LLM/VLM。旧实现按配置顺序执行，前面的模型可能耗尽预算，导致后续硬规则未检查。结果重新排回声明顺序后再聚合，保留逐项权重对应。
- JSON指数溢出、CSV求和/单位缩放溢出不再传播成整个评估失败，而是对应证据error；过大整数由数值检查返回error。模型证据序列化失败只影响该检查，零模型调用、零用量，其他检查继续。
- 示例Gate要求父子各自提供显式非空条件映射，避免两个缺失conditions被误当成可比。
- 配置型判分标识升级configured-checks:v2，grading protocol=2，防止旧准备结果静默使用新语义。v1运行需保留原实现恢复，或新建目录重新评估；新v2运行恢复继续复用已完成报告。没有修改论文原判分阈值。

验证证据：新增8个负向用例修改前全部失败，日志.cache/validation/judge-boundaries-before.log。修正后公共模块37项通过；补充版本身份验证后，最终公共模块及真实Recipe/中断恢复40项通过（judge-boundaries-final.xml）。论文、SWE-bench评分接口和配置型Recipe回归157项通过（judge-boundaries-regression.xml）；用例有重叠不累加。这些是工程正确性证据，不是模型精度或SWE-bench官方成绩。

此次自检覆盖执行顺序到聚合、采集异常到逐项状态、条件一致性到Gate、判分版本到prepare/create与恢复；没有格式化、静态检查、commit或push。镜像重试日志位于local_runs/judge-swebench-verified-20261209/retry-code/，限时420秒，仅拉取Flask实例，不重跑已冻结模型判断。

本轮镜像重试结果：420秒后超时，退出码124；结束检查无测试容器、无可用SWE-bench实例镜像。未启动官方测试，原冻结模型报告未改变。


## 2026-12-09：固定 HumanEval+ 的代码裁判首轮交付

用户确认先固定 HumanEval+ 研制代码裁判。复用已有原生Benchmark、公共模型检查和TaskFunctionGate，新增 `corsi/adapters/benchmark/humanevalplus/`、`examples/humanevalplus_judge/` 及对应UT/ST；不修改Evaluator或论文评分语义。Recipe模块接入，不称为Experiment自动接入。

数据取官方HumanEvalPlus v0.1.10，解压JSONL SHA256为42526ec0e7d5f3ee0b06d6ced98f8c8bae3d76519151bfb3d36f79010645bd7f。GitHub release assets API获得原始发布包；曾下载HF官方组织转换格式作核对，但不用于最终判分。镜像在已有本地基础镜像上安装EvalPlus测试内核依赖，不拉取SWE镜像。

固定HumanEval/0–4及每题三份候选，共15份。模型先盲判并冻结，原生测试后运行；模型与原生测试结果15/15一致，5通过、10失败，无未知。2份边界错误仅增强测试发现。15请求，7532输入/5694输出tokens；费用未知。Gate回放5修复接受、5退化拒绝、5同值不晋升；不是正式版本晋升。正式create_run/evaluate/resume对5份参考实现完成归档并复用已完成结果。

检视后加固进程输出限制、清理预算和私有挂载文件读取权限，按EvalPlus 0.3.1默认1秒最小时限与4倍参考时间重新跑完整15份原生候选和正式5题。先前原生结果保留，最终文件带-final，模型判断不重跑、不修改。通过26项HumanEval UT及4项真实Docker ST；此前同范围加公共裁判/论文双向比较共101项通过，新增4项门禁条件负例后专项26项UT通过。证据`.cache/validation/humanevalplus-final.xml`及`humanevalplus-final-unit.xml`。没有运行格式化/静态检查。

当前效果只支持受控5题接入验收，不证明裁判泛化达标；没有运行全量164题、完整自动演进、宿主强杀后的容器接管恢复或防作弊攻击评测。异常未完成评分不自动重试。详细结果为`local_runs/judge-humanevalplus-20261209/ASSESSMENT.md`；当前契约见[S-40](../specs/S-40-humanevalplus-judge.md)。工作区未提交或推送。


## 2026-12-10：组合接入、正式比较与 PPT 验证

用户要求继续补代码，并将办公 PPT 纳入验证。本轮不修改内核，不提交或推送。

- configured v3：冻结公共判断／提示／解析／采证源码摘要、Python 版本，按需固定渲染镜像 ID；旧 v1/v2 不静默恢复成新实现。
- HybridBenchmark：确定性无模型原生评估器与配置型检查共享任务、分别冻结、组合归档；输出 native.*、checks.*、native_pass。暂不支持模型型原生评估器混合计量。
- ConfiguredPairwiseEvaluator：正式 Pairwise 读取声明快照文本，双向比较、归档、恢复；公共 policy 提供方向、改善、上下限、退化及可选比较条件。原生／必需检查失败或判断未完成不能因省略阈值而绕过；Gate 返回决定，运行时继续负责提交。
- office/render：全页结构清单、明确坐标边界、LibreOffice/Poppler 固定镜像渲染、源文件与图像摘要对应。未支持分组／旋转／继承布局时边界未知；实际遮挡由声明 VLM 检查判断。FrozenArtifactsTarget 发布快照文件，不生成新内容。

工程验证：279 项相关回归通过；补充 Gate 保护后 14 项专项通过（与前者重叠）；真实容器最终 7 项通过，覆盖 HumanEval 原生／混合评分、恢复、超时和私有测试保护，以及 PPT 渲染归档／恢复。结果见 .cache/validation/general-judge-dec10-regression.xml、general-judge-dec10-policy.xml、general-judge-dec10-native-final.xml。PPT 集成首轮因测试配置使用不存在的 exists 方法失败；修正为已有方法后通过，原始记录保留。

真实 PPT 结果：local_runs/judge-ppt-20261210/ASSESSMENT.md。2 个合法变化、5 类有效缺陷均得到预期结果；其中遮挡需真实图片才能识别，数字错误由源数据规则发现。另一个初始 outside 构造未产生真实越界，排除缺陷统计并保留报告；clipped 缩框未导致实际裁切，按合法变化处理。8 次模型调用含无效构造，8560 输入／5778 输出 tokens。仅第二页做视觉检查，不称为任意办公任务已可靠覆盖。

剩余：扩大真实生成 HumanEval 候选与独立保留样本；HumanEval/PPT 真实 Optimize→重新评估→晋升闭环；完整标准准备流程、复杂文件／长证据、受控工具调查、论文证据专项。当前工程测试不替代这些效果验收。


## 2026-12-10：按优先级扩样、真实闭环与办公扩展

授权顺序：HumanEval 扩样→真实修改晋升→复杂 PPT→其他格式。本轮仍不提交、不推送。

P0 实验：HumanEval/5–12 共16候选，生成与裁判不读私有测试；开发/保留各4题，全部判断先冻结再评分。原生9通过7失败，2处分歧；公开反例核验确认1个模型漏放（连续空格）和1个原生覆盖缺口（空字符串），后者不是确认的模型误拒。见 judge-humaneval-generated-20261210/ASSESSMENT.md。

P0 闭环：新增 task_splits；真实模型一次修改，Train=13、Val=14、Test=15。Val 0→1，Gate接受、运行时晋升、独立Test=1，完成后恢复不重复；实际 mutation-input 检查无参考答案/隐藏测试且反馈只含Train。原始账本对确定性无模型调用记未计量；实际Worker一次2163输入/606输出token，不能把已知费用0说成免费。见 judge-humaneval-evolution-20261210/ASSESSMENT.md。

P1 复杂PPT：新增表格/图表提取及来源类型说明，5个真实渲染样本分别覆盖数据错误和视觉遮挡，判断符合预期。早期合成包失败已保留，未计入模型错误。见 judge-ppt-complex-20261210-v4/ASSESSMENT.md。

P2 文件：新增DOCX正文、PDF指定页文字层、XLSX存储值/缓存区分及显式UNO重算。重用office_job；派生镜像补Calc与python3-uno。发现单纯转存保留缓存，改calculateAll后3个集成案例通过（正确公式错缓存、错误公式伪正确缓存、未知函数）。见 judge-office-20261210/ASSESSMENT.md。

剩余优先级：先将已确认反例纳入开发回归并用新的独立保留集校准；补PPT自动修改晋升与真实复杂办公资料；再补标准准备确认入口、长证据覆盖、多步工具取证；之后论文论点/实验/引用专项、多产物联合比较、Harness/Model实际接入和中途强杀恢复。OCR、复杂Excel/图表兼容不称为已完成。效果、实现、工程回归分别记录。

本轮最终回归：304 passed（124.43秒），结果 .cache/validation/general-judge-priority-final.xml；含本轮扩展及论文、原生、混合、Pairwise、恢复兼容。格式化/静态检查未运行。S39/S40/N文档校验通过；临时Git索引校验，真实索引未暂存。


## 2026-12-10：标准准备、长证据、工具核验与领域／多产物实现

用户授权继续既有03方案的缺失能力，依次实现标准准备、长文定位、工具核验、论文专项和正式多产物比较；不新增框架、不改旧论文量表、不commit/push。共用采证从配置型评分抽取为collection，避免比较端复制转换和渲染。

- planning：复用propose_plan，补草稿／摘要／明确审阅确认，确认清单直接进入prepare；保留旧人工配置。未确认或篡改草稿拒绝执行，不自动构造新代码检查器。
- retrieval：字面全范围搜索、原始行窗口和未读区域；长证据没有命中不能推导语义不存在。新增text_search/text_lines及完整阅读策略。
- tool_judge：六种只读工具，限声明证据、步数、阅读量、图片数和总时限；逐次轨迹、覆盖及用量归档。越权error，预算不足／必要完整阅读未完成unknown；私有观察沿既有Train边界隔离。
- paper_profile：已有明确任务条款生成引用键、数值事实和结论范围配置。不给旧L1/L2强行换量表，不声称已自动复现实验或建立全文关系图。
- comparison／configured Pairwise：旧文本paths兼容，新增sources对称采证并双向比较文本、结构数据和图片。缺证据invalid，同选定证据相同只判该范围tie；Gate硬检查继续生效。

真实验收进行了四轮，保存所有原始协议、实现快照、失败与用量。前两轮修正脚本产物目录与LaTeX未转义百分号；随后纠正数值与结论范围的交叉归因，不改旧标签。最终v4 12/12受控案例逐项匹配：8论文、2长文、2组PPT＋数据比较；60请求，47915输入／7173输出tokens。四轮共149请求，123831输入／21894输出tokens，费用未知。v3样本参与后续校准不再作为独立保留集；v4新增2份未参与先前修正的样本仍是受控素材，不外推业务准确率。

真实模型生成草稿另经实际审阅确认后，prepare/grade完成正反2份文本验收。证据local_runs/judge-standard-review-20261210；综合结果local_runs/judge-capabilities-20261210-v4/ASSESSMENT.md。

工程回归327 passed（judge-capabilities-final.xml）；最终新增边界25 passed（judge-capabilities-boundaries-final.xml）；正式文本及多文件sources→Pairwise→Gate→promoted→中断恢复2 passed（judge-capabilities-pairwise-final.xml）。集合有重叠，不累加。全量后仅论文模板提示语义调整及新增2条边界/多文件ST细化，相关最终专项已通过；无格式化或静态检查。

检视重点：新方法从plan校验到调度、用量合并和权限投影；准备摘要和新实现身份；长证据覆盖不能被下游读取清零；工具不得访问未声明材料；派生图像来源、正式比较报告及运行时恢复。发现并修复新require_full_read布尔参数误被文本参数校验拒绝，负例测试覆盖。

剩余：语义检索／全面位置覆盖、真实长论文与专家对照、跨文件自动来源映射、复杂办公/OCR、PPT真实自动修改晋升、Harness/Model实际接入与宿主强杀接管。新增工具只在证据上调查，不含任意Shell/网络。源或提示变化需新prepare，历史运行仍绑定旧实现。


## 2026-12-10：五项公共能力补充

用户确认按“混合计量与标准准备→工具扩展与位置映射→统计比较与Gate”继续实现。本轮沿既有03方案，不要求重新确认，不提交或推送。

实现：Hybrid支持metering=external的原生评分器；native/checks分开归档与记录用量，分配native_budget_fraction，共享总预算，失败保留先前事实。Evaluator兼容token_usage.components，按模型分别入账，保留旧单回执调用身份；无效部分不抹掉已知计数。标准草稿增加逐句字面覆盖与歧义提示，确认时对缺口填写resolutions；提供数值一致性/来源支撑模板和修订关联。新增file证据与inspect_file受控回调，按需解析、PDF定位、PPT渲染、XLSX重算，沿既有隔离与权限。新增DOCX段落XML索引、PDF词bbox和XLSX有界区域。新增固定配置的配对task-cluster bootstrap，通过正式TaskFunctionGate使用，不写版本状态。

实际验收：judge-public-completion-20261210，3/3受控案例符合预期。真实模型为DeepSeek-V4.1-Flash-1017；原生回答与附加文件检查各自判定，覆盖错误公式伪缓存、回答错但文件对。工具真实解析PDF坐标并进行UNO重算。12请求、11785输入／1087输出tokens，费用未知。该批只用同一模型，异模型身份计量通过工程测试而非效果对照。

回归：大范围489通过、1项旧恢复测试2秒评分超时（completion-final.xml）；不改代码/时限单独复查两个分支均通过（completion-resume-recheck.xml）。检视加固后94项边界/Evaluator测试通过（completion-review-final.xml）。正式组合计量恢复与统计Gate两项通过（completion-managed.xml），回执加固后组合恢复另复查（completion-meter-managed-final.xml）。集合重叠不累加。

检视发现并修复：采证异常的metadata初始化；组合回执部分无效时保留有效用量且规范化可再读；原生返回无效结构时写失败证据；原始file元数据不得直接交LLM判内容通过。工具resolver重复请求在单次grade内缓存，避免同路径派生归档重复计算。

受影响契约S05/S06/S39同步，README增加配置入口。新增正式统计Gate用例为合成任务，只验证接线和状态机，不证明统计泛化。gateway模式原生计量、DOCX渲染页映射/OCR、复杂格式兼容、真实业务独立验收与宿主强杀接管仍有边界。旧prepare因实现摘要变化须按旧源码恢复或新建评估；不覆盖既有结果。


## 2026-12-10：Gateway、分页、OCR与独立公开资料

续接既有03方案和本实施记录，未新增评估服务或晋升路径。新增gateway组件模式保留与可信审计转回执、DOCX实际分页映射、PDF/PNG OCR；复用已有采证与计量入口。Dockerfile.office增加Tesseract及英语／简体中文语言包，已构建corsi-office-judge:20261210-v3（镜像身份在实验协议冻结）。本轮未commit/push。

验证：274项公共裁判、论文、评估／计量／恢复与受管混合链路回归通过（.cache/validation/finalization-regression.xml）。真实HTTP网关集成验证正式账本只记录一次，resume不重复请求；另有真实LibreOffice分页及Tesseract正例／低置信度unknown测试。OCR初次集成因pdftoppm输出前缀错误失败，修正后通过；历史失败xml保留，不计入通过数。最终定向回归见finalization-final.xml。

独立公开资料local_runs/judge-independent-20261210：原始Microsoft 2024 Annual Report和CSPL Annual Report 2021–22均未参与前轮受控样本调试。先冻结来源、摘要、标准、参考判断再调用模型。8个事实核验（年度、指标、时间、单位）8/8符合参考；模型DeepSeek-V4.1-Flash-1017，8次真实gateway调用，4788输入／1594输出Token，价格未知。任务由开发者按原文构造，错误说法为受控改写；不称为业务用户交付或人工专家独立标注。正式网关账本恢复由独立受管系统测试覆盖，真实模型实验直接走Hybrid.grade，不冒充完整业务演进闭环。

分页：CSPL渲染23页，211个段落mapped、25 ambiguous、7 unmapped、309 empty；Microsoft渲染117页，1667 mapped、1969 ambiguous、114 unmapped、2433 empty。重复表格数值不能仅凭数字确定页码，歧义保留，不按总段落数虚报覆盖率。该功能是明确范围的基础映射，复杂文档高覆盖尚未验收。

OCR独立页测试：从两份真实年报的派生PDF栅格化，冻结英文门槛70。Microsoft第51页ready，两个关键金额识别正确；CSPL第23页目标471识别正确，但2个词低于门槛，整页missing→unknown。原图／TSV完整留存。此为真实资料的栅格化测试，不是自然扫描件、手写或中文OCR验收；不能将2页都算通过。

范围结论：功能链路新增项已有可运行实现及正反边界验证；独立公开资料只完成一小组事实核验。Harness／Model接线、完整真实长论文、多格式全任务质量、业务人员盲评和自然扫描件仍未完成，旧受控案例／工程回归不能替代这些场景效果。


## 2026-12-10：PPT-Eval原生接入（原始案例尚受阻）

按用户授权接入官方case/evaluator，续接03原生评估器适配方案；新增PPTEvalBenchmark及独立runner、launcher，examples/ppteval的固定源码获取、环境锁定及文件评估命令，未改公共内核。契约见S-41-ppteval-judge。上游源码30个文件及3系列rubric按660dc96固定，ai-rubric0.2.5安装到.cache/ppteval-venv；不安装整套GUI依赖。源码冻结和隔离环境均核验。

6个规则测试夹具已实际调用官方rubric：3-002分数0/1/0；3-003分数0/1/0.5。正式Recipe归档和resume通过。最终相关回归21项通过（包含18项既有公共组合测试），.cache/validation/ppteval-final.xml。独立evaluate_files命令也运行。环境初始化曾因python符号链接以及PYTHONPATH继承导致身份不一致，改为保留venv入口和-I隔离，正式链路复验通过。

未完成：Internet Archive原始3.pptx在服务器、本地及备用地址均连接超时，因此仅有官方rubric＋合成夹具，不能称为官方case结果。3个视觉夹具经原始VLM调用均超时，直接urllib图片探测40秒亦超时；评估标error，用量未知，不能计为候选失败。现有模型DeepSeek-V4.1-Flash-1017并非上游默认Claude；之后完成也须标明模型及LibreOffice环境差异。原始数据、模型服务恢复后用同一适配器继续原始case验收；无需重写裁判。

证据local_runs/judge-ppteval-20261210/、judge-ppteval-cli-20261210/；保留失败，不覆盖成成功。当前没有commit/push。


## 2026-12-14：同步上游并整理本地裁判基线

用户本次明确授权拉取上游、解决冲突并创建一个本地提交；不推送。前文“不授权提交”仅描述当时授权。分支 codex/general-judge 从229de10快进至 origin/develop 的22f171b（21个上游提交），保留上游AppWorld注册、论文目录迁移及计量演进；解决S-23、registry、Evaluator和论文pairwise测试四处冲突。组合回执逐组件传递合法role_usage，不额外结算聚合回执，并补充对应回归。

本地基线提交范围为105个文件：公共裁判、论文复用、配置型／混合／原生适配、HumanEval+、PPT-Eval、开发期接入工具及契约和测试。AgentRewardBench的11个实验文件单独保留，不纳入该提交。原116个未提交文件已完整归档并记录SHA256，另保留Git stash。

单元初跑320通过、1失败：一个恢复用例的托管进程启动超时，尚未生成dispatch.log；没有据此修改生产逻辑。恢复边界与新增角色计量定向复测21项通过，累计覆盖322个不同单元用例。系统初跑35通过、3项因未指定办公镜像跳过；指定已有corsi-office-judge:20261210-v3后3项补测全部通过，共38项系统用例。实验文件隔离期间完成基线验证。证据位于local_runs/judge-baseline-sync-20261214/。

这是上游兼容及工程回归验收，不是重新测量真实模型准确率，也不代表上游全部变更均经过专项检视。保留既有场景效果与独立验收边界。
