# ScienceWorld 多步科学实验

[English](README.en.md) · [论文](https://aclanthology.org/2022.emnlp-main.775/) · [官方实现与 Apache-2.0 许可](https://github.com/allenai/ScienceWorld/tree/1.2.3)

[配方](recipe.yaml)用 LiteAgent 读取[实验 Skill](seed/skills/scienceworld/SKILL.md)，再通过 `scienceworld_step` 逐步操作并观察结果。可用 Train 轨迹分析观察、规划和纠错方式，在同一组 Val 上比较修改前后的 Skill。示例只评估初始快照，不启动优化。

## 准备和离线验证

在 Linux 或 macOS 上从仓库根目录运行。ScienceWorld 目前仅随源码提供，暂不支持 `corsi example show` 或 `corsi example fetch`。首次安装需访问包源或预填缓存。使用单独的 Python 3.12 环境，`jdk4py` 提供 JVM，无需系统 Java、容器或外部数据服务。

```bash
uv sync --frozen --python 3.12
V=examples/scienceworld/.venvs/scienceworld
uv venv --python 3.12 "$V"
uv pip install --python "$V/bin/python" -r corsi/adapters/benchmark/scienceworld/requirements.txt
uv pip check --python "$V/bin/python"
```

以下四项测试在本机运行官方模拟器，不需要模型密钥。第一项重放 Train 动作，检查部分得分和错误终止。第二项在两个独立 JVM 中重放同一段跨房间的 100 次 Train 动作，对比完整轨迹。最后两项用本地脚本响应驱动 LiteAgent，分别验证完成 Train 任务后重放得满分，以及封存 Val 执行后中断、恢复评分和重复读取。已有独立环境可设置 `CORSI_SCIENCEWORLD_PYTHON` 指向其解释器，测试报告应为四项通过，跳过表示未验证。

```bash
uv run --no-sync pytest -q tests/system_tests/examples/scienceworld/test_scienceworld_live.py
```

## 用模型运行 Val

在本地环境中配置 `MODEL_NAME`、`OPENAI_BASE_URL` 和 `OPENAI_API_KEY`，使用支持工具调用的 Chat Completions 服务。`--offline` 约束数据准备，实际模型调用可能计费。命令输出临时目录，需长期留存时可将 `OUT` 改为新的持久目录。

```bash
set -eu
OUT="$(mktemp -d)"
OUT="$(cd "$OUT" && pwd -P)"
echo "$OUT"
uv run --no-sync python -m corsi prepare --offline --config examples/scienceworld/recipe.yaml --output "$OUT/experiment"
uv run --no-sync python -m corsi prepare --offline --recipe "$OUT/experiment/input/recipe.yaml" \
  --output "$OUT/run" --format json > "$OUT/prepared.json"
ROOT="$(uv run --no-sync python -c 'import json,sys; print(json.load(sys.stdin)["root_id"])' < "$OUT/prepared.json")"
uv run --no-sync python -m corsi evaluate --output "$OUT/run" --snapshot "$ROOT" \
  --split val --evaluation-id scienceworld-val --format json
```

中断后保留 `OUT` 和独立模拟器环境，使用同一 `ROOT` 和评估 ID 重跑最后一条命令。已封存的执行回执可直接重放。不要在选版期间使用 `evaluate --config`，该入口默认评估 Test。

## 任务与计分

- [ScienceWorld 1.2.3](https://pypi.org/project/scienceworld/1.2.3/) 的 wheel SHA-256 为 `e9737b9d099bfaad90ef053ad6ac1d795e2063ed320efdfc0e9d9c8b5bebf419`。每次启动校验包版本、SDK 文件和 JAR 摘要，JAR SHA-256 为 `f4e1fdce0cdabe1bab7128a7e78ea820210d9db3c28d7272bcbbc3f3a1c5f0d7`。JPype 在受监督的临时进程内连接 JVM，保留官方 `load/reset/step`。
- 准备时核对 30 类任务的官方变体序列。Train、Dev（Val）、Test 分别为 3,592、1,796、1,819 个，按任务名和变体编号互斥。各集合按种子、集合名和变体记录的 SHA-256 排序，取指定前缀。示例仅选 `find-plant`，种子 42，数量 2/1/1。去掉 `families` 可在全部类别采样，`counts: {train: all, val: all, test: all}` 取所选类别全部变体。私有清单绑定协议、顺序和选样参数。
- 不启用简化或生成参考轨迹。模型收到任务描述、当前观察和背包信息。每次提交一行 1–512 个可打印字符。官方环境设 `envStepLimit=100`，CO-RSI 另限 100 次动作，包括无效指令和不消耗环境步数的查询。达到任一终止条件即停止。
- HTTP 端点拒绝请求体中的重复 JSON 键。LiteAgent 在发送前将模型的工具参数解析为字典，重复的 `action` 只保留最后一个值。回执只记录实际执行的动作，无法还原上游已丢弃的键。
- 评分用新进程重放封存动作，校验任务、快照、重复序号和逐步状态与终局分数、步数和结束标志，另行记录观察和背包文本的比对结果。按[官方示例](https://github.com/allenai/ScienceWorld/blob/1.2.3/examples/random_agent.py#L108-L126)取最后一次 `info["score"]`，负分按 0 汇总，原始终局分保留在回放证据中。`score` 为每题等权平均分，范围 0–100。模型自报分数、单步奖励和过程最高分不参与计算。
- 正常零分标为 `score_source=graded`。框架为执行失败计入的替代 0 分标为 `failure`，结合 `valid`、`failure_scored` 和 `coverage` 解读。示例采用 `failure_policy: stop`，模拟器异常、摘要变化或回放不一致均应排查，不能据不完整覆盖率报告正式成绩。

官方 1.2.3 模拟器可能以不同顺序列出同材质颜料杯。新回执严格核对任务描述、每步动作、分数、移动次数、结束标志和终局状态。仅观察或背包文本变化时继续评分，检查 `scienceworld-replay.json` 的 `verbatim_match`、`original_trace` 和 `replay.trace`。文本差异不一定只是顺序变化，报告前应排查原因。旧回执仍要求逐字一致。
