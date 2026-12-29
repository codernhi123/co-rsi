# ALFWorld 单 Skill 两轮 TSI

[论文题单、完整题库与自定义抽样](../task-lists.md)支持从原配方生成独立实验。下文说明原配方的默认行为。

[配方](tsi.yaml) 仅编辑 `skills/alfworld/SKILL.md`。按 SkillOpt `a192a6fb0ac343babb1d2a00226b0cef550aa2a9` 的 `data/alfworld_path_split` 发布顺序固定 Train 39、Val 18、Test 134。[SkillOpt 论文 §4](https://arxiv.org/html/2605.23904v2) 写明选版 140 题，测试 134 题。本配方采用[作者发布清单](https://github.com/microsoft/SkillOpt/tree/a192a6fb0ac343babb1d2a00226b0cef550aa2a9/data/alfworld_path_split)的 18 题选版和 134 题测试，与 [SkillAdam 主实验清单](https://github.com/ruc-datalab/SkillAdam/blob/b6c9640f7a9e0d5e3a500c25bc4e6369eeca78f1/skilladam/data/profiles/alfworld_main_results.json) 逐项同序。不能据此声称复现了论文的 140 题选版。训练一轮分 20 和 19 题两批，seed 42。Val 仅做基线和准入，Test 仅对最终版本审计。

[官方游戏包](https://github.com/alfworld/alfworld/releases/download/0.4.2/json_2.1.3_tw-pddl.zip) 内部目录为 `json_2.1.1/{train,valid_seen,valid_unseen}`。[pins.txt](../../corsi/adapters/benchmark/alfworld/pins.txt) 依次保存发布 ID、包内路径 SHA-256、仅保留 grammar 和 PDDL 域及问题的规范 JSON SHA-256。准备阶段丢弃 walkthrough。执行侧给模型注入候选 Skill 和初始观察，仅开放动作工具及内置 Skill 读取。每题最多 50 次环境动作，评分独立重放并取 TextWorld 的 `won`。证据损坏、模拟器异常或用量缺失会中止。Gate 按 `success` 严格提升、已解题全部保留、观测 `tokens` 不超过两倍判断。

## 准备

在仓库根目录执行。已有 `examples/alfworld/.venvs/{games.zip,venv/bin/python}` 可跳过。模拟器与 CO-RSI 使用不同解释器。常规 Linux 环境可按以下方式安装，原生依赖编译需 C++ 工具链和 CMake。

```bash
D="$PWD/examples/alfworld/.venvs"
mkdir -p "$D"
curl -fL --max-filesize 40000000 https://github.com/alfworld/alfworld/releases/download/0.4.2/json_2.1.3_tw-pddl.zip -o "$D/games.zip"
echo "5df77ea759f2211a4106082839ddbbb790f1ba4e7d097ed732cf453f72aa36cf  $D/games.zip" | shasum -a 256 -c -
python3.12 -m venv "$D/venv"
"$D/venv/bin/python" -m pip install -r corsi/adapters/benchmark/alfworld/requirements.txt
```

上述安装步骤适用于 Linux。Apple Silicon 用户需另行准备兼容的 TextWorld PDDL 环境，并将 `evaluation.benchmark.config.alfworld_python` 指向该环境的解释器。

直接使用准备好的数据时，`evaluation.benchmark.config` 保留 `manifest` 和 `alfworld_python`，删除 `archive` 与 `seed`。清单入口的训练采样种子默认为 0，需同步设置 `orchestrator.operators.rollout.config.seed`。省略 `counts` 时使用完整清单。小样本清单须显式指定 `counts: {train: 2, val: 1, test: 1}`，并将两处 `batch_size` 设为 1。冻结后重载时，题量及题序须与清单一致。

## 离线验收

工作树须已安装 CO-RSI 及测试依赖。以下命令仅使用占位环境变量，不请求模型。系统测试用首个训练游戏的官方动作和重复观察驱动真实环境，校验成功、50 步截止、候选加载和证据绑定。缺少缓存或独立解释器时系统测试会跳过。

```bash
(
  set -e
  export PYTHONPATH="$PWD/src:$PWD" OPENAI_API_KEY=offline OPENAI_BASE_URL=https://example.invalid/v1 MODEL_NAME=offline WORKER_MODEL_NAME=offline
  P="$PWD/.venv/bin/python"
  C=examples/alfworld/tsi.yaml
  R="$(mktemp -d)"
  "$P" -m pytest -q tests/{unit_tests,system_tests}/adapters/benchmark/alfworld
  "$P" -m corsi doctor --experiment "$C" --components --format json
  "$P" -m corsi prepare --config "$C" --output "$R/experiment" --offline
  "$P" -m corsi doctor --recipe "$R/experiment/input/recipe.yaml" --components --format json
  "$P" -m corsi prepare --recipe "$R/experiment/input/recipe.yaml" --output "$R/recipe"
)
```

## 两轮小样本验收

在 `examples/alfworld/` 下复制 `tsi.yaml` 为 `smoke.tmp`，保留相对数据路径。将 `evaluation.benchmark.config.counts` 设为 `{train: 2, val: 1, test: 1}`，将 `orchestrator.operators.rollout.config.batch_size` 改为 1。每个切分取发布清单的前若干项，训练采样仍使用 seed 42。仅接受此组合或原始 39/18/134。题单、评分身份与正式实验分别校验，输出目录不能相互恢复。

配置下文的模型变量后运行以下命令。两次尝试使用同一题 Val 进行配对门控，不开启 Test 审计。结果只用于检查执行和选版流程，不能据此推断正式成绩。

```bash
PYTHONPATH="$PWD/src:$PWD" .venv/bin/python -m corsi run --config examples/alfworld/smoke.tmp --output local_runs/alfworld-smoke --offline
```

## 正式运行

配置 `OPENAI_API_KEY`、`OPENAI_BASE_URL`、`MODEL_NAME`、`WORKER_MODEL_NAME` 后，在新目录运行下方命令。会产生模型费用，`--offline` 仅限制数据获取。初始 Skill 位于 `examples/alfworld/seed/skills/alfworld/SKILL.md`（通过 `target.seed` 加载）。Target 每次最多 2048 输出 token，每题 52 轮（含读取 Skill、最多 50 步动作与最终回复）、1200 秒。LiteAgent Worker 每次 16384 输出 token、600 秒。评分 60 秒，框架重试为 0，模拟器进程输出上限 1 MiB。模型上下文和价格由服务端决定，配方未设置全局 token 或费用上限。

```bash
PYTHONPATH="$PWD/src:$PWD" .venv/bin/python -m corsi run --config examples/alfworld/tsi.yaml --output local_runs/alfworld-tsi --offline --audit-final
```
