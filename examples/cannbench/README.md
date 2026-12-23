# CANNBench 昇腾算子示例

若要优化**完整算子源码产物**，使用[产物调优入口](PRODUCT_TUNING.md)。通用产物 Agent 按任务文件诊断和交付源码，平台依据正式评测决定是否接受。下文介绍优化运行环境说明 `brief.md` 的入口。

本场景把 CANNBench 的算子数据集接进 Co-RSI：数据集提供算子规格与官方判分，
RSIagent 的 `cannforge` 提供算子 agent，平台只负责固定输入、切分数据集、托管执行、判分与归档。

这里演进的对象是**运行算子 agent 的外层 harness**（`brief.md`），不是 agent 本体。
`cannforge` 的 `cannforge.ts`、里程碑循环、提示词和容器内 agent 都不改动；平台通过
`--workspace` / `--task` / `--rounds` / `--agent-mode` / `--json-out` 这几个已有的外层参数驱动它。

## 组件

| 角色 | 实现 | 说明 |
| --- | --- | --- |
| 目标 | `corsi.adapters.target.cannbench.cannforge.CannforgeAgent` | 每个算子调一次 `cannforge`，把产出的算子目录打包成运行产物 |
| 基准 | `use: cannbench`、`variant: operator-split` | 扫描 `tasks/levelN/<算子>`，按 seed 切分 Train/Validation/Test，用官方脚本判分 |
| 可编辑面 | `brief.md` | 追加给算子 agent 的环境与依赖说明，是唯一的演化面 |
| 命令入口 | `python -m examples.cannbench.optimize_brief` | `init` / `run` 的薄封装，可配合 `corsi prepare/run` |

固定算子源码调优使用 `use: cannbench`、`variant: fixed-operator`，在 `config.operator` 中填写算子路径，例如 `level1/exp`。Train 和 Validation 使用同一公开用例集；固定源码调优可在同运行、同源码和同条件下复用完整 Validation 作为 Train 反馈。报告从已归档的条件读取模式、固定算子及用例策略。固定模式的成绩衡量同一算子上的源码调优效果。

数据集按算子切分：一个 Task 就是一个算子，`content_id` 是 `desc.md`、`proto.yaml`、
`cases.yaml`、`cases.csv`、`golden.py` 五个文件的合并摘要；任一文件变化都会改变
`dataset_revision`，恢复运行会拒绝继续。切分由 `seed` 固定，Validation 集在整个运行内不变。

固定算子动态配方可通过 `--agent-backend codex` 选择会话级 MCP 工具，或通过
`--agent-backend pi` 选择 Pi 扩展。Pi 的阶段工具要求使用单独的 Agent UID 和满足
`--corsi-agent-probe` 契约的启动器。工具清单按阶段绑定。串行 Optimize 的 Filter 校验成功
A/B 后的最终源码 case 回执，并行 Optimize 的 Filter 校验最终源码的完整公开套件回执。
默认 WorkSwarm 容器以隔离 UID 启动，并通过原生逐会话 host tools 注册。自定义 WorkSwarm 隔离启动器须转发 `--corsi-stage-tools`。

知识包的构建、查询和随包发布的领域材料由 [knowledge/](knowledge/) 维护。案例的运行实现集中在 [`src/`](src/)。`seed/` 保存 brief 模式的初始快照，`task/` 保存固定算子调优使用的任务文件。下文命令继续从案例根目录的入口启动。

## 判分

Target 归档候选工程，按 `evaluation.benchmark.config.eval.command` 执行官方评测并返回评分回执。Benchmark 核对回执、工件及 `cann_final_eval_*.json`；缺少回执时由同一执行器测量一次。`score` 取正式报告中的 `overall_score`，可超过 100。`correct` 为通过用例的比例。

可用的模板变量：`{project}`、`{task}`、`{task_dir}`、`{operator}`、`{reports}`、`{device}`、
`{cann_bench}`。`eval.kind: ssh` 时额外支持 `{remote_project}` 与 `eval.upload` 上传模板，
用于在远程昇腾机器上判分。

## 运行

正式执行需要 POSIX（本机的 `ProcessExecutor` 在非 POSIX 平台直接拒绝），因此在
`corsi-framework` 容器里跑。以下命令在仓库根目录执行。

先构建镜像（首次或改代码后）：

```powershell
docker build -f corsi/substrate/container/runtime/Dockerfile --target framework --build-arg CORSI_EXTRA=cannbench -t corsi-framework .
```

准备挂载点：数据集、RSIagent 检出、场景目录、运行目录：

```powershell
$runRoot  = Join-Path (Get-Location).Path "local_runs/cannbench-brief"
New-Item -ItemType Directory -Force $runRoot | Out-Null
$workMount = "type=bind,source=$runRoot,target=/work"
$benchMount = "type=bind,source=D:\code\CANNBench\cann-bench,target=/opt/cann-bench,readonly"
$rsiMount   = "type=bind,source=D:\code\RSIagent,target=/opt/rsiagent,readonly"
$scenarioRoot = (Resolve-Path examples/cannbench).Path
$scenarioMount = "type=bind,source=$scenarioRoot,target=/scenarios,readonly"
```

场景目录要单独挂进去：`recipe.yaml` 里的 `source: ./seed` 相对配方文件解析，所以
`/scenarios/seed` 就是本次实验的初始快照。

### 真实演进

```powershell
docker run --rm --init --mount $workMount --mount $benchMount --mount $rsiMount `
  --mount $scenarioMount `
  --mount "type=bind,source=D:\code\agent_evolving\.env,target=/run/model.env,readonly" `
  --entrypoint uv corsi-framework run --no-project --env-file /run/model.env `
  --python /opt/corsi-env/bin/python /scenarios/optimize_brief.py init `
  --run-dir /work/run --dataset-root /opt/cann-bench --rsi-root /opt/rsiagent `
  --seed-dir /scenarios/seed --mode agent --grading-mode official `
  --eval-command "bash scripts/run_evaluation.sh --source-dir {project} --task-dir {task_dir} --operator {operator} --device-id {device} --reports-dir {reports}" `
  --eval-cwd /opt/cann-bench --eval-device 0
```

`run` 用同一条命令把 `init` 换成 `run`（可加 `--audit-final`）。`--mode agent` 需要
`--rsi-root`，并且容器里要有 `node`（`rsi-cannbench` 镜像自带）与 `rsi-cannbench:clean`；
`cannforge` 会在容器里再起一个容器，所以外层容器要能访问 Docker socket，否则把
`cannforge` 换成在宿主机执行的等价脚本。

也可从 [brief 配方](recipe.yaml)调整数据集、模型和验证机参数，用 `corsi prepare --recipe <配方> --output <运行目录>` 准备，再用 `corsi run --resume --output <运行目录>` 启动或恢复。

## 关于 RSIagent 的改动

只改了外层脚本 `src/cli.ts`：`cannforge` 新增 `--json-out <文件>`，在每个算子结束后把
`{experimentId, workspace, agentMode, rounds, maxAttempts, tasks, slots, artifactsDir, status}`
写成 JSON（失败路径也会写）。`slots` 记录每个算子的 `milestone / action / attempts / note / passed`。
平台读这份摘要拿实验 ID 与算子产物目录；拿不到时回退到 `EXPERIMENT_ID=` 行和
`.rsi/experiments/<id>/artifacts/` 目录。`cannforge.ts` 与 agent 本体没有改。

## 已知限制

- `cannforge` 每轮都是完整 agent 会话，一个算子的一次执行可能几十分钟到几小时，
  Cannforge 的生成预算默认 5400s。`execution_timeout` 需包含生成与官方测量的预算。
- 官方评测串行占用一台 NPU，Validation 多算子时总时限按算子数放大。
- 容器内已有 `cann-bench` 副本只用于列算子；判分使用 `--eval-cwd` 指向的那份数据集，
  两者的 `tasks/` 必须是同一版本。
- 官方评分适配支持独立 SSH 验证机，真实验收记录见下节；这不代表完整 agent 演进已验收。

## 在指定验证机评分已有算子

复制 [grading.ssh.example.yaml](grading.ssh.example.yaml) 为本地 `grading.ssh.local.yaml`，填写验证机和设备。占位配置指向
`verifier.example.invalid:/home/verifier/cannbench_ws/venv`，先加载 CANN 环境，再调用官方评测。
本地需安装 `cannbench` 可选依赖（`uv sync --extra cannbench`），并已在系统
`known_hosts` 中核对记录验证机公钥。密码通过 `CORSI_CANNBENCH_PASSWORD`
环境变量提供，不写入配置。默认设备 6，按实际空闲设备调整。

[完整演进配方](recipe.yaml)也使用相同的验证机配置结构；若在容器中
运行平台，需要将密码环境变量传入容器，并提供已核对的 known_hosts。
上文旧 CLI 示例中的本地 eval 配置需相应改为 SSH 配置，或直接使用该完整配方。

```powershell
# 在终端中预先设置 CORSI_CANNBENCH_PASSWORD；不把密码写入脚本或历史。
$env:PYTHONPATH = "src"
python examples/cannbench/grade_project.py `
  --config examples/cannbench/grading.ssh.local.yaml `
  --project <已有源码目录或tar.gz> `
  --run-dir local_runs/exp-grade-unique
```

`--run-dir` 必须是新目录。评分输入是用户已有的候选工程目录或 tar.gz。脚本调用与平台相同的 Benchmark 判分接口，保存
`preparation.json`、源码包、`result.json`、官方 JSON 与执行日志。
`score` 直接取官方 `overall_score`，`correct` 取用例通过比例；只有匹配当前
算子的 final 性能报告才可计分。深层原始 `prof_data` 保留在验证机，不在 Windows 解包。
该入口不调用模型、不生成算子，也不执行外层 Gate 晋升。

2026-11-09 已用验证机现有 Exp 源码工程完成正式评分：20/20 case 通过，
`correct=1.0`、官方 `score=56.91351598746899`，全程约 123 秒。
证据保存在 `local_runs/exp-real-20261109-03/`，实施记录见
评分身份、报告发现和分数校验由 [Benchmark 实现](../../corsi/adapters/benchmark/cannbench/benchmark.py)统一维护。
