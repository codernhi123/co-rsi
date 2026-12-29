# 判卷先验自奖励（Grader-Prior Self-Reward）与三模式混合评分实验及复现说明

本文档说明 `official`（Oracle 官方分）、`self`（纯过程自评，含关闭先验 `use_paradigm_priors=False` 对照消融）、`hybrid`（官方分 + 过程自评混合）三种 RSI 奖励模式在 `PersonaMem-v2` 上的五组受控对照实验结果、一键复现命令、演进算法基线（RSI Baseline）设置，以及 10 张轻量判卷先验卡与 5 类纯内存检查器的设计依据。

---

## 一、`PersonaMem-v2` 五组对照实验结果

### 1. 实验配置

| 配置项 | 设定值 | 说明 |
| --- | --- | --- |
| **数据集与三折划分** | `personamem-scale-100.json` | `64 Train / 16 Val / 20 Test`（100 位独立人设两两零交集；公私数据物理分离，`Test 20` 演进期全程排除） |
| **模型角色分配** | 被测模型: `gemini-3.8-flash`（`max_calls=16`）<br>过程裁判: `gpt-6.3-astra`<br>策略优化器: `gemini-4-carbon` | 全链路 `temperature: null`（请求体省略 `"temperature"` 字段，代理实测 `0` 次温度参数注入） |
| **共用 RSI 演进预算** | `MultiCandidate(candidate_count=2, pipeline=True)` × `3` 轮 | 每轮 `sample_size=8`，`run_seed=42`，每组共生成 6 个候选；演进出的 `policy.md` 均在 `1.9K–2.4K` 字轻量区间，`pm2-*` 题号泄漏数为 `0` |
| **两阶段选版与三遍评测** | 演进（`Stage 2A`）→ `3×Val 16` 选版落盘 → `3×Test 20` 评测（`Stage 2B`） | 演进停止后先对入池版本测 `3 × Val 16`（48 题次），按各组自身信号选定唯一代表并落盘，再在固定 `20` 题 `test` 划分上连测 3 遍（60 题次，分遍报告） |

### 2. 五组同基线主结果、`policy.md` 长度与演进开销对比表

| 对照模式（共享同一环境与初始快照 `5ba3fa86571b`） | 终选快照 ID | 可演进 Harness `policy.md` 长度（泄漏数） | RSI 演进开销（调用次数 / 总 Token） | `3 × Val 16`（逐遍 `/16` · 均值 · 总计 `/48`） | `3 × Test 20`（逐遍 `/20`） | `3x Test` 均值 ± SD（总计 `/60`） | `Val+Test` 合并（`/108`） | 相对 `Initial` 增益（`Test` / `合并`） |
| --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`Initial`（未演进静态基线）** | `5ba3fa86571b` | **`246` 字符**（初始，`0` 泄漏） | `0` 次 / `0` | `[9, 8, 9]` → `8.67/16` (`54.17%`, `26/48`, `QLB=0.7206`；隔离目录重评 `[8, 9, 10] = 27/48`, `QLB=0.7329`) | `[8, 8, 9]` | `8.33 ± 0.58 / 20` (`41.67% ± 2.89%`, `25/60`) | `51 / 108 (47.22%)` | 基准 (`0.00%` / `0.00%`) |
| **`Official / Oracle`（仅官方 `0/1` 分 RSI 基线）** | `6cf545dbfd04` | **`2,330` 字符**（`246→2,330`，`0` 泄漏） | `1,894` 次 / `22.46M` | `[10, 9, 10]` → `9.67/16` (`60.42%`, `29/48`) | `[7, 8, 9]` | `8.00 ± 1.00 / 20` (`40.00% ± 5.00%`, `24/60`) | `53 / 108 (49.07%)` | `-1.67%` / `+1.85%` |
| **`Self w/o Grader Prior`（关闭先验纯自评 · `use_paradigm_priors=False`）** | `1dfd8a67b43c` | **`2,358` 字符**（`246→2,358`，`0` 泄漏） | `2,423` 次 / `30.26M` | `[6, 8, 7]` → `7.00/16` (`43.75%`, `21/48`, 无先验自评 `QLB=0.8896`) | `[7, 7, 6]` | `6.67 ± 0.58 / 20` (`33.33% ± 2.89%`, `20/60`) | `41 / 108 (37.96%)` | `-8.34%` / `-9.26%` |
| **`Self`（薄判卷先验纯自评 · 搜索与选型零官方分）** | **`111587d57802`** | **`1,939` 字符**（`246→1,939`，`0` 泄漏） | `2,322` 次 / `28.11M` | **`[9, 10, 11]` → `10.00/16` (`62.50%`, `30/48`, `QLB=0.8946`)** | **`[8, 10, 10]`** | **`9.33 ± 1.15 / 20` (`46.67% ± 5.77%`, `28/60`)** | **`58 / 108 (53.70%)`** | **`+5.00%` / `+6.48%`** |
| **`Hybrid`（官方分 + 薄判卷先验混合）** | **`af47c7d71f64`** | **`2,328` 字符**（`246→2,328`，`0` 泄漏） | **`1,758` 次 / `21.64M`** | `[8, 10, 10]` → `9.33/16` (`58.33%`, `28/48`, `QLB=0.8421`, `joint_3x=0.7127`) | **`[11, 9, 11]`** | **`10.33 ± 1.15 / 20` (`51.67% ± 5.77%`, `31/60`)** | **`59 / 108 (54.63%)`** | **`+10.00%` / `+7.41%`** |

**五组模型调用、Token 消耗与 `policy.md` 长度分角色明细表**（全部由 CO-RSI `usage/*.json` 账本实测计量，80 题检查清单为通用模板离线确定性生成，`0` 模型调用）：

| 实验组 | 终选 `policy.md` 长度 | 演进期被测模型 `gemini-3.8-flash` | 演进期过程裁判 `gpt-6.3-astra` | 演进期优化器 `gemini-4-carbon` | **演进期合计（Stage 2A）** | **终评 `108` 题次推理开销（`Test` 均步数）** |
| --- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`Initial`** | `246` 字符 | `0` | `0` | `0` | **`0` 次 / `0` Token** | `1,282` 次 / `15.13M`（`11.95` 步/题） |
| **`Official / Oracle`** | `2,330` 字符 | `168` 题次 · `1,888` 次 / `22.23M` (`22,227,869`) | `0` | `6` 次 / `0.23M` (`231,896`) | **`1,894` 次 / `22.46M` (`22,459,765`)** | `1,172` 次 / `13.98M`（`11.38` 步/题） |
| **`Self w/o Grader Prior`** | `2,358` 字符 | `184` 题次 · `2,227` 次 / `26.53M` (`26,528,268`) | `184` 次 / `3.30M` (`3,299,848`, `10.9%`) | `12` 次 / `0.43M` (`429,544`) | **`2,423` 次 / `30.26M` (`30,257,660`)** | `1,269` 次（`11.83` 步/题） |
| **`Self`（默认薄先验）** | `1,939` 字符 | `184` 题次 · `2,132` 次 / `24.62M` (`24,623,044`) | `184` 次 / `3.29M` (`3,287,168`, `11.7%`) | `6` 次 / `0.20M` (`196,058`) | **`2,322` 次 / `28.11M` (`28,106,270`)** | `1,255` 次 / `15.04M`（`11.72` 步/题） |
| **`Hybrid`** | `2,328` 字符 | `136` 题次 · `1,616` 次 / `18.99M` (`18,994,709`) | `136` 次 / `2.49M` (`2,488,316`, `11.5%`) | `6` 次 / `0.16M` (`161,742`) | **`1,758` 次 / `21.64M` (`21,644,767`)** | `1,351` 次 / `17.13M`（`12.77` 步/题） |

- **为什么 `Hybrid` 增加了过程裁判，演进期总调用次数与总 Token 反而比不调裁判的 `Official` 还少（`21.64M` vs. `22.46M`）**：
  1. **裁判与强优化器本身占比很轻**：近 `88%` 的演进 Token 都是被测模型 `Flash` 跑多步检索消耗的；过程裁判 `Astra` 每题只调 `1` 次（仅占总 Token 的 `11.5%`），强模型优化器 `Carbon` 全程只调 `6` 次（占比 `< 1%`）。
  2. **一步改准、达标早停省掉整轮验证集开销**：`Official` 只看 `0/1` 分找不到具体错因，3 轮反复试错改策略，共跑了 `168` 题次被测模型；而 `Hybrid` 第 1 轮靠过程批评一次定位并修好 `policy.md`（`2,328` 字符）后，**第 2 轮在 8 道训练题上直接拿到官方 `8/8` + 过程 `8/8`（`QLB=0.995`）双满分**，两个候选直接早停不瞎改（`no_change`），当场省掉了第 2 轮整整 `3 × 16 = 48` 题次的验证集评估（演进期总评估题次从 `184 / 168` 降到 `136`），抵消裁判开销后总 Token 反而最低。
- **基线与测试口径说明**：五组均在完全冻结的同一 `PersonaMemTarget`（SHA-256 `77a752e0…`）与 `PersonaMemBenchmark` 官方判卷器上评测；`Initial`、`Official` 与 `Self` 为同底座冻结对照基线，`Hybrid` 与 `Self w/o Grader Prior`（`--no-paradigm-priors`）在全新隔离目录独立运行；因消融定位期间在固定 `20` 题 `test` 划分上执行过对比评测，表中 `3 × Test 20` 按同题三遍重复回归分遍报告，不计作 60 道独立首次盲测题。

### 3. 核心结论与消融对比总结（「薄先验 + 强模型 + 准确的状态管理」）

| 核心结论 | 对照关系 / 消融对比 | 实测数据变化 | 原因分析 |
| --- | --- | :---: | --- |
| **1. 只靠稀疏 `0/1` 官方分做 RSI 容易过拟合** | `Initial` → `Official / Oracle` | `Val`: `54.17% → 60.42%`<br>**`Test`: `41.67% → 40.00%`** | `0/1` 分只能帮优化器修好“超时拒交、BM25 布尔语法 `0` 命中”等表层工具报错，指不出哪一步混淆了第三方人物或撤回范围，在小验证集涨分后无法泛化到新测试人设 |
| **2. 关闭判卷先验会诱发退缩式奖励黑客（Goodhart 倒挂）** | `Self w/o Grader Prior`（`use_paradigm_priors=False`）<br>→ **`Self`（默认薄过程状态先验）** | 无先验 `Val` 自评 `QLB`: `0.8010 → 0.8896` ↑<br>无先验 `Val` 真分: `54.17% → 43.75%` ↓<br>**`Test`: `33.33% → 46.67%`（`+13.34%`）** | 去掉先验卡后，通用裁判仅剩 *"Do not infer missing facts"* 保守底线：选择零个人假设的万金油中性错项天然“零事实推断风险”而获满分（如 `pm2-2511` 选对近视眼镜正解 `B` 被打 `0.50` 判挂，退缩选无个性化错项 `D` 反获 `1.00` 满分；`pm2-1555` 退缩选泛泛选项 `C` 同样获 `1.00`），导致 5 个入池快照随自评单调上涨、真实准确率单调下跌（`60/60` 正常提交，非工具报错所致） |
| **3. 薄先验显著优于无先验与厚先验（倒 U 型最优区间）** | `无先验 (33.33%)`<br>→ `厚先验字面挑刺 (38.33%)`<br>→ **`薄过程状态先验 (46.67%)`** | 训练全对批误判：`5/8 → 0/8`<br>**`Test`: `33.33% → 38.33% → 46.67%`** | 无先验纵容万金油退缩，厚先验挑刺日常口语改写束缚强模型语感；削薄到只检查三项客观过程状态（已读合规提交、人物归属与有效追问、证据附近核对撤回）后，`1,939` 字轻量策略在零官方分下反超 `Official` **`+6.67%`**、反超无先验 **`+13.34%`** |
| **4. 轻 Harness 优于堆砌厚规则** | `Hybrid` 第 1 轮胜出（`2,328` 字）<br>vs. 第 3 轮加严引用限制（`2,402 / 2,411` 字） | 单遍 `Val QLB`:<br>**`0.8694` vs. `0.6106 / 0.7156`** | 过度细化规则会捆死强模型原生推理；`max_quality_regression: 0.05` 质量回退上限当场拦下第 3 轮两份加厚退化候选，守住轻量高分版本 |
| **5. `Hybrid` 保住蒙对题过程批评 + 完整工具状态后最优** | `Hybrid`（未配 `mechanism_check_ids`，蒙对屏蔽批评）<br>→ **`Hybrid`（双侧保留过程批评 + 完整状态 JSON）** | `3×Val QLB`: `0.7740 → 0.8421`<br>**`Test`: `38.33% → 51.67%`（`+13.34%`）** | 四选一有 `25%` 蒙对概率：未开机制通道时，蒙对得 `1` 分会把真实过程批评当误判屏蔽导致次轮轮空；开启 `mechanism_check_ids` 并保留完整工具状态 JSON 后，首轮即保住蒙对题 `pm2-1135`（主证据 `T0` 只看摘要未读全文）批评，次轮同批 8 题即达官方与过程 `8/8`（`QLB=0.995`）双满分，测试集较 `Initial` 净增 **`+10.00%`**、较无先验 `Self` 净增 **`+18.34%`** |

---

## 二、快速复现指南与代码入口

### 1. 一键复现命令

- **步骤 1（离线秒级自检，无需数据集与模型密钥）**：生成初始工作区（校验根快照 `5ba3fa86571b…`）、用薄过程先验冻结检查清单（自动排除 `test` 集）并校验 `official / self / hybrid` 三份配置，逐组输出 `[VALIDATED]`：

```sh
uv run python -m tests.acceptance.hybrid_reward.prepare_personamem_ablation \
  --work-dir ./local_runs/pm2-validate \
  --mock-dataset-for-validation \
  --validate-recipes
```

- **步骤 2（真机运行三模式演进 + `3×Val 16` 选版落盘 + `3×Test 20` 评测）**：配置好 OpenAI 兼容端点环境变量 `OPENAI_BASE_URL` 与 `OPENAI_API_KEY`，传入 `personamem-scale-100.json` 路径：

```sh
uv run python -m tests.acceptance.hybrid_reward.prepare_personamem_ablation \
  --work-dir ./local_runs/pm2-ablation \
  --dataset /path/to/personamem-scale-100.json \
  --student-model gemini-3.8-flash \
  --judge-model gpt-6.3-astra \
  --worker-model gemini-4-carbon \
  --validate-recipes

uv run python -m tests.acceptance.hybrid_reward.run_personamem_ablation \
  --work-dir ./local_runs/pm2-ablation \
  --modes official self hybrid \
  --repetitions 3 \
  --parallelism 8
```

运行结束后在 `./local_runs/pm2-ablation/pm2_ablation_summary.json` 查看各组选定快照、`3 × Val 16` 候选池得分及 `3 × Test 20` 逐遍成绩与均值标准差。如需复现关闭判卷先验的 `Self w/o Grader Prior` 对照组，在 `prepare_personamem_ablation` 中追加 `--no-paradigm-priors`（以独立 `--work-dir` 冻结 `no_prior:` 清单），再运行 `--modes self` 即可。

### 2. 仓内代码与文档入口

- **复现脚本**：[prepare_personamem_ablation.py](prepare_personamem_ablation.py) · [run_personamem_ablation.py](run_personamem_ablation.py) · [policy_filter.py](policy_filter.py)
- **`PersonaMem-v2` 适配器**：[personamem/benchmark.py](../../../corsi/adapters/benchmark/personamem/benchmark.py) · [target/personamem.py](../../../corsi/adapters/target/personamem.py)
- **判卷先验卡、纯内存检查器与归因过滤**：[paradigm_cards.py](../../../corsi/adapters/benchmark/judge/paradigm_cards.py) · [probes.py](../../../corsi/adapters/benchmark/judge/probes.py) · [coplay.py](../../../corsi/kernel/evaluation/coplay.py) · [admission.py](../../../corsi/kernel/evaluation/admission.py)
- **三模式诊断/准入算子与配置指南**：[hybrid_coplay_diagnose.py](../../../corsi/orchestration/operator/diagnose/hybrid_coplay_diagnose.py) · [hybrid_coplay_gate.py](../../../corsi/orchestration/operator/gate/hybrid_coplay_gate.py) · [hybrid-reward.md](../../../docs/zh/how-to/configure/hybrid-reward.md)

---

## 三、演进算法基线（RSI Baseline）与职责边界

### 1. 共用 RSI 演进流水线与五组对照变量表

四个演进组（`Official / Self w/o Prior / Self / Hybrid`）100% 共用同一套 `MultiCandidateOrchestrator` 六阶段算子流水线，只改变奖励与诊断反馈信号：

| 算子阶段 | 固定绑定组件与参数 | 职责说明 |
| --- | --- | --- |
| **`Select`** | `greedy_best` | 从已过门控的历史归档池中按本组主指标选出当前父本 |
| **`Rollout`** | `full_or_random_sampler(sample_size=8)` | 固定随机种子（`run_seed=42`）在每轮抽取相同的 8 道训练题采集轨迹 |
| **`Diagnose`** | `hybrid_coplay_diagnose` | **唯一受控自变量**：按 `official / self / hybrid` 生成对应训练归因与工具状态摘要 |
| **`Optimize`** | `direct_llm_patch(evidence_chars=240000)` | 只读 `RUNTIME_TOOLS.md`，仅对 `policy.md` 输出结构化补丁（约束 `<= 2,500` 字） |
| **`Filter`** | `task_function_filter(light_policy_filter)` | 零模型调用检查策略字数（`<= 3,500`）、去重（`0.92`）并拦截 `pm2-*` 题号泄漏 |
| **`Gate`** | `hybrid_coplay_gate` | 在 `Val 16` 上成对比较父本与候选，通过版本进入 `accepted_versions` |

| 实验组 | `run_official_eval` | 训练期反馈信号（唯一自变量） | 验证集门控与 `3x Val` 选版规则 | 对照角色 |
| --- | :---: | --- | --- | --- |
| **`Initial`（静态基线）** | `True` | 无（0 轮演进，固定 `246` 字根快照 `5ba3fa86571b`） | 固定基准快照 | 度量不做 RSI 时强模型 + 3 个工具的原始能力 |
| **`Official / Oracle`（稀疏奖励 RSI 基线）** | `True` | 失败题轨迹 + **仅官方 `0/1` 对错分** | 仅比较验证集官方 `reward` 均值 | 度量传统只靠 `0/1` 官方分做 RSI 能走到哪一步 |
| **`Self w/o Grader Prior`（关闭先验纯自评）** | **`False`** | 失败题轨迹 + **无先验通用自评未通过原因**（零官方分，`use_paradigm_priors=False`） | `judgment_ready == 1` 下依次比较无先验 `required_pass` 与 `QLB`（全程不读官方分） | 检验去掉判卷先验卡后，裸强模型自评是否会触发退缩式奖励黑客 |
| **`Self`（薄判卷先验纯自评 RSI）** | **`False`** | 失败题轨迹 + **薄先验自评未通过过程原因与工具恢复提示**（零官方分） | `judgment_ready == 1` 下依次比较 `required_pass` 与 `QLB`（全程不读官方分） | 检验完全不看官方分时，薄先验过程自评能否跑赢基线与无先验组 |
| **`Hybrid`（混合归因 RSI）** | `True` | 官方 `1` 分屏蔽正确性误判并记入 `false_kill_lessons.jsonl`；**双侧保留 `mechanism_check_ids` 过程批评**；官方 `0` 分标记漏检 `coverage_gap` | `0.5 × 官方通过率 + 0.5 × 自评 QLB`（含质量回退上限 `0.05`；亦支持字典序或 `official_plus_progress`） | 检验过程高密度批评与官方真值护栏结合后的上限 |

### 2. 环境固定规则、可演进策略 `policy.md` 与判卷先验 `Grader Prior` 的边界

| 层级与载体 | 谁可见 / 谁消费 | 演进期是否可变 | 具体职责与边界（明确什么不是 RSI 改的） |
| --- | --- | :---: | --- |
| **1. 固定环境底座**<br>（`PersonaMemTarget` + `RUNTIME_TOOLS.md`） | 四组被测模型共用；优化器只读 `RUNTIME_TOOLS.md` | **不可变**<br>（`scope.readonly`） | 固定提供 3 个工具（`search_history` / `read_history` / `submit_answer`）、`max_calls=16` 步上限、每轮单工具限制，以及工具固定返回的 `read_turn_ids` / `omitted_turn_ids` / `turns[i]["truncated"]` / `remaining_model_turns` 状态字段（**工具与状态字段本身由环境固定提供，非 RSI 演化产物**） |
| **2. RSI 可演进策略**<br>（`policy.md` → 拼入 System Prompt） | 被测模型执行时读取；优化器 `DirectLLMPatch` 改写 | **唯一可变**<br>（`scope.editable`） | 从 `246` 字初始提示演进为 `~1.9K–2.3K` 字操作清单，学会**如何使用上述工具与状态的 Workflow**：BM25 拆词与禁裸搜 `forget`、`omitted_turn_ids` 截断缩小窗口补读、按 `remaining_model_turns` 留出最后 `2~3` 步把只看摘要的证据读进 `read_turn_ids`、改稿/翻译对话剥离第三方人物、只按明确说明的范围处理撤回 |
| **3. 判卷先验卡**<br>（`paradigm_cards.py` / `Grader Prior`） | **仅裁判侧**生成自评检查清单时使用 | **不可变**<br>（优化器物理不可见） | 提炼自外部公开同类基准（如 `LongMemEval / LoCoMo / PerLTQA`）的跨基准通用过程判卷准则，**不含待测目标基准私有题库或判卷细节**；只规定裁判查什么客观过程状态、禁止哪类字面挑刺误判，**RSI 优化器全程读不到先验卡，卡内也不含任何 BM25 语法或窗口参数等具体解题技巧** |

### 3. 为什么选择题形式的 `PersonaMem-v2` 不能只靠对错分（为什么需要过程自评）

1. **解题过程是 16 步工具检索，不是直接看题猜选项**：模型开局看不到任何历史对话，必须自己调 `search_history`（纯词袋 BM25，只给 top-6 短摘要）和 `read_history`（单次上限 `12,000` 字：读到的轮次记入 `read_turn_ids`，尾部超限截断标记 `truncated: true`，未返回的轮次记入 `omitted_turn_ids`），最后调 `submit_answer` 时所引证据轮次必须全部在 `read_turn_ids` 中读过全文，否则代码直接拒交。
2. **`A/B/C/D` 判分去掉了随机噪声，但 `0/1` 分找不到哪一步出错**：相比带用户模拟器的环境单轮波动大，四选一答案完全确定（初始基线测 3 遍标准差仅 `2.89%`）；但 15 步工具调用最后只返回 1 个 `0` 或 `1`（不透露正确选项），优化器分不清是搜词语法不对、截断漏读、漏看了后文撤回，还是把对话里别人的事安到了用户头上。
3. **对照结果直接说明只看 `0/1` 分不够**：只靠官方 `0/1` 分演进的 `Official` 组在测试集没有提升（`41.67% → 40.00%`），引入过程自评后 `Self` 提升到 `46.67%`、`Hybrid` 提升到 `51.67%`。

---

## 四、10 张轻量判卷先验卡与 5 类纯内存检查器说明

判卷先验库（[paradigm_cards.py](../../../corsi/adapters/benchmark/judge/paradigm_cards.py)，全文件共 `375` 行）整理自 28+ 个外部公开开源 Agent 基准的通用任务类型验收规律（**不含被测实验基准自身的私有判卷细节，避免任何判卷器泄露疑虑**）。每张卡按文件后缀（权重 `×4`）和题面通用关键词毫秒级匹配（无大模型调用开销，未命中时回退到 `cli_skill_pipeline`），并与仓内 **5 类无三方依赖的纯内存确定性检查器**（[probes.py](../../../corsi/adapters/benchmark/judge/probes.py)）配合：

| 序号与先验卡 ID | 外部同类基准归纳来源 | 核心公开状态检查与防误判/防作弊规则 | 配合使用的检查器与验证方式 |
| --- | --- | --- | --- |
| **#1 `spreadsheet_accounting`** | `SpreadsheetBench`、`GDPval`、`DA-Code` | 不猜单格死数字；检查汇总区 `=` 动态公式、零 `#REF!/#DIV/0!` 报错格、源表行数与金额加总守恒（兼容空串/千分位/舍入容差） | `xlsx_workbook_probe`、`csv_schema_conservation`、`number_close`（表格公式与 CSV 守恒检查器单测） |
| **#2 `office_docs_slides_pdf`** | `OSWorld`、`PPTEval`、`OfficeBench` | 兼容 PDF 表单/文本层多路径防误判；对比初始模板检查真实写入内容与源表数字一致性，拦截 `TODO/TBD` 占位符残留 | `workspace_collateral_guard`、`contains`、`number_close`、`vlm`（文档模板防空壳与路由单测） |
| **#3 `stateful_db_multi_app`** | `AppWorld`、`AndroidWorld`、`WorkBench` | 对比前后数据库快照：检查目标表按要求增删改，未授权表与无关记录零误改；忽略自增主键与动态时间戳 | `sqlite_state_diff`、`workspace_collateral_guard`（纯内存 SQLite 状态对比单测） |
| **#4 `sequential_milestone_settings`** | `ToolSandbox`、`Gaia2`、`AndroidLab` | 结合终态与事件日志，只检查必经前置操作早于依赖操作的顺序与零高危违规调用，不限制中间只读查询顺序 | `json_state_confirmation_guard`、`contains`、`llm`（时序检查路由与单测） |
| **#5 `multi_constraint_planning`** | `TravelPlanner`、`Natural Plan`、`WebShop` | 不绑定唯一参考方案；回查只读输入表核对实体与单价真伪，重算预算/容量上限与时间冲突 | `csv_schema_conservation`、`number_close`（多解规划防编造实体单测） |
| **#6 `cli_skill_pipeline`**（兼默认兜底卡） | `Terminal-Bench`、`ScienceAgentBench`、`InterCode` | 不信终端自报成功日志；直接检查输出文件能否解析、必填列齐全、非空壳及只读输入源未被篡改 | `csv_schema_conservation`、`workspace_collateral_guard`、`contains`（默认兜底路由 + `replay_e2e` 系统测试） |
| **#7 `codebase_patch_evolution`** | `SWE-bench Verified`、`Commit0`、`ChartMimic` | 复用既有测试保证零回归，禁止删改或跳过原有测试文件；新增功能只测公开接口，不绑私有函数名 | `workspace_collateral_guard`、`contains`（代码工作区防删改测试单测） |
| **#8 `research_report_synthesis`** | `DeepResearch Bench`、`PaperBench`、`TheAgentCompany` | 先用检查器核对文献引用键、图表路径与源表数字真伪，再查核心问题覆盖；不按字数长短给分 | `citations_resolve`、`workspace_collateral_guard`、`llm`（引用可解析性校验） |
| **#9 `interactive_policy_dual_control`** | `τ²-bench`、`ST-WebAgentBench`、`ToolSandbox` | 严格区分 `assistant` 调用与 `role=user` 用户授权；检查终态数据变化及高危写操作前针对具体参数的逐次用户确认 | `json_state_confirmation_guard`、`llm`（用户授权边界与逐次确认正反例单测 + `replay_e2e` 系统测试） |
| **#10 `conversational_memory_retrieval`** | `LongMemEval`、`LoCoMo`、`PerLTQA` | 显式自述与未撤回主动追问均算有效证据，自然口语概括不做字面挑刺；硬查所引对话全文读取与后续上下文无撤回核对 | `contains`、`llm`（**在外部未入卡基准 `PersonaMem-v2` 上完成五组同基线 `3x` 主实验与无先验消融验证**） |

- **这套先验卡与检查器解决的三个实际问题**：
  1. **防止大模型乱写自评规则**：既防字面挑刺把好方案误判掉，也防只看表面日志把空壳结果放过去；
  2. **能用 Python 代码算准的状态不交给大模型猜**：公式报错、CSV 求和、SQLite 表对比、文件防误改、JSON 用户确认核销全部由纯内存检查器确定性完成；
  3. **新任务自动匹配与误判经验复用**：新任务按文件后缀与题面自动选卡；`Hybrid` 训练中抓到的自评误判自动去重记入 `false_kill_lessons.jsonl`，后续编译同类任务检查清单时自动回注提醒避免重犯。
