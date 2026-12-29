---
id: S-39-configured-judge
type: S
title: 配置型公共裁判规约
author: sun_yuqi
author_email: sunyuqi4@huawei.com
modules: [benchmark-integration, paper-refinement]
files:
- corsi/adapters/benchmark/judge/checks.py
- corsi/adapters/benchmark/judge/probe_registry.py
- corsi/adapters/benchmark/judge/probes.py
- corsi/adapters/benchmark/judge/paradigm_cards.py
- corsi/adapters/benchmark/judge/reward_batch.py
- corsi/adapters/benchmark/judge/validation_cases.py
- corsi/adapters/benchmark/judge/locations.py
- corsi/adapters/benchmark/judge/statistical.py
- corsi/adapters/benchmark/judge/planning.py
- corsi/adapters/benchmark/judge/retrieval.py
- corsi/adapters/benchmark/judge/tool_judge.py
- corsi/adapters/benchmark/judge/paper_profile.py
- corsi/adapters/benchmark/judge/collection.py
- corsi/adapters/benchmark/judge/comparison.py
- corsi/adapters/benchmark/judge/evidence.py
- corsi/adapters/benchmark/configured/benchmark.py
- examples/configured_judge/src/gate.py
- corsi/adapters/benchmark/judge/identity.py
- corsi/adapters/benchmark/judge/office.py
- corsi/adapters/benchmark/judge/office_data.py
- corsi/adapters/benchmark/judge/recalculate.py
- corsi/adapters/benchmark/judge/render.py
- corsi/adapters/benchmark/judge/policy.py
- corsi/adapters/benchmark/native.py
- corsi/adapters/benchmark/configured/pairwise.py
- corsi/adapters/benchmark/hybrid/benchmark.py
---

# 配置型公共裁判规约

公共机制归属 Benchmark 实现层。现有原生评估器保留评分逻辑；configured 为缺少原生检查的任务或原生标准未覆盖的附加要求提供配置型入口，不重建Evaluator、反馈评估器或版本提交。

## 1. 计划、证据与身份

EvaluationPlan 经 create 校验后保存规范JSON，读取配置返回新对象。检查项必须引用原任务要求片段，明确方法、证据ID、权重、必需性、参数和反馈权限。检查器仅从内置支持集合选择，不执行模型生成代码。propose_plan 只产生草稿；结构校验不保证标准完整，需要调用方确认歧义和量表后固定执行。

ConfiguredBenchmark.prepare 校验清单并将完整规则与参考资料写入私有准备产物，公开题面仅包含任务要求和显式公开参考。create 校验grader、指标、私有引用及冻结判分身份，模型端点改变后拒绝复用旧准备。grade 校验任务、划分与执行身份，读取已归档且摘要匹配的输入。所有报告关联计划与执行上下文。当前配置型判分标识为`configured-checks:v3`，grading protocol为3；冻结 Python 版本、公共检查／提示／解析／采证实现及配置型适配器源码摘要，启用渲染时另固定镜像 ID。不接受旧v1/v2准备记录静默切换新语义。旧运行需使用原实现恢复，或建立新运行重新评估；原报告不覆盖。

证据读取通过可信回调接收字节，不使用产物或模型指定的任意路径。集成路径只读已声明的准备资源和执行命名产物。格式读取有20MB字节上限，无静默截断；越限或解析失败记录error。缺文件或指定范围不存在记录missing，在检查结果中成为unknown。PPTX依据presentation关系确定页序；数值定位使用明确页码、标签和单位比例，不猜测对应关系。

## 2. 判断与聚合

执行时先运行确定性规则，再运行LLM/VLM或agent检查；同一类内部保留配置顺序，最终逐项报告始终按原计划顺序排列，权重与必需项仍对应原检查项。模型调用不能先耗尽预算而跳过排列在其后的规则；总预算不足时仍按既有规则明确记录error，不宣称已完成检查。

JSON中的非有限常量及指数溢出、CSV求和或缩放溢出作为对应证据的error；超出可比较数值范围的整数由数值检查记error，不抛出未处理的溢出异常。模型证据无法序列化时只令该检查error，不调用模型且不伪造用量，其他项目仍可执行。Gate要求父子报告显式携带非空条件映射，再比较条件是否一致；两个缺失条件不视为一致。

规则和模型共用pass/fail/unknown/error结果。模型响应严格解析JSON、枚举、有限分数和证据ID，重复键拒绝。确定判断必须提供证据引用，unknown不能携带分数。直接 llm/vlm 检查最多一次模型调用；agent 检查允许在声明预算内多次调用，每次用量累加，详见第9节。调用失败保留error及用量，超时按未知用量记录。ConfiguredBenchmark所配置模型HTTP客户端固定设置 `transport_retries=0` 关闭内部重试，受管调用负责最终超时边界；`model` 配置支持可选 `temperature`（可设为 `null` 以省略请求体温度字段）与可选正整数 `max_tokens`（默认 `4096`）。

quality_lower_bound 为固定权重分母下已确认质量的下界；unknown/error不贡献确认质量，但不改写成fail。coverage为确定判断项占全部声明检查的比例，judgment_ready要求全部检查确定完成，required_pass要求所有必需项通过（当计划中无 `required=true` 必需项时按空集合真值返回 `1.0`）。示例Gate要求父子条件一致、判断完整、候选必需项通过且质量严格改善；不以均分覆盖硬失败。

PNG用于向VLM传递已有视觉证据，LLM检查遇到图片明确报错，不静默忽略。新增 pptx_page 证据通过预装且固定 ID 的镜像调用 LibreOffice/Poppler；禁止网络、根文件系统只读，设置资源和时限，结束后确认容器清理。全部页图归档，指定页进入视觉检查；记录源文件摘要、渲染镜像、总页数、选页和图片摘要／归档引用。渲染失败不能当成页图通过。全部页图渲染不等于全部页图已做视觉检查。

pptx_inventory/pptx_count 覆盖声明页序；pptx_bounds 仅判定有明确坐标、未旋转的支持对象是否越界，继承、嵌套分组或旋转对象使范围检查返回 unknown。不凭文本框大小宣称文字裁切；实际遮挡交给声明的 VLM 项。单独提供的 PNG 仍需上游证明来源。未支持格式与复杂 Excel 公式不称为已覆盖。

## 3. 比较与信息边界

common.judge.comparison 提供双向结果归一化和独立文本比较。换序结论冲突保留position_conflict，缺失或无效结果为invalid。论文维度、提示及原有报告语义仍位于paper；原client/cache导入路径仅保留指向唯一公共实现的兼容入口。

裁判输出事实，不生成修改方案，不写版本状态。ConfiguredBenchmark通过既有TaskScore返回scores/artifacts/token_usage；仅train可返回public_feedback，且检查显式允许反馈并且全部依赖证据公开时才输出该项。私有证据不通过理由、引用或汇总分数进入此投影。Validation/Test不生成改进端投影。

详细报告写入受管grading-evidence，沿用不可变归档、调用计量与恢复。propose_plan、evaluate和compare_text独立调用时不自带CO-RSI权限与持久化保障，调用方负责可信输入、预算和结果存储。

## 4. 验证入口

[行为测试](../../../tests/unit_tests/adapters/benchmark/common/test_configured_judge.py)覆盖来源校验、冻结计划、未知/错误、严格模型解析、私有信息过滤、篡改输入、CSV/PPTX及换序比较。
[完整Recipe](../../../tests/system_tests/adapters/benchmark/test_configured_judge_recipe.py)覆盖真实受管准备、执行、评分、Gate、版本提交与恢复。
[使用示例](../../../examples/configured_judge/README.md)定义来源格式和调用方式。真实模型质量、完整办公渲染和跨领域专家一致率需独立验证，不由工程测试推导。


### 文本比较的同文规则

公共 `compare_text` 对完全相同的非空输入文本直接返回 `tie`，`decision_basis=exact_text`，`calls=[]`，请求数为零；其他文本保持双向模型比较，条件协议为 `compare-text.v2`。同文结论仅针对当前输入字符串，不能证明未读取的文件、图片或运行轨迹等价。

原生代码场景通过独立Benchmark接入，模型意见不覆盖测试结果；HumanEval+的固定条件与准入语义见[S-40](S-40-humanevalplus-judge.md)。


## 5. 原生与附加检查组合

HybridBenchmark 组合明确声明 no_model、metering=none 的确定性原生评估器，或 metering=external、通过结果／失败facts返回模型回执的原生评估器，与 ConfiguredBenchmark。gateway模式仍需独立适配，不隐式改为external计量。配置含 native（module/name/config）、checks（配置型配置）、native_requirements（原生必需指标阈值）。两侧任务 ID 与 split 必须一致；分别冻结子准备、私有资源与身份，执行时将外层任务身份映射回受信任的子任务身份。

依次执行原生评分、附加检查，共享本次评分预算。指标使用 native.* / checks.* 命名空间；native_pass 按原生指标方向和任务阈值计算，不能被附加质量抵消。组合报告关联两侧原始结果和覆盖说明，模型计量按native/checks组件保留各自模型身份，经Evaluator分别入账；仅 train 按子结果已批准的权限暴露反馈。两侧派生产物分别使用native/checks命名空间。native_budget_fraction（缺省0.5）为原生阶段分配时限，余下预算供附加检查；总超时仍生效。某侧失败时保留先前结果、已知用量及失败事实，整体失败，不把失败侧补为通过。缺失外部回执标记用量不完整；恢复复用正式回执，不重复计费。

## 6. 正式比较与任务 Gate

ConfiguredPairwiseEvaluator 通过现有 Pairwise 入口读取配置指定的父子快照文本，要求双方为完整且条件一致的 Validation 报告，执行双向比较并将正式比较结果归档。同文判平不调用模型；非同文需要配置模型。旧 paths 配置保持文本语义；新增 sources 配置通过共用采证读取显式文件及选择器，支持结构化证据和 PPT 页图，不隐式比较未声明文件或页面。paths 与 sources 必须二选一。

common.judge.policy.admit 通过 TaskFunctionGate 使用：配置 primary_metric、direction、min_improvement、minimums、maximums、regression_limits，以及可选 require_pairwise / improvement。出现原生或必需检查标志时，候选必须全部通过；出现 judgment_ready 时父子均需为1，即使调用方没有填写额外下界也不能略过。可按任务声明成本上限、允许退化范围；模型偏好不能覆盖硬失败。返回 Decision 后仍由既有运行时提交状态。


## 7. 扩展的办公证据

新增 pptx_table（slide/index）读取未合并表格的行列文本；pptx_chart（slide/index）读取图表类别及数列，区分 literal 与 cached_display。缓存图表数据只代表缓存显示内容，不能当作源工作簿已验证；非支持轴、稀疏缓存及合并表格不能猜测通过。

docx_text 读取主文档正文及表格段落，不涵盖页眉页脚、图像或版式；修订和 altChunk 未解析时返回未知。pdf_page_text（page）在固定工具镜像内读取指定页文字层并归档；空文字层未知，不冒充 OCR。xlsx_cell（sheet/cell）返回存储值、公式及缓存属性；xlsx_number 遇公式返回未知，不能以缓存直接证明数值正确。

xlsx_recalculated_number（sheet/cell）只接受公式单元格，通过隔离环境中的 UNO calculateAll() 显式重算，再导出并读取数值。仅转存文件不算重算。依赖 Calc/python3-uno，宏及外部工作簿不支持；公式错误或无有限数值返回未知。源摘要、工具镜像 ID、重算脚本摘要、派生产物摘要及路径进入冻结身份和证据，沿同一评分预算和清理流程。LibreOffice 重算结果不等于所有 Excel 功能完全兼容。

PPT 渲染、PDF 读取与表格重算复用 office_job，限制输入、输出、容器资源与时限；拒绝派生符号链接。确定性规则与视觉判断仍分别报告，不能以可读文本证明页面可见。


## 8. 标准准备与长证据

planning.draft/propose/propose_self_supervised → confirm → ConfiguredBenchmark.prepare 串起标准准备。草稿包含 rows 摘要、来源及复核提示；confirm 必须提供非空复核者和实际审阅摘要，正式模块不提供自动填充 resolutions 的免审确认入口（离线消融脚本的固定决议辅助仅置于 `tests/acceptance/`）。prepare 接受原有显式清单或 judge.confirmed-manifest.v1，拒绝未确认草稿和摘要改变的清单。复核者字段是调用方声明，不是身份认证或自动语义审批。模型只生成已有检查器配置，不生成可执行检查代码；确认仍需判断要求覆盖、歧义、阈值和反馈权限。标准包确认后不自动执行，由既有准备入口冻结。公共新模块纳入实现摘要。

text_search（queries/context_lines/max_hits）按字面量扫描完整文本，返回原始行号、命中窗口、完整搜索范围、未读取区域及截断标志；text_lines（start/end）读取明确的1基行区间。完整搜索不等于完整阅读；没有字面命中不等于语义内容不存在。没有向量检索、OCR或摘要推断。llm/vlm 的 require_full_read=true 在上游采证覆盖不完整时保留unknown。缺省只判断声明的证据范围，不能外推全文件。

## 9. 受控工具核验与论文模板

agent 方法声明 rubric、max_steps（1–12，含最终判断）、max_chars（1–100000）和 require_full_read。只允许在已声明 Evidence 上执行 read_text、search_text、read_json、view_image、subtract；不提供任意路径、网络、Shell或写入操作。文本读取使用0基字符区间；搜索记录全范围和有界原文片段；图片最多2幅且每幅数据URL不超过4MB；数值差值保留两边原值与来源。每轮共享总超时并累计用量。

最终输出沿用严格逐项结果，只能引用已观察证据；要求完整读取而未完成、步骤／阅读预算不足时unknown，越权或无效工具请求error。原始采证已标记部分覆盖时，读完提取片段不能抹除未读区域。每项归档 tool_trace、实际覆盖和预算；原始证据仍通过引用与摘要定位。Train投影沿用全依赖公开规则，私有工具观察不能通过理由或轨迹泄漏。

paper_profile.paper_row 生成普通场景配置：citations_resolve 确定性核对 LaTeX cite 或括号 @key 与给定 BibTeX 键；claims 工具核验数值、分母、单位及评价对象；conclusions 工具核验总体推广和因果解释。数值错误不在结论维度重复计罚，质性夸大不在数值维度重复计罚。要求必须来自原任务明确条款，实验与参考资料由调用方提供并冻结。引用键存在不证明论文真实或引文支持论点；未发现支持的引用语法unknown。LaTeX未转义百分号按注释处理。全文超预算或缺必要实验信息时不假装完成核验。

这是论文的可选配置模板，不自动替换论文原有L1/L2，也未实现自动复现实验或跨全文“论点—实验—引用”关系图。

## 10. 多产物比较

ConfiguredPairwiseEvaluator.sources 每项为 id/path/format/selector；两边使用相同选择器和只读快照数据。与 grade 共享 collection.collect_artifacts，复用固定镜像、转换预算、派生证据归档；不新增采证平台。compare_evidence 对文本／JSON／图片组成的证据集合进行双向匿名比较，图片作为真实视觉输入；缺声明证据返回invalid，顺序分歧返回position_conflict。只对选定内容完全相同时零调用判平，decision_basis=exact_selected_evidence；此结论不代表整个快照等价。

正式比较报告包含父子快照、选择器、来源摘要、覆盖、派生产物和模型用量。裁判排序不能抵消原生失败或硬检查失败，仍由原有Gate及运行时决定与提交晋升。compare_evidence 独立调用没有运行时权限、归档或晋升保证；正式端口才提供受管衔接。


## 11. 标准覆盖审阅与可复用模板

草稿附coverage_review：按标点／换行拆解要求，列出来源文本、字符位置、关联检查、full_literal／partial_literal／unmapped和有限歧义词提示。该规则是字面审计，不是语义完整性证明。confirm对未完整映射及命中歧义词的条款要求resolutions逐条说明；仍由调用方负责标准意义与范围。旧显式清单及旧确认包兼容，不能声称它们经过新覆盖审阅。

revise从已确认包生成新摘要草稿并关联前版摘要，不修改冻结包；仍须重新确认。task_template提供numeric_consistency和source_grounding形状，与paper_row一起生成普通计划。要求、来源、容差、rubric与参考均由任务明确提供，不从模板擅自新增约束。CLI支持template及confirm --resolutions。

## 12. 按需文件工具与跨格式位置

format=file只声明待检查文件、允许的formats及摘要，不把文件元数据当内容证据。仅agent可使用inspect_file；普通llm/vlm直接收到未解析file时unknown。可信resolver在同一执行预算内调用已有collect_artifacts，格式和选择器重新校验，原始文件仍按归档摘要读取。允许按需DOCX解析、PDF文字层／坐标、PPT渲染、XLSX重算等已有格式；结果、派生产物和实际选择范围进入工具轨迹。同一来源及选择器在单次grade内复用采集结果。部分页面/单元格读取不能升级为整文件完整阅读；没有任意路径、Shell或网络。

所有成功证据增加source_location（来源URI、格式、选择器、原文件摘要）。docx_index返回主正文段落序号和OOXML路径，表格内段落保留路径；不虚构段落对应渲染页码。xlsx_range读取最多256个声明单元格，逐格记录位置、缺失、公式与缓存属性，不把缓存当重算。pdf_page_layout通过固定镜像pdftotext -bbox读取指定页词及坐标，归档派生HTML，单位为PDF点、左上原点；该文字层格式无文字时unknown；OCR必须显式选择pdf_page_ocr，不自动混用。PPT原对象位置及页面派生映射继续复用既有机制。跨格式定位已增强；DOCX分页和OCR见下节，复杂布局和自动来源关联仍有边界。

## 13. 配对统计准入

policy.admit新增可选statistics，必须完整声明method=paired_bootstrap、confidence（0.8≤值<1）、min_tasks（至少5）、repetitions、resamples（1000–20000）、seed。使用正式Validation报告的items，以task_id/repetition配对；同题重复先求均值，再以任务为bootstrap单位，不把重复调用冒充独立任务。对齐失败、未graded、重复键、缺测、任务数量不足或超计算预算时不建立改善结论，不删样本后重算。

统计区间下界必须大于0且达到min_improvement，同时满足原有指标、硬约束、成本、回归及可选Pairwise要求。区间和配置信息写入Decision理由，不另建晋升入口。此为近似配对cluster bootstrap，要求任务独立且具有代表性；不自动保证已调试任务的泛化，不支持反复补测直到显著。Gate配置在既有Recipe中冻结，新增策略需要新条件评估。最大重采样任务元素数2,000,000，超限拒绝形成结论。


## 14. 渲染分页与显式 OCR

新增docx_pages，selector为空：固定镜像将原DOCX渲染成PDF，再读取各页词坐标，将主正文／表格段落通过NFC及空白归一化后的唯一精确文本匹配关联到页码和词框。跨页段落可关联多页；重复文本ambiguous、未匹配unmapped、空段落empty，不推断页码，不自动用相邻顺序消除歧义。完整派生PDF、坐标文件及来源摘要归档，页数上限200、匹配文本上限200万字符。页码对应所固定的LibreOffice渲染结果，不承诺与其他Word版本分页一致；页眉、页脚和浮动文本不在完整映射承诺中。

新增pdf_page_ocr（page/language/min_confidence）和png_ocr（language/min_confidence）。language允许eng、chi_sim、eng+chi_sim；置信度门槛为0至100的有限数值。固定镜像中使用Tesseract，PDF指定页先栅格化，PNG最大2000万像素。保留原图、TSV、词框、逐词置信度、语言、引擎版本及镜像摘要。坐标为左上原点的像素x/y/width/height，不与PDF点坐标混淆；OCR置信度不是校准后的正确率。

空识别或任一词低于门槛时证据missing，检查输出unknown；保留识别内容供诊断，但不据其通过硬约束。当前门槛对所选整页／图生效，不自动忽略与验收项无关的低置信度词。只有选定页／图的覆盖，不声称整文件已检查。未安装对应能力、转换失败仍按既有未知／错误处理。转换复用受限无网络容器、预算和清理机制，工具型inspect_file与直接采证共享以上格式。

## 15. Gateway 原生评分组合

HybridBenchmark允许native声明gateway、external或确定性none/no_model。子ScoringContext继承evaluation_dispatch，证据路径继续分native/checks。组件回执可附metering，Evaluator按组件声明入账，默认沿用父评分模式，旧回执兼容。原生已有components时展开并给ID加native前缀；不额外记汇总账，缺回执保留unknown，失败保留已发生用量。

gateway_usage.receipts接收可信且已经settle的网关审计，将逐请求provider/model/scope/usage转换为detail回执。单次最多30个请求，为未完成结算及附加检查预留组件数量；缺终止usage保留未知，不从候选文件读取自报费用。网关明细和同作用域外部汇总仍由既有UsageMeter覆盖规则防止重复计量。该辅助函数不会自建网关或改变调用者结算职责。测试用GatewayNative仅为集成夹具，不替换生产任务的原生适配器。

## 16. 批量检查计划与多题准入

批量输入由任务清单 `tasks` 与按任务 ID 索引的 `matches` 组成。每条任务声明 `task_id`、`split`，
匹配结果提供 `row`（标准计划、证据、引用、划分）及 `cards`（卡片 ID 到版本字符串；`propose_self_supervised` 与 `prepare_batch` 默认 `use_paradigm_priors=True`，显式设 `use_paradigm_priors=False` 时可省略先验卡并以 `no_prior:` provenance 冻结无先验自评批次）。
调用方负责提供真实版本。批量准备按任务汇总校验错误，拒绝漏题、重题、错配或将私有证据授权给反馈。
五类确定性检查统一登记输入格式、参数与执行函数。任务配置不能指定可执行导入路径。

```bash
python -m corsi.adapters.benchmark.judge.planning batch --input matches.json --output batch.json
python -m corsi.adapters.benchmark.judge.planning freeze-batch --input batch.json --digest "$BATCH_ID" --reviewer "$REVIEWER" --output confirmed.json
```

审阅人使用准备阶段保存的 `batch_id` 确认任务、检查项和版本，存在待处理项时通过 `--resolutions` 提交说明。
保留原始批次以回查版本。标准清单沿用原有格式，provenance 保留卡片版本集合摘要。
校验通过不代表检查语义正确。验证集比较按任务 ID 和重复序号对齐，拒绝重复记录、非法序号和已评分记录缺失决策指标。

## 17. 检查项有效性验证

在批量计划输入的顶层提供 `cases`，按任务 ID 和检查项 ID 索引。示例中的 `a` 是任务 ID，
`valid` 是要求 CSV 包含 id 列的检查项，`csv` 是证据 ID。

```json
{
  "cases": {
    "a": {
      "valid": {
        "positive": [{"csv": "id,amount\nA,10\nB,20"}],
        "negative": [{"csv": "other,amount\nA,10\nB,20"}],
        "equivalent": [{"csv": "amount,id\n20,B\n10,A"}]
      }
    }
  }
}
```

样本由任务方提供，使用独立的开发样本，禁止把保留题答案用作样本。证据为 UTF-8 文本或含 base64 字段的对象。
每项至少各一例，重复输入会被拒绝。按原计划抽取证据并执行每项判定，正例、等价样本应通过，反例应失败。
出现误放、误杀、未知或执行错误时，批次可以审阅，不能冻结。报告记录样本摘要、判定和计量，不复制样本原文。
对需要模型的检查，Python 入口可显式注入 client。默认命令行不请求模型，缺少依赖时无法通过验真。

使用 `freeze-batch --require-validation` 强制验真；旧批次未提供 cases 时继续支持原有人工确认。
例如只检查总和与列名时，调换两人的金额可能仍然通过。把这种反例放入金额归属检查的样本后，可以在冻结前发现误放。
测试通过仅代表符合给定样本标签。

确定性检查器在执行前后检查期限，超时结果不计分，外层评估进程负责中止阻塞调用。
完整报告由内核在进入 Gate 前校验。准入比较核对可见任务、重复序号、版本和关键指标。任一方存在未评分项时保留父本。
