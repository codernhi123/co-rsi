# WorkBuddy-Bench Office v1.0（实验性）

[English](README.en.md)

旧入口 `workbuddy`、`workbuddy_rule` 和 `examples.workbuddy.replay` 已删除。改用 `use: workbuddy_office`，把旧 `tasks` 改成 `config.task_ids`，`judge` 改成 `config.judge_model`，删除 `scoring` 和旧 `splits`。纯规则在 `use` 同级指定 `variant: rule`，不要配置裁判。在线执行须从旧 bundle 迁到完整快照。保留旧运行目录及原版本代码和环境供查看或恢复；不跨版本续跑或改写旧记录，迁移后另开空目录。

从仓库根目录执行命令。先准备共用的宿主和数据，再按 Agent 来源选择一条路径：

- **原生 JiuwenSwarm**：按 [JiuwenSwarm 指南](jiuwenswarm/README.md) 构建随源码提供的 Dockerfile，在同一划分上分别审计初始提示词和 GEPA 选中版本。构建依赖仓库根目录的 `corsi/`，仅下载 Office 示例包不够。
- **自备 Agent**：用 `sandbox_agent` 的 [eval50.yaml](eval50.yaml) 评测全部 50 题，或用 [evolution.yaml](evolution.yaml) 让 GEPA 尝试修改一次系统提示词。这两个配置不提供 Agent 实现。两条路径均需本地构建或准备镜像。

## 准备宿主和数据

建议使用 Linux、Python 3.12+，安装 CO-RSI、Git、Docker CLI 和支持 Linux 容器、镜像构建及快照的 Docker Engine。运行 `docker version` 确认服务可用。规则模式无需在宿主安装裁判插件或 Harbor。

首次准备从 [Tencent 数据集](https://huggingface.co/datasets/tencent/workbuddy-bench) 下载 `wb-bench-office-v1.0.tar.gz`，也可在 `evaluation.benchmark.config.archive` 指向原压缩包（相对 YAML 文件）。准备阶段校验压缩包及完整文件树，生成 `dataset/manifest.json` 并按题构建镜像。保留整个运行目录，勿向候选暴露其中的私有评分材料。

## 自备 Agent：准备基础镜像

自行构建 `workbuddy-office-agent:local`，或将 YAML 的 `evaluation.benchmark.config.image` 改为自己的镜像。基础镜像须满足：

- `/workspace` 为空，提供 shell、bash、tar、gzip、git、Python 3 和 Agent 运行依赖。预装各题 `environment/Dockerfile` 指定的评分依赖及需要的办公工具，例如 openpyxl、python-docx、python-pptx、pandas。任务构建只复用公开文件复制、解包、目录与 Git 初始化，不会执行原来的 pip 安装。
- `target.runtime.agent_argv` 是直接执行的参数数组，默认 `[/opt/agent/run]`。将可执行入口放在工作区外。每次启动从 `/workspace/instruction.md` 读取题目、从 `/workspace/prompts/system.md` 读取并实际使用候选系统提示词，按题目要求处理工作区文件并写入指定位置（如 `/workspace/output`）。`required_files` 只检查存在性；硬编码提示词会使演进无效。
- 保持 `handoff_mode: snapshot`。评分在隔离环境中读取完整 `/workspace`，包括初始 Git 仓库及修改；只打印答案或交付局部文件包不够。不要在镜像中放入密钥、测试或参考答案。

## 自备 Agent：需要在线模型时配置受控代理

示例默认 `no-network`。在线 Agent 需在宿主设置 `OPENAI_BASE_URL`、`OPENAI_API_KEY` 和 `MODEL_NAME`，将以下字段合并到所用 YAML 的 `target.runtime`，保留原字段，并将域名替换为实际上游主机：

```yaml
candidate_network_mode: egress-gateway
base_url_env: OPENAI_BASE_URL
api_key_env: OPENAI_API_KEY
model_env: MODEL_NAME
allowed_domains: [api.openai.com]
wire_api: chat
max_calls: 11
```

容器内的命令应使用注入的 `OPENAI_BASE_URL` 和 `OPENAI_API_KEY`（代理地址和短期令牌），调用 OpenAI 兼容的 Chat Completions。不要把上游密钥传给容器。确认后端支持受控出口且容器可达代理；不要改成开放网络。演进还需配置宿主 LiteAgent Worker 的模型与凭据，可用 `WORKER_MODEL_NAME` 单独指定模型。

## 自备 Agent：选择一套运行

**全量评测**：默认 50 题全部属于 test，无训练或验证集，保持 `loop.max_attempts: 0`。仅在 `mode: eval50` 下可在 `evaluation.benchmark.config` 设置 `task_ids: [channel-period-compare-L4-017]` 等 1 至 50 个不重复的题号；此时只评这些 test 题，不代表全量。先用 `plan` 核对配置，再运行；`plan` 不能验证镜像内命令和真实评分环境。

```sh
corsi plan --config examples/workbuddy_office/eval50.yaml
corsi evaluate --config examples/workbuddy_office/eval50.yaml --output runs/office-eval50
corsi report --output runs/office-eval50
```

**提示词演进**：按类别和 `seed: 0` 确定性划分 train/val/test 为 30/10/10，只有 `prompt` 可编辑。用 `--audit-final` 对最终选中的版本做测试集审计。不要把这 10 题的分数与全量 50 题直接比较，也不要用全量成绩调参后再宣称测试集未见。

```sh
corsi plan --config examples/workbuddy_office/evolution.yaml
corsi run --config examples/workbuddy_office/evolution.yaml --output runs/office-gepa --audit-final
corsi report --output runs/office-gepa
```

检查报告中的运行状态、选中版本、测试审计与失败记录。按评分模式读取指标：

- `variant: rule`（示例显式选择）：主指标 `rules_score` 是官方规则测试通过率。
- `variant: composite`（省略 variant 时的默认值）：主指标 `composite_score` 是官方合并后的得分，同时报告规则分 `rules_score` 和量规裁判分 `judge_score`。

明细中的 `score` 是兼容字段，值等于当前模式的主指标，不是额外一项得分。

准备失败、评分超时或缺少评分依赖不能解释为模型能力。已保存运行身份后，如执行中断，用原目录恢复，不再传入新配置，按原任务二选一：

```sh
corsi evaluate --resume --output runs/office-eval50
corsi run --resume --output runs/office-gepa --audit-final
```

如尚未建立运行身份，先检查准备错误，修复后使用新的空目录。修改数据、模型、镜像或评分口径后也请另开目录。

## 评分、费用与限制

正式评估在 `evaluation.benchmark` 使用以下配置，替换模型和地址。另建可信虚拟环境，在仓库根目录安装同版本代码和裁判依赖。通过宿主密钥管理注入 `WORKBUDDY_JUDGE_API_KEY`，不要写入 YAML 或镜像。

```yaml
use: workbuddy_office
variant: composite
config:
  mode: eval50
  image: workbuddy-office-agent:local
  judge_model: {model: GLM-5.3, parallelism: 3, timeout: 250, retries: 2, max_calls: 100, max_tokens: 16384}
```

```sh
python -m venv /opt/office-judge
export WORKBUDDY_JUDGE_PYTHON=/opt/office-judge/bin/python
"$WORKBUDDY_JUDGE_PYTHON" -m pip install "harbor @ git+https://github.com/harbor-framework/harbor.git@v0.18.0" "workbuddy-bench @ git+https://github.com/Tencent/WorkBuddy-Bench.git@1bcd5f6de61504e2684073a0b79bbb4ffe4dbdac" -e '.[workbuddy]'
export WORKBUDDY_JUDGE_BASE_URL=https://api.openai.com/v1
```

`WORKBUDDY_JUDGE_PYTHON` 必须是不同于主环境的虚拟环境解释器绝对路径。子进程从已校验数据加载官方插件，隔离依赖而非文件系统和网络。`WORKBUDDY_JUDGE_BASE_URL` 指向 HTTPS OpenAI 兼容端点；仅在获准外发题目、规则回执和交付证据时使用。可将 `WORKBUDDY_JUDGE_CACHE` 指向私有目录缓存成功判定；模型同名换版时换目录。

示例每题每次评估重复一次，评分超时 600 秒。模型裁判按实际请求计费，重试、修复和恢复可能额外计费，失败不回退到规则分；确认缺交不调用裁判。`token_usage` 是用量记录，不是账单。规则模式仍可能产生 Agent 和 Worker 费用。单次 `max_calls` 不是全局费用上限；GEPA 可能评估多题和多个版本。请在服务端设预算，另计镜像、快照和容器（每题 2 核、4096 MiB）。

## 回放冻结工作簿

仅限 [replay.py](replay.py) 列出的 10 个单 XLSX 开发任务。回放将工作簿放进题目初始环境，复用相同规则和裁判，不启动 Agent，也无法还原其他工作区修改。设置 `OFFICE_IMAGE` 为上述基础镜像，`ARCHIVE` 为本地原压缩包路径（相对 JSON 文件），`XLSX` 为该题工作簿路径，`SELF_SCORE` 为候选分数。以下综合评分会调用付费裁判；仅回归时在 `use` 同级添加 `"variant":"rule"` 并删除 `judge_model`。

~~~bash
mkdir -p blobs
SHA="$(sha256sum "$XLSX" | cut -d' ' -f1)"
cp "$XLSX" "blobs/$SHA"
cat > office.json <<EOF
{"use":"workbuddy_office","config":{"mode":"eval50","timeout":600,"judge_model":{"model":"GLM-5.3","parallelism":3,"timeout":250,"retries":2},"archive":"$ARCHIVE","image":"$OFFICE_IMAGE","task_ids":["channel-period-compare-L4-017"]}}
EOF
cat > samples.jsonl <<EOF
{"task_id":"channel-period-compare-L4-017","candidate_id":"run-1","sha256":"$SHA","reward":$SELF_SCORE}
{"task_id":"channel-period-compare-L4-017","candidate_id":"run-2","missing":true}
EOF
python -m examples.workbuddy_office.replay office.json samples.jsonl blobs > paired.jsonl &&
python -m corsi.adapters.benchmark.judge.quality paired.jsonl
~~~

每个文件以小写 SHA-256 命名。摘要不符、缺文件、裁判不可用或缺交声明与官方回执不一致会终止整批，不要当作零分。失败前已发出的请求仍可能计费。

## 配对诊断

在安装了CoRSI的仓库根目录执行以下命令。无需Docker、模型或WorkBuddy数据。

~~~bash
python -m corsi.adapters.benchmark.judge.quality examples/workbuddy_office/pairs.jsonl
~~~

每行对应同一任务、同一份交付物的一次配对。task_id和candidate_id组成唯一键。每次只比较一个冻结样本集、一种参考口径和一个候选裁判版本。重复执行要有独立的candidate_id。reference是参考分，reward是候选裁判分，均在[0,1]。status默认graded。missing表示确认缺交，unavailable表示评分不可用，这两种记录都省略分数。

- coverage是可评估次数（含缺交）占全部记录的比例。delivery_rate、mean和pass_rate以可评估次数为分母，缺交按零分。满分定义为1。
- saturation是已评分交付物中的满分比例。distinct、MAE、满分保留率和全局Spearman也仅看已配对交付物。并列使用平均秩。分母为空或序列恒定时，相应比率或相关系数为null。
- within_task仅比较同一任务中参考分不同的无序对。discriminability是候选分不并列的比例，correct_fraction是全部可比较对中正序的比例，decided_accuracy是非并列对中正序的比例。大样本应按任务分批，配对成本为各任务样本量平方之和的量级。
- false_full表示候选满分但参考未满，missed_full表示参考满分但候选未满。disagreements提供逐份追查的键和分数。两者是待核查的分歧，单凭分数无法确定哪一方判错。

示例的三份已交付样本中有一份候选满分与参考不符。另外一次缺交、一次不可用，参考平均分为0.375，通过率为25%。
