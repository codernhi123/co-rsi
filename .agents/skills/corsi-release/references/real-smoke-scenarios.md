# 阶段 2（L6）真实闭环并行冒烟场景手册

本文配合 `.agents/skills/corsi-release/scripts/real_smoke_helper.py` 使用，定义 CO-RSI 发版阶段 2（L6）多场景并发真实验证的职责边界、场景矩阵、运行前交互选配流程及已知陷阱。

## 职责边界

- **只消费、不打包**：`real_smoke_helper.py` 不包含任何 Wheel、sdist 或案例归档构建逻辑。它严格消费阶段 1（`scripts/build_example_archives.py` 与 `scripts/release_preflight.py`）生成的同一份待上传候选产物（或已安装候选包的干净 venv Python）。
- **与确定性门禁解耦**：`scripts/release_preflight.py` 保持纯确定性、无模型费用；真实模型并发闭环收口在本 Skill 内，由 `probe` 预探环境、`run` 并发执行并产出 `summary.json` / `receipt.md`。
- **绝不混淆未选与通过**：所有未勾选的内置场景在回执中必须显式记为 `SKIPPED`（`not selected`），禁止记为 `PASS`。

## 能力类别与抽样原则（不写死总数）

脚本在 `probe` 阶段动态读取 `corsi/application/catalog/catalog.yaml` 统计已注册案例分类（`catalog_summary`），同时以**单一能力类别（`category`）+ 客观宿主条件（`requires_*`）**描述全部 L6 场景（`categories`）。**抽样原则：每类默认按当前宿主自适应选 1 个可用代表，高风险或本次改动集中的类别按需多挑；未选或当前宿主无可用代表的场景一律显式记为 `SKIPPED`。**

| 类别标识 | 能力范围 | 默认代表与加选场景 |
| --- | --- | --- |
| `agent` | Agent 连通性、脚手架、Prompt/Skill 演进与 QA 推理 | 默认代表 `agent-init-gepa`；可按需加选 `agent-hello`、`agent-skillopt`、`agent-aime`、`agent-qa-local` |
| `workspace` | 通用代码工程（内置修改算子与外置自定义 SDK） | 默认代表 `workspace-quickstart`；可加选 `workspace-custom-sdk` |
| `coevolution` | Artifact × Harness 双域隔离与跨轮交接协同 | 默认代表 `workspace-coev` |
| `game` | 博弈引擎基线回放与群体演进 | 默认代表 `game-tank-baseline`（Node `>= 22.13`）；Linux Landlock 可加选 `game-group-evolve` |
| `runtime` | 非默认 Harness 与真实 OCI 容器镜像隔离 | 默认代表 `agent-liteagent-oci`（需 OCI CLI 与镜像）；Linux `x86_64` 可自适应切换或加选 `agent-jiuwenswarm` |
| `custom` | 即插自定义配方（任意实验案例或临时手写配方） | 通过可重复的 `--custom-recipe <path>` 动态挂载，无需改脚本 |

快捷选参规则（已移除旧档位别名）：

- **`--scenarios by-category`（默认）**：每个内置能力类别各取首个**当前宿主可用**的代表；若某类别在当前宿主没有任何可用场景，该类别自动记为 `SKIPPED`（附缺失宿主条件原因），不阻断整批。可与显式场景 ID 拼接，如 `--scenarios by-category,workspace-custom-sdk,agent-skillopt`（自动去重）。
- **`--scenarios category:<name>`**：展开指定类别下的全部内置场景，例如 `--scenarios category:game` 或 `--scenarios category:runtime`。
- **`--scenarios all` / 显式场景 ID**：全量展开或精确点名运行；显式点名的场景即使宿主不兼容也会进入执行队列并如实报错，不会被静默跳过。

## 内置场景矩阵（按能力类别）

演进类统一跑 **1–2 轮**（纯基线保持 0 轮）：

| 类别 | 场景 ID | 默认轮数 | 来源与演进形态 | 前置条件与“合理结果”判据 |
| --- | --- | --- | --- | --- |
| `agent` | `agent-init-gepa` | 2 轮 | `corsi init --template agent --preset gepa`（`searchqa/smoke`） | 仅需模型凭据；验证脚手架、Prompt 演进、`--resume` 与条件 `evaluate --from-run`，允许强模型 `perfect_minibatch` 短路，须有评测/计量记录且 `checkpoint list` 可读 |
| `agent` | `agent-hello` | 0（基线） | `example fetch hello_world` + `liteagent` | 仅需模型凭据；验证连通性、`doctor`、`plan`、`evaluate` 与报告，退出 0 且基线得分 `== 1.0` |
| `agent` | `agent-skillopt` | 2 轮 | `example fetch searchqa` + `skillopt` | 仅需模型凭据；验证 `skills/**` 独立演进（与 Prompt 正交），计划与报告完整、无越界写回且评测/计量非空 |
| `agent` | `agent-aime` | 1 轮 | `example fetch aime`（`aime/smoke` 4/2/4 题） | 需模型凭据 + 外网或 `--dataset-cache`；高难度推理压出错题改写 |
| `agent` | `agent-qa-local` | 1 轮 | 内置 `hotpotqa` 本地 JSONL（3 split 各 2 题） | 仅需模型凭据；验证本地适配器与 EM/F1 评分 |
| `workspace` | `workspace-quickstart` | 2 轮 | `example fetch workspace_quickstart` | 仅需模型凭据；纯 Python + 内置 `direct_llm_patch`，要求基线分 `< 1.0`、`versions > 1` 且末轮得分 `>=` 基线分 |
| `workspace` | `workspace-custom-sdk` | 2 轮 | `corsi init --template custom` | 仅需模型凭据；验证外置 Orchestrator/Operator SDK，要求基线分 `< 1.0`、`versions > 1` 且末轮得分 `>=` 基线分 |
| `coevolution` | `workspace-coev` | 2 外轮 | `example fetch artifact_harness_coevolution` | 仅需模型凭据；验证 `composite` 编排、双域隔离与跨轮 `handoff_policy`，要求 `versions > 1` 且 `correctness` 不倒退 |
| `game` | `game-tank-baseline` | 0（基线） | `example fetch tank_arena`（`baseline.yaml`） | 仅需本机 Node `>= 22.13`（免模型免容器）；验证评测与 `corsi.adapters.target.games.showcase` 回放 |
| `game` | `game-group-evolve` | 1 轮 | `example fetch tank_arena`（`artifact_group` + `group_lexicographic`） | 需 Linux `x86_64` + Landlock + OCI + `corsi-runtime-base:local` 宿主人工容器化触发 |
| `runtime` | `agent-liteagent-oci` | 0（基线） | `example fetch hello_world` + `corsi-liteagent:latest` | 需 `docker`/`podman`/`nerdctl` 与预构建镜像；容器内实跑 `liteagent-acp --help` 与 `plan`/`evaluate`，宿主机复读报告与 checkpoint |
| `runtime` | `agent-jiuwenswarm` | 0（基线） | `example fetch hello_world` + `jiuwenswarm` | 仅原生 Linux `x86_64` 且已准备 `jiuwenswarm` 环境可选 |

每批执行结束后，脚本自动追加两项全局底线核验：

- **零明文密钥扫描**：遍历 `<output-dir>/local_runs/` 与 `<output-dir>/logs/` 下全部 UTF-8 文件，确保真实 API Key（长度 `>= 8`）与可选哨兵密钥（`CORSI_SMOKE_SENTINEL_SECRET`）零明文出现。
- **`corsi-lab` 非空态抽检**：在候选 venv 内拉起 `corsi.lab.server.make_server(<output-dir>, port=0)`，核验 `GET /api/runs` 成功返回本批发现的真实运行记录（可用 `--skip-lab-check` 按需跳过）。

## 运行时灵活定制（免改代码）

- **GA 预设切换**：传 `--preset <gepa|ace|ahe|opro|rrsi|skillopt>` 可临时替换 Agent 场景预设。
- **轮数、并发与预算**：通过 `--max-attempts`、`--workers`（默认 `4`，模型限流可降为 `2`）、`--timeout`（默认 `420` 秒）、`--token-limit` 与 `--cost-limit` 灵活收放。
- **即插自定义配方**：可重复传入 `--custom-recipe <path/to/recipe.yaml>`，将仓内其他 Experimental 案例或临时手写配方纳入同一隔离并发队列与回执表。

## Skill 运行前交互选配清单

执行阶段 2 真实冒烟前，Agent 必须先运行 `probe` 探测环境，再向用户确认以下三项后再启动 `run`：

1. **本次勾选的场景与类别**：先依据 `probe` 返回的 `catalog_summary` 与 `categories`（含 `available_representative`）确认每类可用状态；默认推荐 `--scenarios by-category`，再按改动范围在特定类别加选或追加 `--custom-recipe`。
2. **并发度、轮数与预算上限**：确认 `--workers`、是否覆盖 `--max-attempts` / `--preset`、以及是否加设 `--token-limit` / `--cost-limit` 或 `--custom-recipe`。
3. **模型凭据来源**：确认使用当前环境变量还是指定 `--env-file <path>`（严禁在对话、日志或 YAML 中回显明文 API Key）。

## 典型命令示例

```sh
# 1. 环境预探（只读，输出脱敏 JSON）
uv run --no-sync python .agents/skills/corsi-release/scripts/real_smoke_helper.py probe \
  --dist-dir dist \
  --env-file /path/to/model.env

# 2. 默认按能力类别宿主自适应各取 1 个代表并发运行（可按需加选具体场景 ID）
uv run --no-sync python .agents/skills/corsi-release/scripts/real_smoke_helper.py run \
  --wheel dist/corsi-0.1.0-py3-none-any.whl \
  --examples-dir dist/examples \
  --scenarios by-category,workspace-custom-sdk,agent-skillopt \
  --workers 4 \
  --env-file /path/to/model.env \
  --output-dir /tmp/corsi-l6-smoke

# 3. 仅复测某两条链路并临时换预设 + 加跑自定义配方
uv run --no-sync python .agents/skills/corsi-release/scripts/real_smoke_helper.py run \
  --python /path/to/candidate-venv/bin/python \
  --examples-dir dist/examples \
  --scenarios agent-skillopt,workspace-coev \
  --preset ahe \
  --custom-recipe /path/to/custom/recipe.yaml \
  --workers 2
```

## 已知陷阱

- **`searchqa/smoke` 强模型满分短路**：强模型可能两轮均直接拿满分并触发 `perfect_minibatch` 跳过变异，属于合法终态；真正保证产出代码 diff 的核心检查由 `workspace-quickstart` 与 `workspace-custom-sdk` 兜底。
- **Workspace 占位模型配置**：官方案例 `recipe.yaml` 的 `worker.client.config` 默认含占位地址 `https://api.example.invalid/v1`；辅助脚本只在临时副本中写入 `api_base`、`model` 与 `api_key_env: CORSI_MODEL_API_KEY`，绝不把明文 Key 写入 YAML。
- **Agent `.env` 隔离位置**：临时 `.env` 只写入 `<scratch>/workspaces/<scenario>/`，严禁落入 `<output-dir>`，防止输出目录密钥扫描误报。
- **`tank_arena/baseline.yaml` 相对路径**：案例拉取到仓外后 `target.context: ../../corsi/...` 失效；辅助脚本自动将其改写为候选 venv 已安装 `corsi` 包内的 `adapters/benchmark/games/tank/context`。
