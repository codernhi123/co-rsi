# 测试导航与运行

模块测试跟随源码职责，跨模块测试跟随最终验证的运行场景。目录用来找维护对象，文件名用来找具体行为。

确定本次改动应运行哪些用例，见[全仓测试规范](../docs/testing.md)。

## 按模块查找

| 维护对象 | 测试入口 |
| --- | --- |
| 公共接口和输出校验 | [contracts/](unit_tests/contracts) |
| Recipe、注册、候选与执行器 | [kernel/](unit_tests/kernel) |
| 编排运行时的调用、状态与证据 | [orchestration/](unit_tests/orchestration) |
| 快照、Scope、计量、归档、日志与沙箱 | [substrate/](unit_tests/substrate) |
| 数据准备与评分 | [corsi/adapters/benchmark/](unit_tests/adapters/benchmark) |
| 候选执行 | [corsi/adapters/target/](unit_tests/adapters/target) |
| Worker 派发、回收与工作区写回 | [corsi/adapters/worker/](unit_tests/adapters/worker) |
| 统一 ACP 传输、运行时、进程监督和共享选项 | [harness/transport/](unit_tests/harness/transport)、[harness/runtime/](unit_tests/harness/runtime)、[adapters/process/](unit_tests/adapters/process) 和 [corsi/adapters/shared/](unit_tests/adapters/shared) |
| Harness 的种子、runner、profile 和资源 | [harness/](unit_tests/harness)，具体用例见 [Harness 专项验证](#harness-专项验证) |
| 算子与编排器策略 | [orchestration/common/](unit_tests/orchestration/common) 按阶段和通用编排查找，[corsi/algorithm/](unit_tests/algorithm) 按算法查找 |
| 运行准备、预检与归档读取 | [run/](unit_tests/run)、[doctor/](unit_tests/doctor) 和 [reports/](unit_tests/reports) |
| 官方配方、研究对照与 RSI Lab | [examples/](unit_tests/examples)、[experiments/](unit_tests/experiments) 和 [plugins/rsi_lab/](unit_tests/plugins/rsi_lab) |
| 测试支持与重放 | [跨模块替身](support)、[HTTP/SSE 重放引擎](support/replay)、[重放盒带](cassettes)、[测试材料](fixtures)、[公共 fixture](conftest.py)（配置校验、主机自检、直接评估） |

## 按场景查找

| 验证场景 | 测试入口 |
| --- | --- |
| 算法闭环、候选提交、准入和预算终止 | [各算法](system_tests/algorithm)及[通用编排](system_tests/orchestration/common/orchestrators) |
| JEV 训练、候选准入与中断恢复 | [离线模型闭环 ST](system_tests/algorithm/model_harness_rsi/test_model_rsi_closed_loop.py) 使用本地生成的小模型权重；单 GPU 4B 子集验证见[4B 子集验收](acceptance/jev_4b_smoke/README.md)。 |
| LiteAgent 接入候选 JEV 及联合案例运行 | G0–G4 消融见[联合消融验收](acceptance/hybrid_coevolution/README.md)（旧 `HybridJevAgentTarget` 装配 ST 已随 legacy Broker 退役）。 |
| Paper 配方单轮端到端执行 | [Paper ST](system_tests/examples/paper_refinement) |
| CANNBench brief 的产物交接、正式报告校验与恢复 | [CANNBench brief ST](system_tests/examples/cannbench/test_cannbench_scenario.py) 使用受管进程及本地命令替身，无需 Node.js 或 NPU。 |
| 六方向 Tetris | [启动脚本 UT](unit_tests/examples/tetris_group/test_run.py) 核对配方冻结、CLI 参数与导出状态。[群体运行 ST](system_tests/examples/tetris/test_group_round.py) 核对训练导出、练习、正式评估和最终策略的身份。ST 使用带 Node.js 和 CPU PyTorch 的 Linux 容器，由 root 启动受管 Worker，模型调用使用替身。 |
| 游戏规则、隔离和评估回放 | [通用接口](system_tests/examples/games)、[Tank](unit_tests/examples/tank_arena)、[狼人杀](unit_tests/examples/werewolf_arena) |
| 中断、续跑、结果复用和计量恢复 | [内核恢复](system_tests/kernel/recovery)、[检查点](system_tests/checkpoint)、[热更新](system_tests/run/hotfix) |
| 受管执行、并发和日志传播 | [内核](system_tests/kernel)、[编排运行时模块验证](unit_tests/orchestration)、[底座](system_tests/substrate)。真实子进程用例可能需要 POSIX、回环通信和进程查询权限。 |
| Recipe、注册组件及声明的资源 | [Recipe ST](system_tests/kernel/recipe) |
| 命令入口与产物 | [CLI ST](system_tests/cli) |
| 实验配置到基线、演进或冻结评估 | [实验 ST](system_tests/run/experiments) |
| Harness 的实际装配与调用 | [各后端](system_tests/harness)、[Target](system_tests/adapters/target/harness)、[Worker](system_tests/adapters/worker) |
| Causal LM 轨迹、verl 训练交接和权重加载 | [训练桥接 ST](system_tests/adapters/trainer/test_causal_verl_bridge.py)、[专项验收](acceptance/causal_verl_smoke/README.md) |
| 容器、代理和 Broker 的交互 | [沙箱 ST](system_tests/substrate/sandbox)、[连续会话 ST](system_tests/adapters/worker/continuous_session) |
| 通过插件发起运行和导出 | [RSI Lab ST](system_tests/plugins/rsi_lab)，工作台前端用 `node --test tests/frontend/unit/rsi_lab_frontend.cjs tests/frontend/unit/*.test.mjs` 与 `npm run test:browser`，插件适配层用 `node --test tests/plugins/rsi_lab/unit/*.test.mjs tests/plugins/rsi_lab/rsi_lab_cli.cjs`。 |
| Meta Agent 提交修订并观察效果 | [监视器 ST](system_tests/run/test_meta_agent_end_to_end.py)。使用真实模型和 SearchQA 数据时，按[专项验收说明](acceptance/meta_agent_searchqa/README.md)单独运行。 |

### Harness 专项验证

从公开注册入口选择候选，通过后端请求、工具回执或任务产物检查资源是否实际生效。 复现后端结果时，记录候选版本、使用的镜像和模型来源。

| 改动 | 入口 | 可观测断言 |
| --- | --- | --- |
| 注册、资源清单、种子 | [run/test_harness_selection.py](unit_tests/run/test_harness_selection.py)、[harness/](unit_tests/harness) | 正式注册名能准备种子和冻结声明，固定版与源码版选择各自的类别，跨类别路径在准备时被拒绝，支持的 Target 和 Worker 矩阵与声明相符。 |
| 框架派发、任务包、结果、清理 | [harness/transport/](unit_tests/harness/transport)、[harness/runtime/](unit_tests/harness/runtime)、[adapters/process/](unit_tests/adapters/process)、[ACP 演进装配](unit_tests/adapters/test_acp_evolution_wiring.py) | 用一个替身覆盖统一 ACP 传输路径。核对入口交给后端的题目、候选文件、截止时间及返回的答案和用量。取消后核对进程、容器和网络的回收结果。 |
| 后端启动与资源装配 | [harness/](unit_tests/harness)、[沙箱 ST](system_tests/substrate/sandbox) | 用公开注册入口执行默认种子，再执行修改后快照。固定题目和模型替身，用不同标记确认实际加载的快照。分别观察 system prompt、Skill 正文或工具结果、插件注册和实际调用、配置开关的效果。 |
| 源码构建与发布 | [harness/test_node_source_publication.py](unit_tests/harness/test_node_source_publication.py)、[harness/codex/test_source_target.py](unit_tests/harness/codex/test_source_target.py)、[harness/jiuwenswarm/test_source_target.py](unit_tests/harness/jiuwenswarm/test_source_target.py) | 同一输入复用产物，源码变化改变产物身份，损坏或缺失回执失败。原生执行从同一候选读取源码和外围资源，用独立标记核对实际请求。共享 Node 发布机制在公共用例验证，各后端验证自己的编译产物、加载和运行。 |
| Codex Rust 构建容器 | [Rust builder ST](system_tests/harness/codex/test_rust_builder.py) | 设置 `CORSI_CODEX_RUST_TEST_IMAGE` 为本地 Rust builder 镜像并提供 Docker 访问。验证冷构建、增量缓存和取消后容器回收。 |
| 工具服务与模型出口 | [LiteAgent 进程用例](unit_tests/harness/liteagent/test_builtin_liteagent.py)、[模型出口审计](unit_tests/substrate/sandbox/test_model_gateway_prompt_audit.py) | 从实际运行进程触发工具，确认服务替身收到调用、工具失败进入轨迹，模型调用数和计量不包含工具 HTTP 请求。取消用例检查隔离进程退出及保留的事件。 |
| Worker、会话与文件写回 | [corsi/adapters/worker/](unit_tests/adapters/worker)、[沙箱 ST](system_tests/substrate/sandbox) | 从公开 Worker 入口验证 ask/edit、写回范围、计量及取消。多轮用例检查同一原生线程的历史、隔离和关闭后的行为。 |
| OPRO | [搜索与最终评估](system_tests/algorithm/opro/test_opro_search.py) · [轮中恢复](system_tests/algorithm/opro/test_opro_recovery.py) | 固定 Train、完整文本去重、历史顺序、最早最优和计量复用。 |
| Scope 资源校验 | [Filter 派发](unit_tests/orchestration/common/operators/filter/test_resource_filter_dispatch.py)、[Codex 装配](unit_tests/run/test_codex_filter_binding.py)、[LiteAgent 引用](unit_tests/harness/liteagent/test_scoped_prompt_references.py) | 直接 Recipe 与实验装配都按所选 Target 派发专属规则。Scope 可见文件与启动完整性各自验证。 |
| 狼人杀会话 | [游戏会话用例](unit_tests/examples/werewolf_arena/test_liteagent_conversation.py) | 从游戏会话进入，核对玩家历史接续、跨玩家隔离、回执落盘、关闭和取消后的派发行为。 |
| 子进程启动 | [Codex runner](unit_tests/harness/codex)、[JiuwenSwarm Target](unit_tests/harness/jiuwenswarm)、[连续会话 Worker](unit_tests/adapters/worker/continuous_session/test_continuous_session_jiuwenswarm.py) | 从实际调用方启动脚本。Codex 核对隔离参数、标准输入输出、退出状态和所选二进制。JiuwenSwarm 核对部署路径、运行与查询操作。 |
| 容器入口与角色交接 | [沙箱 Agent Target](unit_tests/adapters/target/test_sandbox_agent.py)、[ACP 演进装配](unit_tests/adapters/test_acp_evolution_wiring.py) | 核对 Target、Worker ask/edit 的工作区、工具权限、拒绝回执及源码产物，以及 `mcp_relay` 零 `corsi` 容器执行隔离。 |
| 冻结身份与恢复 | [JiuwenSwarm 源码 Target](unit_tests/harness/jiuwenswarm/test_source_target.py) | 旧记录按原路径和摘要恢复同一产物键，新准备登记 `runtime/run_agent.py`。镜像身份不匹配时在调用模型前失败。 |

## 按变更选测

查看 PR 的差异和测试报告，可按下表判断哪些 Python 用例已纳入验证。

| PR 差异 | CI 选择的范围 |
| --- | --- |
| 只改文档，例如 `docs/testing.md` | 运行基础清单和文档 UT，生成 pytest 报告。 |
| 只改仓库级 `.agents/skills/` | 运行基础清单。技能自带的脚本和用例按改动单独验证。 |
| 修改生产代码、运行时交付的技能或产品测试辅助代码 | 逐文件选例，运行 `base`、关联 UT 与 `replay_e2e`；缺少关联的路径记入日志。 |
| 修改已登记 `replay_e2e` 的 ST 文件 | 在 PR CI 中直接执行 `base` 与受影响的 `replay_e2e` 集合。 |
| 新增、修改或重命名未入 `replay_e2e` 的 ST 文件 | 仅改普通 ST 时 CI 运行 `base`；同时改产品代码时按产品差异选 `unit` 与 `replay_e2e`。本地运行变更后的 ST。 |

CI 仅根据 PR 提交差异选择测试。计划中的 `changed_st` 记录受测提交中仍存在的变更 ST 文件。修改规则清单时验证新旧基础集、变更组中仍存在的目标和选例器自身。旧规则格式无效时，记录原因并按当前规则选测。普通 UT 删除或改名按受影响组和仍存在的测试选测；局部 conftest.py 选择其目录下的 UT。重命名涉及新旧两个路径。仓库级技能目录之外的 Git 文件类型变化会触发 UT。差异为空或无法确认受测提交时，检查报错。

pytest 的失败或收集错误导致 CI 失败。因环境条件跳过的用例在报告中标为 skipped，允许 CI 通过。可在本地用相同的双 worker 配置运行 UT，并在命令末尾追加相关 ST 文件：

```bash
uv run --all-extras pytest -n 2 --dist=worksteal tests/unit_tests/
uv run --all-extras pytest -m replay_e2e tests/system_tests/
```

### 运行、校验与重录 `replay_e2e`

`CORSI_REPLAY_MODE` 默认为 `replay`（strict 离线模式，CI 禁止其他模式）。[ST 选例规则](../scripts/st_selection.json) 中的 `ci_smoke` 仅登记极简 PR CI 核心冒烟（网关重放、CLI 恢复与 `doctor`），由 ST CI 任务通过 `select_st.py --ci-run` 执行；完整离线重放集可在本地或 Nightly 通过 `pytest -m replay_e2e tests/system_tests/` 执行；日常 PR 通过 `verify_cassettes.py --check` 离线校验盒带结构与脱敏，Nightly 或手动联调可对接真实上游执行防漂移探测或批量重录：

```bash
uv run python scripts/verify_cassettes.py --check
CORSI_REPLAY_MODE=rewrite uv run pytest tests/system_tests/substrate/sandbox/test_gateway_replay_e2e.py
uv run python scripts/verify_cassettes.py --live-probe tests/cassettes/gateways/chat_tool_roundtrip.jsonl --upstream-url "$OPENAI_BASE_URL"
uv run python scripts/verify_cassettes.py --rerecord tests/cassettes/gateways/chat_tool_roundtrip.jsonl --upstream-url "$OPENAI_BASE_URL"
uv run pytest tests/unit_tests/test_replay_engine.py tests/unit_tests/scripts/test_verify_cassettes.py
```

### 预览与执行 PR UT

在仓库根目录运行。工作区模式读取相对 `HEAD` 的已暂存、未暂存和未忽略的新文件。指定 `--base` 和 `--head` 时，`--preview` 只比较两个提交，`--run` 要求当前 HEAD 等于受测提交，并把工作区变动一起纳入选例。

```bash
make test
make test-pr
make test-st
uv run --all-extras python scripts/select_ut.py --preview
uv run --all-extras python scripts/select_ut.py --run
uv run --all-extras python scripts/select_ut.py --preview --base "$PR_BASE_SHA" --head "$PR_TESTED_SHA"
uv run --all-extras python scripts/select_ut.py --check-rules
```

`make test` 仅针对本地未提交变更（相对 `HEAD`）运行关联 UT，无本地变更时直接返回 0；`make test-pr` 与 `make test-st` 均从 `merge-base(PR_BASE, HEAD)` 开始覆盖整条分支提交与工作区变更（`PR_BASE` 默认 `upstream/develop`，参数透传统一用 `ARGS=...`）。`Candidate UT` 列出合并后的候选，前面的明细保留逐文件入选理由。`Execution targets` 是实际门禁范围。触发全量 UT 时，日志列出文件和回退原因。`Local ST` 列出本地需运行的变更 ST。CI 执行 UT，本地 `--run` 同时执行选中的 UT 和变更 ST；本地 `--run` 默认使用 `-q` 与 `min(8, cpu_count)` 个 xdist worker（并隐藏逐条选例理由），支持 `--jobs`、`-v`/`--verbose` 与 `-- <pytest_options>`，而 `--ci-run` 保持 CI 固定的 `-v -n 2 --dist=worksteal`。工作区规则校验会在规则或已登记目标受影响时定向收集。历史预览读取指定提交的文件和规则。回放早于选例器上线的 PR 时，在提交模式追加 `--replay`，用当前规则分析旧提交的文件。要验证登记的测试文件能否收集到用例，在历史检出目录放入用于回放的入口和规则，再运行 `--check-rules`。

仓库中的规则组为正式配方、注册加载、随包资源及子进程入口补充候选依据。普通 Python 依赖由选例器按镜像路径和导入关系分析。具体适配器位于 `adapters/`，公共绑定与派发位于 `corsi/adapters/`，两者对应的 UT 均位于 `tests/unit_tests/adapters/`。迁移实现时，按实际加载路径更新动态规则。镜像构建、前端交互及真实后端行为仍按各自的验证入口检查。基础用例节点和功能组以[选例规则](../scripts/ut_selection.json)为准。

受影响 ST 的补验依据见[全仓测试规范](../docs/testing.md#按变更选测并核对-ci-覆盖)。CI 的非重叠 Ruff 门禁由 [Ruff CI 脚本](../scripts/cicd/check_ruff.py) 执行（测试检查 `F821,F823,F811,F401,B,S110,S112,TRY203,PT012`、生产检查 `F821,F823,TID251`，仅在存在违例时生成 `.md` 报告）；测试 AST 规则（`T.PRM.01`/`T.PRM.02`/`T.PRM.03`）随 `scripts/agent_lint/python_rules.py` 与 Stop hook 自动检查。RSI Lab 的 JavaScript 命令见[按场景查找](#按场景查找)。

### 生成与校验 PR ST 报告

除 PR CI 冒烟已覆盖的 `replay_e2e` 用例外，提交 PR 前按 [ST 选例规则](../scripts/st_selection.json) 运行受影响模块的本地 ST 并把 4 列报告表格附入 PR 模板的「Associated ST Report」栏；`gitcode.py pr preview` / `publish` 会自动校验本地提交的报告覆盖与 `ST Commit` 一致性：

```bash
uv run python scripts/select_st.py --plan --base "$PR_BASE_SHA" --head HEAD
uv run python scripts/select_st.py --run-local --base "$PR_BASE_SHA" --head HEAD
uv run python scripts/select_st.py --run-local --no-cache --base "$PR_BASE_SHA" --head HEAD
uv run python scripts/select_st.py --verify-body pr_body.md --base "$PR_BASE_SHA" --head HEAD
uv run python scripts/select_st.py --check-pr --repo openJiuwen/co-rsi --pr "$PR_NUMBER"
uv run python scripts/select_st.py --check-rules
```

### 统一 ACP 精简架构检查（`scripts/agent_lint/check.py`）

执行 `python scripts/agent_lint/check.py`（或 `--arch-only`）时自动运行以下 6 项防回归检查：

| 检查码 | 函数 | 约束 |
| --- | --- | --- |
| `ACP_NO_VENDOR_SDK_IMPORT` | `vendor_sdk_import_diagnostics` | 禁止导入或声明已退役的厂商 SDK（`openai_codex`、`claude_agent_sdk`、`deepseek_harness_sdk`、`codex_cli_bin`） |
| `CONTAINER_NO_FRAMEWORK_BASE` | `container_no_framework_base_diagnostics` | 约束 `containers/` 仅含框架级 `*.Dockerfile` 与 `README.md`、禁止 `FROM framework`、禁止 `corsi/` 内放置 `Dockerfile` 并防止 wheel `force-include` 混入容器目录 |
| `ZERO_CORSI_IN_CONTAINER` | `zero_corsi_in_container_diagnostics` | 禁止 `bridges/` 与 `STANDALONE_FIFO_RELAY_SCRIPT` 导入 `corsi`，保证容器侧零框架依赖 |
| `ACP_UNIFIED_HARNESS_CONTRACT` | `acp_unified_harness_contract_diagnostics` | 强制 `HARNESSES` 仅使用 `acp`/`command` 传输、禁用退役 Broker kwargs，并要求 `build_acp_spawn_spec` 无条件绑定 `env['HOME']` |
| `RETIRED_BROKER_PATHS` | `retired_directory_diagnostics` | 禁止已退役的旧 Broker / `adapters/target/harness/` / `transport/sdk.py` 等路径回归 |
| `ZERO_IMAGE_DEFAULT_RECIPE` | `zero_image_default_recipe_diagnostics` | 禁止 Recipe 解析器与示例 YAML 引用已退役胖镜像别名（`corsi-codex`、`corsi-claude`、`corsi-dsh`、`corsi-pi`、`corsi-jiuwenswarm`、`corsi-corsi`） |

## 常用验证命令

| 改动 | 验证入口 | 关键断言 |
| --- | --- | --- |
| 算法与编排 | `uv run pytest tests/system_tests/orchestration/common/orchestrators/test_basic_operator_pipeline.py tests/unit_tests/orchestration/common/operators/rollout/test_epoch_training.py tests/system_tests/kernel/recovery/test_epoch_training.py` | 相同输入产生预期阶段结果，正式配方的归档记录所选实现和裁决。 |
| Harness 与 Benchmark | `uv run pytest tests/unit_tests/run/test_harness_selection.py tests/unit_tests/run/test_benchmark_binding.py tests/unit_tests/adapters/worker/continuous_session/ tests/unit_tests/orchestration/common/operators/optimize/test_agentic_worker_session.py` | 核对 Harness 选择、Benchmark 配置绑定和 Worker 连续会话行为。验证评分时，从[各 Benchmark 的测试](unit_tests/adapters/benchmark)选择直接调用评分入口并断言分数的用例。 |
| CLI、插件与恢复 | `uv run pytest tests/system_tests/cli/test_cli.py::test_prepare_resumes_before_recipe_identity_is_published tests/unit_tests/plugins/rsi_lab/test_rsi_lab.py`。JavaScript 验证见[按场景查找](#按场景查找)。 | 用户入口选择预期配置。身份写入前中断时可用原 Recipe 继续准备，已提交步骤沿用原调用记录。 |

## 直接运行测试

在仓库根目录运行。首次使用时，按[从源码安装](../docs/zh/how-to/setup/install.md#从源码安装)准备开发环境。运行原生后端或容器用例前，先核对对应的[环境要求](../docs/zh/reference/supported-components.md)。

从上表找到目标用例后，用 pytest 的节点名运行它。

```bash
uv run pytest -q tests/unit_tests/harness/codex/test_codex_harness.py::test_pinned_resources_match_inventory
```

要运行整个文件或目录，将命令末尾的节点名换成对应路径。传入 `tests` 会运行全部 Python 测试。追加 `-m unit` 只运行所选范围中显式标记为 `unit` 的用例。

记录运行命令、结果和耗时。若有计划内用例未运行，注明原因。

## 游戏专项验证

| 改动范围 | 定向入口 |
| --- | --- |
| 描述、执行限制与发布条件 | `tests/unit_tests/adapters/target/games/test_game_contract.py` |
| 游戏预设与选中回放 | `tests/unit_tests/examples/games/test_game_presets.py`、`tests/unit_tests/plugins/rsi_lab/test_game_replay.py` |
| 练习执行、评分与回放发布 | `tests/system_tests/examples/games/test_game_interface.py` |
| 用量解析 | `tests/unit_tests/adapters/target/games/test_usage.py` |
| 最终 Test 收尾 | `tests/unit_tests/run/test_game_finish.py` |
| 四种游戏模板与展示汇总 | `tests/unit_tests/plugins/rsi_lab/test_game_catalog.py` |
| 插件与工作台前端交互 | `node --test tests/frontend/unit/rsi_lab_frontend.cjs`（完整前端与冒烟入口见[按场景查找](#按场景查找)） |
| 游戏规则改变 | 对应游戏的规则测试 |
