# SpreadsheetBench Verified 400 单 Skill TSI

[论文题单、完整题库与自定义抽样](../task-lists.md)支持从原配方生成独立实验。下文说明原配方的默认行为。

[两轮配方](tsi.yaml) 仅允许编辑 `skills/spreadsheetbench/SKILL.md`。固定 LiteAgent 解题，Worker 基于 Train 证据诊断与编辑。每轮一题，候选与父本在同一 Val 上配对，要求 hard 严格上升、已解题全部保留、实际 token 不超过父本两倍。平分保留父本。

## 数据与口径

- 归档取自 [KAKA22/SpreadsheetBench](https://huggingface.co/datasets/KAKA22/SpreadsheetBench/tree/ab0b742b0fc95b946f212d80ac7771b5531272e4)。[清单与校验和](../../corsi/adapters/benchmark/spreadsheetbench/data.py) 固定原始压缩包、三份依赖 wheel 和 [题单](../../corsi/adapters/benchmark/spreadsheetbench/assets/split.json)。按 SkillOpt 版本 `a192a6fb0ac343babb1d2a00226b0cef550aa2a9` 的公开划分取 80/40/280。
- 默认仅取 2/1/1，各池按 SHA-256(`42:split:id`) 升序截取。正式版用全部 80/40/280，保留发布顺序。同改 `orchestrator.operators.rollout.config.batch_size` 为 40，使两轮覆盖 Train。单题 Val 仅验证链路。
- 每题取第一对工作簿。5 道未编号题用 initial/golden。题 42930 的目录内参考文件名为 `1_43930_golden.xlsx`，按目录匹配并固定包摘要。该映射仍需上游确认。区域解析支持缩写和错位引号。这些兼容处理需在对外比较时披露。
- 模型只接收题面、指定区域和有限的输入预览。一次提交 Python，读 `/job/input.xlsx`，写 `/tmp/output.xlsx`。写入计算后的值。独立判分容器用 openpyxl 3.1.5 的 data_only 模式，在指定区域逐格核对，数值保留两位、日期按序列日、时间按发布规则处理，忽略样式，不执行公式重算。全部相符记 hard=1。跨题取均值。此为本地单提交协议，尚无与论文成绩直接对比的依据。
- 提交容器无网、无凭据、只读挂载输入，非 root，512 MiB、1 CPU，脚本限时 25 秒，输出上限 8 MiB。判分容器只读候选工作簿和私有参考，不执行候选代码。脚本超时、缺失或错误输出记 0。镜像、传输、清理和评分设施异常中止，不能当成错答。运行目录和缓存含私有材料，不交给模型或 Worker。

### 判分差异

运行记录中的 `spreadsheetbench:verified400:isolated-python-compat:v3` 绑定当前判分源码、提交入口、镜像及 wheel 摘要。v3 仅对可转为有限浮点数的数值文本做数值比较，保留 `NaN`、`Infinity` 和 `1e400` 等文本逐字比较。v2 的归档需使用原评分实现复查。此版本会把 `B2:4` 展开成 `B2:B4`，整列 `B:B` 的末行取自参考工作簿。[SkillOpt 上游解析器](https://github.com/microsoft/SkillOpt/blob/a192a6fb0ac343babb1d2a00226b0cef550aa2a9/skillopt/envs/spreadsheetbench/evaluator.py#L83-L146) 在这两种情况下可能跳过比较或抛出异常。用合成工作簿覆盖了正确和错误两类结果。与论文横向比较时应冻结相同任务、文件名映射、执行预算和判分实现，在同一留出集上重新评分。

## 从仓库根目录复验

使用已同步的开发环境和本地 Docker。先预置 [评分器所列](../../corsi/adapters/benchmark/spreadsheetbench/sandbox.py) 的本机架构 Python 镜像。命令不会拉取镜像或请求模型。已有缓存可跳过下载。

```bash
export PYTHONPATH="$PWD/src:$PWD"
export CORSI_SHEET_CACHE="$PWD/examples/spreadsheetbench/.audit.tmp/cache"
# .venv/bin/python -c 'import os; from corsi.adapters.benchmark.spreadsheetbench.data import sources; sources(os.environ["CORSI_SHEET_CACHE"])'
CORSI_SHEET_DOCKER=1 .venv/bin/python -m pytest -q tests/{unit_tests,system_tests}/adapters/benchmark/spreadsheetbench
```

真实演进需配置 OPENAI_API_KEY、OPENAI_BASE_URL、MODEL_NAME、WORKER_MODEL_NAME，并在提交前确认模型与预算。以下命令会调用模型。首次使用空输出目录。独立 Test 留到协议与候选冻结后执行。

```bash
.venv/bin/python -m corsi prepare --config examples/spreadsheetbench/tsi.yaml --offline --dataset-cache "$CORSI_SHEET_CACHE" --output local_runs/sheet-tsi
.venv/bin/python -m corsi run --resume --offline --output local_runs/sheet-tsi
```
