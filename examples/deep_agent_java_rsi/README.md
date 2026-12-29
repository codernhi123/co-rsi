# DeepAgent + CO-RSI 评测与演进示例（QA 数据集版）

本示例用 CO-RSI 的**官方问答数据**评测 Java 版 DeepAgent，并演进它的系统提示词：

- **评测**：SearchQA（SkillOpt 2000 抽样）逐题调起 Java DeepAgent，按 SkillOpt Hard 协议计算 `correct` / `hard` / `f1`；
- **演进**：用 Train 失败反馈诊断，改写候选快照中的系统提示词，按 Val 分数决定是否采纳，最后用 Test 终评。

Java 侧只做一次无头问答；数据、评分协议、演进策略全部由 CO-RSI 负责。

## CO-RSI 提供的问答数据

CO-RSI 把 Benchmark 的“数据”和“评分”分开：`corsi/adapters/benchmark/<name>/data.py` 负责数据集与抽样，`benchmark.py` 负责评分。

| 数据集 | 数据来源 | 评分协议 | 在本示例中的用法 |
| --- | --- | --- | --- |
| `searchqa` | 固定上游快照 `jinjiajie/EvoOS`（SkillOpt 2000：train 400 / dev 200 / test 1400，带上下文） | `skillopt_hard_f1`（`correct` = Hard EM，另含 `f1`、`lite_*`）；`text_em_f1` 变体 | **默认**：按 12/6/8 抽样生成不可变清单 |
| `hotpotqa` | 本地 JSONL（多跳问答，带 Wikipedia 段落） | `hotpot_answer_em_f1` | 用 `--splits` 提供自己的 JSONL |
| `musique` | 本地 JSONL（MuSiQue-Ans） | `musique_answer_em_f1` | 同上 |
| `nq` | 本地 JSONL（MRQA v2 NaturalQuestionsShort） | `text_em_f1` | 同上 |
| `triviaqa` | 本地 JSONL（MRQA v2 TriviaQA-web） | `text_em_f1` | 同上 |
| `aime` | 固定题池（数学，非上下文问答） | 整数答案匹配 | 不在本示例范围 |
| `hello_world` | 内置 1 题 | 严格匹配 | 仅用于后端冒烟 |

要点：

- 只有 `searchqa` 有可下载的固定数据；其余 QA 数据集要求自备 JSONL（CO-RSI 只固定了转换与评分协议）。
- 数据集在 CO-RSI 里是**不可变清单**：`manifest.json` + `train.jsonl / val.jsonl / test.jsonl`，成员、抽样种子、评分器与文件摘要都写进清单，运行时可校验复用。
- `searchqa` 的行格式是 `{"id","input","answers","grader","metadata"}`，其中 `input` 已经是 `Answer the question using the supplied context. ... Context: ... Question: ...` 的完整提示词；评分时对模型输出取最后一行或 `<answer>...</answer>` 再归一化比对。
- 用户自备数据（hotpotqa 等）的行格式由各自 `data.py` 的 `task_from_row` 决定，例如 hotpotqa 需要 `_id/question/answer/context{title,sentences}`。

## 为什么能直接评测 Java DeepAgent

新架构里 Target 与 Benchmark 解耦：

```text
SnapshotTarget.run_candidate(candidate, snapshot_id, task)
        └─ 本示例：java -jar deep-agent-rsi --resources <candidate> --query-file <question>
                    └─ 返回 answer 文本

SearchQA.grade(task, result)
        └─ 用私有答案与 SkillOpt Hard 协议给 correct/hard/f1 打分
```

所以只要 Target 返回 `answer`，就能复用 CO-RSI 任一文本问答 Benchmark；换数据集不需要改 Java 代码。

## 目录结构

```
deep_agent_java_rsi/
├── pom.xml                          # 独立 Maven 工程，产出 deep-agent-rsi-0.1.0.jar
├── src/main/java/examples/deep_agent/rsi/
│   ├── DeepAgentRsiMain.java        # 单题执行器：读资源 → 跑一次 DeepAgent → 写结果 JSON
│   ├── RsiAgentSettings.java        # 读取 prompts/system.md 与 config/agent.json
│   └── RsiModelConfig.java          # 模型连接配置（环境变量优先，apiconfig.json 兜底）
├── corsi/
│   ├── deepagent_target.py          # CO-RSI SnapshotTarget：逐题调起 Java DeepAgent
│   ├── deepagent_worker.py          # 演进阶段 Worker：复用内置 AgentCoreClient，按环境变量读取模型
│   ├── recipe-evaluate.yaml         # 只评测（SearchQA，提示词，无 Worker）
│   ├── recipe-evolve.yaml           # 评测 + 提示词演进（SearchQA）
│   ├── recipe-skill-evolve.yaml     # SkillOpt：只演进 skills/**
│   ├── seed/                        # 提示词演进种子：prompts/system.md 可演进
│   ├── seed_skill/                  # Skill 演进种子：prompts/ + config/ + skills/main/SKILL.md
│   ├── datasets/                    # 生成物：SearchQA 清单与抽样文件（已 gitignore）
│   └── .cache/datasets/             # 生成物：上游原始文件缓存（已 gitignore）
├── scripts/
│   ├── prepare_qa_dataset.py        # 生成/校验 QA 数据集清单
│   ├── run_rsi.ps1                  # 一键：打包 → 数据集 → doctor → prepare → run → report
│   └── run_rsi.sh                   # Linux 等价脚本
└── .env.example
```

## 前置条件

| 依赖 | 要求 |
| --- | --- |
| JDK / Maven | JDK 17+、Maven 3.9+ |
| agent-core-java | 从 <https://gitcode.com/openJiuwen/agent-core-java.git> 克隆 `develop` 分支并先编译安装到本地 Maven 仓库（`mvn install -DskipTests`），步骤见「快速开始」第 1 步 |
| Python | 3.11 ~ 3.13 |
| CO-RSI | 本仓库根目录（下文用 `<path-to-co-rsi>` 表示），首次使用执行 `uv sync --locked` |
| 模型服务 | OpenAI 兼容的 Chat Completions 接口 |
| 网络 | 首次生成 SearchQA 清单需要访问 HuggingFace；国内建议用镜像 `https://hf-mirror.com` |

> 下文中的 `<path-to-co-rsi>` 请替换为本机 CO-RSI 仓库根目录，`<path-to-agent-core-java>` 请替换为本机 agent-core-java 仓库根目录。
>
> 不需要 Docker：任务自带 Target 在本机受管子进程里执行。

## 快速开始

### 1. 编译 agent-core-java（首次）

示例依赖本地 Maven 仓库中的 `com.openjiuwen:agent-core-java`。先从官方仓库克隆 `develop` 分支并安装（命令在任意目录执行）：

```powershell
git clone -b develop https://gitcode.com/openJiuwen/agent-core-java.git <path-to-agent-core-java>
cd <path-to-agent-core-java>
mvn install -DskipTests
```

安装产物会写入本地 Maven 仓库；agent-core-java 根 `pom.xml` 里的版本号就是产物的版本。回到本示例目录后执行下面的步骤；如果之后执行 `mvn package` 提示找不到 `agent-core-java` 或版本不匹配，请核对示例 `pom.xml` 中的 `agent-core-java.version` 与 agent-core-java 根 `pom.xml` 的版本是否一致（README 不固定具体版本号，以 develop 分支实际版本为准）。

```powershell
cd <path-to-co-rsi>\examples\deep_agent_java_rsi
```

### 2. 配置模型

```powershell
Copy-Item .env.example .env
# 编辑 .env：OPENAI_BASE_URL / OPENAI_API_KEY / MODEL_NAME
```

### 3. 生成 SearchQA 数据集清单（首次）

```powershell
# 默认 12/6/8 抽样、使用 hf-mirror 镜像
python scripts\prepare_qa_dataset.py --benchmark searchqa --counts 12,6,8 --seed 7

# 直连 HuggingFace
python scripts\prepare_qa_dataset.py --benchmark searchqa --endpoint https://huggingface.co
```

输出 `corsi/datasets/searchqa/{manifest.json,train.jsonl,val.jsonl,test.jsonl}`；上游原始文件缓存在 `corsi/.cache/datasets/<cache_key>/`，重复生成不会重复下载。想换抽样数量必须加 `--force` 重建。

### 4. 一键运行

```powershell
# 首次：准备 CO-RSI 的 Python 环境
.\scripts\run_rsi.ps1 -Mode evaluate -SetupCorsi

# 之后：评测基线 / 演进提示词
.\scripts\run_rsi.ps1 -Mode evaluate
.\scripts\run_rsi.ps1 -Mode evolve
```

脚本按“显式 `-PythonExe` > `<CorsiHome>\.venv` > PATH 中的 `python`”选择解释器；缺少数据集清单时会自动调用 `prepare_qa_dataset.py`。可用 `-Counts 8,4,6`、`-DatasetMirror`、`-RebuildDataset` 调整。

### 5. 分步执行（等价做法）

```powershell
# 前置：已按第 1 步在 agent-core-java 根目录执行过 mvn install -DskipTests
$env:PYTHONPATH = "<path-to-co-rsi>\src;<path-to-co-rsi>;<path-to-co-rsi>\examples\deep_agent_java_rsi\corsi"
$env:CORSI_MODEL_ENV_FILE = "<path-to-co-rsi>\examples\deep_agent_java_rsi\.env"

cd <path-to-co-rsi>\examples\deep_agent_java_rsi
# 打包本示例（Java DeepAgent 执行器）
mvn -q package -DskipTests
python scripts\prepare_qa_dataset.py --benchmark searchqa
python -m corsi doctor  --recipe corsi\recipe-evaluate.yaml --components --format json
python -m corsi prepare --recipe corsi\recipe-evaluate.yaml --output runs\evaluate
python -m corsi run     --resume --output runs\evaluate --audit-final
python -m corsi report  --output runs\evaluate --format json
```

> `agent-core-java` 只需在首次或升级时编译安装一次；示例代码的 Java 修改需要在本示例目录重新执行 `mvn package`。

### 6. 换用其他 QA 数据集

```powershell
python scripts\prepare_qa_dataset.py --benchmark hotpotqa `
  --splits train=train.jsonl,val=val.jsonl,test=test.jsonl
```

然后把 recipe 里的 Benchmark 改成对应条目：

```yaml
evaluation:
  benchmark:
    use: hotpotqa
    config:
      manifest: datasets/hotpotqa/manifest.json
```

`musique`、`nq`、`triviaqa` 同理，只需替换 `use` 与清单路径。

## 一次参考运行（本机实测，随模型与网络变化）

SearchQA 抽样 12/6/8，模型 `local-GLM-5.3-Flash`：

| 阶段 | 结果 |
| --- | --- |
| 基线 Val | `correct=0`、`f1=0.133`（前后缀污染了“只返回短答案”） |
| 第 1 轮演进 | 诊断“固定前后缀与题面冲突”，改写提示词；候选 Val `correct=0.833`、`f1=0.917` → 采纳 |
| 第 2 轮演进 | 模型判定无需再改或诊断超时；保留第 1 轮版本 |
| Test 终评 | `correct=0.75`、`f1=0.821`、`hard=0.75`、平均 `tokens≈1270` |
| 单题耗时 | 约 4~17 秒（JVM 启动 + 一次模型调用） |

演进配置里有两条稳定性设置：每轮只取 6 道训练题做诊断（`rollout.sample_size`）、Worker 输出预算 16K（`worker.client.config.max_tokens`）。模型服务偶发超时会让某一轮失败，已采纳的版本与 Test 终评不受影响；重跑用新目录或 `--resume` 继续。

## Skill 演进（SkillOpt）

示例还提供 Skill 演进：`seed_skill/` 里是中立系统提示词 + 一个“有害”技能（要求用中文回答、先复述问题、结尾加解释），Scope 只开放 `skills/**`，用 SkillOpt 的 patch 训练路径演进技能，严格准入（候选 Val 必须**严格高于**父本）。

Java 侧会把 `skills/<name>/SKILL.md` 去掉 front-matter 后追加到系统提示词（`## Skill: <name>` 段落），所以技能内容会真实影响模型输出。

```powershell
python -m corsi doctor  --recipe corsi\recipe-skill-evolve.yaml --components
python -m corsi prepare --recipe corsi\recipe-skill-evolve.yaml --output runs\skill-evolve
python -m corsi run     --resume --output runs\skill-evolve --audit-final
```

SkillOpt 编排会自动评测 Val 基线（表中“Skill 基线”即该阶段结果），无需单独的 Skill 评测 Recipe；如需独立评测 Test，可使用 `corsi evaluate` 指定快照与划分。

本机实测（SearchQA 12/6/8，模型 `local-GLM-5.3-Flash`）：

| 阶段 | 结果 |
| --- | --- |
| Skill 基线 | Val `correct=0`、`f1=0.030`；Test `correct=0` |
| 第 1 步（失败反思） | `replace` 掉 3 条有害规则并追加 “Output precedence”，候选 Val `correct=0.833` → 采纳 |
| 第 2 步（成功反思） | 追加“专名完整拷贝”“干扰文档辨别”两条；候选 Val 同为 `0.833` → `rejected_gate` |
| Test 终评 | `correct=0.75`、`f1=0.833`、`hard=0.75` |

演进前后技能（`skills/main/SKILL.md`）的关键差异：

```text
演进前（种子）                         演进后（采纳版本）
- 用中文回答（即使上下文是英文）   →   逐字拷贝上下文中的短答案，专名保留原文
- 先复述问题                       →   题目要求只返回短答案时，整条回复只能是答案
- 答案后加一句解释                 →   不加重述、不解释、不加“答案：”标签、不加引号
                                    →   只有题目要求解释时才补一句
                                    →   绝不输出空回复，不确定时给上下文中最可能的答案
                                    →   新增 “Output precedence”：题面格式优先于默认风格
```

## 结果解读

- `correct`：SkillOpt Hard 协议的准确率（主指标，决定准入与 Test 终评）；
- `hard` / `lite_exact_match`：严格/轻归一化下的精确匹配（明细可见）；
- `f1` / `lite_f1`：与参考答案的 Token 重叠 F1；
- `tokens`：Target 上报的观测 token 数；
- `runs/<mode>/archive.jsonl`：全部评测事实；`snapshots/` 里可直接 diff 每轮 `prompts/system.md`。

## 可演进资源与权限

| 路径 | 权限 | 说明 |
| --- | --- | --- |
| `prompts/system.md` | editable | 提示词演进的主要目标 |
| `config/agent.json` | 不在 Scope 内 | `max_iterations`、`max_tokens`、`temperature` 等；Target 仍从快照读取 |

`config/agent.json` 刻意不进 Scope：它只作为运行参数，不参与候选改写，也不会被复制进优化工作区（Windows 下只读文件会让工作区清理报 `WinError 5`）。

## 关于种子提示词

`seed/prompts/system.md` 故意加入两条与题面冲突的固定要求（`答：` 前缀、结尾“以上是我的分析。”）。SearchQA 要求“只返回简短答案”，所以基线 `correct` 接近 0、`f1` 只有少量重叠；去掉这两条后答案变成纯短答，准确率会明显上升——这正是本示例想演示的效果。

如果只想验证评测链路，把种子提示词换成任意普通提示词即可。

## 常见问题

| 现象 | 处理 |
| --- | --- |
| `mvn package` 报找不到 `com.openjiuwen:agent-core-java` 或版本不匹配 | 按「快速开始」第 1 步克隆 agent-core-java 的 `develop` 分支并执行 `mvn install -DskipTests`；再核对示例 `pom.xml` 的 `agent-core-java.version` 与 agent-core-java 根 `pom.xml` 版本一致 |
| 数据集下载 `403` / `429` | 用默认镜像 `hf-mirror.com`（脚本已带 User-Agent 与重试）；仍失败时换 `-DatasetMirror` 或手动把文件放进 `corsi/.cache/datasets/<cache_key>/` |
| `Offline ... source is missing` | 缓存目录缺文件；去掉离线参数或先完成一次下载 |
| `corsi` 导入失败 / 缺包元数据 | 在 CO-RSI 目录执行 `uv sync --locked`，或用 `python -m pip install -e .` 安装 |
| 诊断阶段报 `No module named 'openjiuwen'` | 演进依赖 Python 版 `openjiuwen`（CO-RSI 的 Worker 包装），评测不受影响；先完成 `uv sync --locked` |
| `doctor` 报 `model.prices` warn | 未提供模型价格，只影响成本预算，不影响评分 |
| 个别题答案为空 | 模型偶发只输出推理、无最终文本；该题按 0 分计，不影响整轮 |
| 想换模型 | 只改 `.env` 的 `MODEL_NAME`；Worker 与 Java Target 共用同一模型服务 |
