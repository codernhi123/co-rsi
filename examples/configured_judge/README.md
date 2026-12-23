# 配置型裁判接入

这是现有 Benchmark 协议上的任务配置实现。原生评估已经覆盖要求时继续使用原 Benchmark，例如 SWE-bench，无需再套模型判分。

## 1. 准备任务清单

任务JSON清单每项包含 `plan`、`split`、`evidence`、`references`。完整可运行样例见 [tasks.json](tasks.json)。

- plan：task_id、原始 requirements、checks。每个检查必须指定来源原文、方法、证据ID、required、weight、params、feedback。
- evidence：id、source（answer/artifact/reference）、name、format、selector、public。artifact 的 name 必须对应执行结果中已发布的 result_artifacts，不能填写任意文件路径。
- references：名字到 `{text, public}` 的映射。只有显式公开参考进入任务输入，完整标准与私有参考冻结在私有准备产物中。
- split：train/val/test。只有 train 可获得按权限投影的逐项信息。任何检查依赖私有证据时，其理由和结果不会通过 public_feedback 输出。

支持 equals、number_close、contains、llm、vlm。确定性比较要求两个显式证据值；number_close 的绝对和相对容差由任务声明。模型检查必须提供 rubric。不能以模型高分抵消必需项失败。

证据读取支持完整UTF-8文本、显式JSON路径、CSV指定行区间求和及单位换算、PPTX指定页文字和指定标签的数值、已渲染PNG。PPTX按实际演示顺序定位，不以文件名猜测页序。新增 pptx_page 可在固定的本地镜像内渲染 PPT 并记录源文件和页图对应关系；独立 PNG 仍由上游负责来源。尚不支持通用Excel公式重算、PDF/OCR或任意PPT数字匹配。

## 2. 在现有 Recipe 绑定

把以下片段合入已有Target/Worker可运行的Recipe：

```yaml
evaluation:
  benchmark:
    module: corsi.adapters.benchmark.configured.benchmark
    name: ConfiguredBenchmark
    config:
      manifest: tasks.json
      model: null
  primary_metric: quality_lower_bound
orchestrator:
  operators:
    gate:
      use: task_function_gate
      config:
        function:
          module: examples.configured_judge.src.gate
          name: admit
```

这只是绑定片段，不能独立作为完整Recipe启动。示例Gate适用于从源码运行，检查同条件、完整判断、必需项通过和严格改善；部署到其他包时将相应任务策略作为自己的模块发布。

含模型检查时指定：

```yaml
model:
  name: <实际模型名>
  base_url_env: CORSI_JUDGE_BASE_URL
  api_key_env: CORSI_JUDGE_API_KEY
```

端点在准备阶段固定；密钥从环境读取，不写报告。每项模型检查一次调用，预算内顺序执行；失败记error，不因低分重抽样。规则任务不调用模型，并返回零调用的明确计量回执。

输出指标：quality_lower_bound 使用固定权重分母，未知/错误不贡献已确认质量；coverage 是获得确定判断的检查项比例；judgment_ready 要求全部检查确定完成；required_pass 要求所有必需项通过。它们不是跨任务统一质量尺度。示例Gate同时检查质量、就绪和必需项，不能仅使用 quality_lower_bound 做晋升。

详细报告归档到受管 grading-evidence，绑定任务、候选、计划及判分身份。继续使用现有评估恢复与正式版本提交。裁判本身不写版本状态、不生成修改方案。

## 3. 独立消费公共判断能力

```python
from corsi.adapters.benchmark.judge.checks import EvaluationPlan, evaluate
from corsi.adapters.benchmark.judge.evidence import collect

plan = EvaluationPlan.create(task_plan)
evidence = collect(source_specs, read_verified_bytes)
report = evaluate(plan, evidence, client=judge_client, timeout=60)
```

read_verified_bytes 必须由调用方提供，仅返回可信上下文中允许读取、版本已校验的字节。独立调用不会自动提供 CO-RSI 的沙箱、归档或权限边界。

Plan/MCTS调用者可以使用 `comparison.compare_text(client, requirements=..., rubric=..., parent=..., candidate=...)` 取得双向比较结果和用量。它不是MCTS价值函数：节点分数映射和修改策略由调用方决定，也不直接晋升候选。

缺少配置时可调用 `checks.propose_plan` 生成候选计划；来源必须是任务原文，证据ID必须已声明，反馈权限默认关闭。校验仅确认结构和来源，不能证明标准完整或阈值合理；确认后保存到任务清单再执行。模型不能生成可执行检查代码。

## 4. 验证与边界

工程验证覆盖论文兼容、代码原生评分、规则/模型状态、私有信息过滤、数值核对、PPTX页序、双向比较以及Recipe完整运行和恢复。PPT 渲染、受控视觉样本和正式归档已有验证；更广泛真实模型质量与多格式能力仍需独立验证；配置型新任务不能仅凭工程用例通过就宣称达到裁判精度目标。


### 检查顺序与旧运行

当前版本为 `configured-checks:v3`：确定性规则先于模型执行，结果仍按任务配置顺序输出。JSON/CSV数值溢出等异常保留为逐项错误，不当成产物不合格或中断全部检查。示例Gate要求明确且一致的评估条件。

v1/v2已准备的运行不能直接用v3恢复；应保留旧实现恢复原运行，或使用独立目录重新准备和评估。新版本内的恢复继续复用已归档报告。


## 5. 原生与附加检查组合

已有完整 Recipe 中可以这样替换 benchmark（以下仅为配置片段）：

```yaml
benchmark:
  module: corsi.adapters.benchmark.hybrid.benchmark
  name: HybridBenchmark
  config:
    native:
      module: corsi.adapters.benchmark.humanevalplus.benchmark
      name: HumanEvalPlus
      config:
        dataset: frozen-data.jsonl
        task_ids: [HumanEval/0]
        image: corsi-evalplus:0.3.1
    checks:
      manifest: checks.json
    native_requirements:
      correct: 1
primary_metric: native.correct
```

checks.json 的任务 ID、split 与原生任务一致；源代码由 Target 发布为 answer。输出保留 native.correct、checks.quality_lower_bound 和 native_pass 等独立指标。不把附加得分当作代码测试通过。

通用任务 Gate 使用 `corsi.adapters.benchmark.judge.policy.admit`，通过 TaskFunctionGate 的 parameters 配置主指标方向、最小改善、上下界和退化容忍。必须检查就绪和硬条件；已声明的原生／必需检查失败不能由省略阈值或 Pairwise 胜出绕过。

可选正式文本比较设置 `evaluation.pairwise`，module 为 `corsi.adapters.benchmark.configured.pairwise`，name 为 `ConfiguredPairwiseEvaluator`，config 为 `{paths: [report.md], requirements: 明确任务要求, rubric: 比较尺度, timeout: 120}`。模型配置复用 ConfiguredBenchmark 的 model（混合任务使用 checks.model）。比较报告进入既有归档和恢复，不直接改版本状态。

## 6. PPT 结构、数值与页图检查

配置型 benchmark 设置 `renderer_image: corsi-artifact-pilots:local`，镜像需预先具备 soffice 与 pdftoppm。准备时固定镜像 ID，不自动下载镜像。命名产物 `deck` 可配置：

```json
{"id":"page2","source":"artifact","name":"deck","format":"pptx_page","selector":{"slide":2},"public":true}
```

该证据用于声明的 vlm 检查。所有页图均归档，但模型只读取检查项引用的页；报告 coverage 表示检查项完成比例，不代表视觉检查了整份 PPT。配合 pptx_count、pptx_bounds、pptx_text、pptx_number 做页数、几何边界、章节与数值检查。数值真值应绑定受信任的准备参考或只读原始数据，不允许候选同时改动来源和结论后自行证明正确。

`examples.configured_judge.src.target.FrozenArtifactsTarget` 可把快照内显式 files 映射发布为命名产物，例如 `files: {deck: deck.pptx}`；这是评估已冻结文件的 Target，不负责自动生成或修改 PPT。

结构范围不涵盖继承/旋转/分组坐标；这些情形返回未知，不冒充通过。视觉检查依据真实页图判断遮挡，不能仅看对象框高度。现有 PPT 集成测试可用 CORSI_TEST_PPTX 指定受控四页样本运行，验证归档与恢复；实际裁判效果需另看受控样本报告，不能由此单测推导。


## 7. 文档、PDF、表格与图表

新增格式及 selector：docx_text `{}`；pdf_page_text `{page: 1}`；xlsx_cell / xlsx_number / xlsx_recalculated_number `{sheet: Metrics, cell: B1}`；pptx_table / pptx_chart `{slide: 3, index: 1}`。这些仍通过原 evidence 列表声明，规则或模型检查引用对应 ID，无另一套评估服务。

PDF 与重算需配置 renderer_image。现有基础镜像可用 Dockerfile.office 派生安装 Calc、Writer 和 python3-uno；配置中使用实际构建的本地镜像标签，prepare 固定 ID。xls/xlsm、宏、外部工作簿、OCR、页眉页脚与复杂排版未覆盖。

公式缓存仅作观察数据；xlsx_number 不接受公式缓存。需要数值验收时选 xlsx_recalculated_number，显式 calculateAll 后比较实际结果。图表 cached_display 也不能替代独立源数据检查。大文件、依赖缺失和无法解释的数据保留错误/未知，按任务门禁处理。


## 标准准备、工具核验和多产物

不另建 Evaluator。新能力仍由普通任务清单配置，经 ConfiguredBenchmark.prepare 冻结后执行。

标准工作流（在仓库根目录、既有虚拟环境执行）：

```bash
PYTHONPATH=. .venv/bin/python -m corsi.adapters.benchmark.judge.planning draft --input tasks.json --output draft.json
PYTHONPATH=. .venv/bin/python -m corsi.adapters.benchmark.judge.planning confirm --input draft.json --output confirmed.json --reviewer '<实际复核者>' --digest '<实际审阅的draft.digest>'
```

模型草稿使用 `propose --input proposal-request.json --output draft.json --model <模型名>`；输入包含 task_id、requirements、evidence、references、split 和可选 timeout，模型环境变量沿用公共客户端。生成失败输出 error 而非可执行清单。确认时必须实际审阅条款和证据，不把摘要校验当成语义完整性校验；confirmed.json 可直接作为 Benchmark.manifest。原有人工清单兼容。

- 长文：`text_search` 配置 queries/context_lines/max_hits；`text_lines` 配置 start/end。检查报告保留原行号、完整搜索范围和未读区域。
- 多步检查：method=`agent`，params 指定 rubric/max_steps/max_chars/require_full_read。只读声明证据，可搜索、读文本或JSON、看图、计算两值差；无Shell、任意文件或网络。预算不足unknown，越权error。
- 论文模板：`paper_profile.paper_row(...)` 接收明确条款、实验JSON及BibTeX，生成普通清单；数值、结论范围和引用键分别核验，不替换旧论文L1/L2。
- 正式多产物比较：Pairwise配置以 sources 替代 paths，例如 `[{"id":"page","path":"report.pptx","format":"pptx_page","selector":{"slide":2}}, {"id":"data","path":"data.json","format":"json","selector":{"path":[]}}]`。复用 Benchmark 的模型与渲染镜像。没有声明的页或文件不算已比较。

真实受控验证脚本为 `python -m tests.acceptance.configured_judge.validate_capabilities --output <全新目录> --model-env <已有环境文件> --ppt-fixtures <已有四页PPT样本目录>`；先冻结输入与预期，再评估，不覆盖旧目录。结果不能外推通用准确率，详见运行目录的协议、逐项报告和验收说明。完整契约见 S-39。


## 公共能力补充配置

- 原生模型评分：HybridBenchmark.native允许metering=external的Benchmark，其grade及失败facts使用标准token_usage回执。设置native_budget_fraction分配时限；两侧用量分组件入账。gateway模式不自动降级成external。
- 标准审阅：draft中查看coverage_review。未映射／部分映射及歧义条款，在confirm --resolutions <JSON文件>中以task_id:requirement-N为键记录处理说明。字面审计不能证明语义覆盖。
- 模板：planning.task_template(kind='numeric_consistency'或'source_grounding',...)返回待审草稿；revise(confirmed,rows)生成关联前版的新草稿。
- 文件工具：evidence配置format=file、selector={"formats":["pdf_page_layout","xlsx_recalculated_number"]}等实际允许的格式，agent按需调用inspect_file。文件本身仍须是已声明命名产物。检查指定页／单元格时明确require_full_read=false；这不代表全文检查。
- 精细定位：docx_index为段落／XML路径，pdf_page_layout为page及word bbox，xlsx_range为sheet/start/end最多256格。PPT继续使用页／对象证据。DOCX分页映射与OCR不在支持范围。
- 统计Gate：admit参数statistics={"method":"paired_bootstrap","confidence":0.95,"min_tasks":10,"repetitions":2,"resamples":2000,"seed":17}。evaluation.repetitions必须匹配；每个Validation任务均完成后，按任务聚类形成配对改善区间。样本少、失败或区间不支持改善时不晋升，不自动补测。


### 分页、OCR与网关组合

证据格式新增`docx_pages`（空selector）、`pdf_page_ocr`（`page/language/min_confidence`）和`png_ocr`（`language/min_confidence`）。需使用包含Tesseract的固定Office镜像；低于门槛的OCR返回未知。段落重复导致的分页歧义单独记录，页码对应实际渲染版本。

混合评估可接收`metering=gateway`的原生适配器，可信网关审计可通过`corsi.adapters.benchmark.judge.gateway_usage.receipts`转成逐请求回执。先完成网关settle，再返回回执；不再额外上报同批调用的总账。受管恢复验证在`tests/system_tests/adapters/benchmark/test_gateway_recipe.py`，分页/OCR容器验证在`test_pagination_ocr_integration.py`。
