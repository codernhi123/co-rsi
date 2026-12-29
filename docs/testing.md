# CO-RSI 测试规范

开发、编写测试和检视变更时，依据同一项行为契约选择验证范围。用例、环境准备、命令和 CI 选测机制见[测试导航与运行](../tests/README.md)。

## 从行为契约确定目标

从需求、模块 Design 或 Spec 找到触发条件、直接消费者和预期结果。先说明哪种错误应让测试失败，再检查已有断言。例如，恢复应复用已提交的 Worker 结果，而重复派发也可能让 CLI 成功退出。要捕获这个错误，可从中断前的归档状态进入恢复，在派发边界观察调用次数和随后提交的记录。

## 选择验证边界与环境

在最早能可靠观察目标行为的入口验证，按断言所覆盖的职责划分三层验证：

- **`unit`（纯逻辑与高危不变量）**：聚焦安全/隔离（Scope、凭据与写保护）、持久化/CAS/恢复幂等、计量与预算硬上限、Schema/公开契约校验和纯算法确定性逻辑；可读取真实 YAML、写入临时文件或启动子进程（例如[内核在子进程崩溃后的恢复测试](../tests/unit_tests/kernel/test_durable_concurrency_recovery.py)），禁止新增用 `SimpleNamespace` 或大量 `monkeypatch` 镜像内部调用顺序、伪造外部服务的胶水单测。
- **`replay_e2e`（确定性离线集成与端到端）**：零外网、零 Docker、零 Node.js，通过真实装配与 `tests/support/replay/` 统一 HTTP/SSE 重放盒带覆盖多组件协作和协议边界；登记在选例清单 `replay_e2e` 组中的场景随 PR CI 运行。
- **`live_env`（真实环境与防漂移校验）**：承接依赖 Docker 镜像、Node.js 或真实模型后端的兼容验证，以及用于发现上游协议字段漂移的定时/手动重录校验。

`tests/system_tests/` 下的每条用例都必须显式标注且仅标注 `replay_e2e` 或 `live_env` 之一，由 [ST 标记契约测试](../tests/unit_tests/scripts/test_st_markers.py) 在收集期强制校验。

既有非不变量的伪集成与重 Mock 胶水单测可直接裁撤，无需等待 PR CI 补齐 1:1 替代，主链路交付由开发者本地提前验证与 Nightly `replay_e2e` 承接；参数化矩阵按代表性等价类与极端边界采样，避免跨字段/跨类别笛卡尔积重复展开。

测试文件同时受轻量静态规范门禁约束：Ruff 对 `tests/` 启用 `F821`/`F823`/`F811`/`F401`/`B`/`S110`/`S112`/`TRY203`/`PT012`，AST 规则（`scripts/agent_lint/test_rules.py`，由 `python_rules.py` 与 Stop hook 自动触发）检查循环驱动断言或异常捕获（`T.PRM.01`）、叠放 `@pytest.mark.parametrize` 或 `product()` 笛卡尔积（`T.PRM.02`）以及超过 20 条的参数表（`T.PRM.03`）。确需保留全量枚举或循环的少数契约测试可就近标注 `# test-lint: allow-loop`、`# test-lint: allow-cartesian` 或 `# test-lint: allow-large-table`（并附原因说明）。

Python UT 与 `replay_e2e` 必须能在没有 Node.js 的环境中运行。用例、fixture 和被测代码都不得直接或间接启动真实 Node.js，也不得以缺少 Node.js 为由跳过用例。验证 Python 如何构造请求、消费返回值或处理错误时，优先在网关或调用边界使用 `tests/support/replay/`。JavaScript 自身的行为由独立的 JavaScript 测试验证。

为每个 ST 先确定场景承诺，包括触发条件、负责交接的组件和消费者应观察到的结果。保留证明承诺所需的最小真实边界。若承诺是下一轮使用上一轮的决策，让上一轮通过正式路径生成状态，再从下一轮实际读取的输入或调用记录验证选用结果。可替换边界之外的模型或服务。

当消费者已经观察到预期结果，并且相关的持久化或资源回收已完成时，场景即可结束。恢复窗口、跨轮状态、盲测隔离和取消后的回收可能需要更长的场景，运行到能观察这些结果为止。

| 改动涉及的承诺 | 验证入口与观察点 |
| --- | --- |
| 算子策略或编排 | 用给定输入验证策略输出；要验证运行中的选择和准入，检查正式配方产生的阶段记录与裁决。 |
| Harness、Worker 或 Benchmark | 观察实际加载的候选、发给后端的请求或返回分数所关联的身份。模型或外部服务可用替身，保留断言依赖的装配与交接；真实后端兼容性需要相应环境的调用证据。 |
| CLI 或 RSI Lab 前端 | 参数拼写可从 CLI 解析入口验证；用户操作改变页面状态时，运行对应前端测试；涉及后端持久化时，继续检查消费者读取的记录。 |
| wheel、插件或子进程资源 | 涉及安装后可用性的承诺时，从仓外安装环境加载资源并调用受影响的入口。启动脚本改名时，从实际调用方启动一次。[安装说明](zh/how-to/setup/install.md) |

### 带启动脚本的官方案例

验证 README 承诺的启动方式时，从用户实际调用的脚本进入。冻结输入、选择配方、写出计划和失败状态等行为可以在临时目录中实测，仅在 CLI 或外部服务边界提供替身。记录替换了哪个环节。

验证跨组件交接时，优先用同一次运行的归档核对生产者与消费者。正式入口能通过已有配置表达测试条件时，复用该入口；需要固定某一角色的行为或构造故障时，可从能观察该交接的较小入口运行。测试专用控制放在测试代码中。增加完整运行前，核对已有模块测试和系统测试，写明新用例能单独发现的错误。

## 编写与组织测试代码

```text
tests/
├── unit_tests/<模块>/      模块纯逻辑与不变量（unit）
├── system_tests/<模块>/    正式装配下的离线重放 E2E（replay_e2e）与真实环境测试（live_env）
├── frontend/               CO-RSI 工作台前端测试（unit/ 行为与 ESM 单测，browser/ Playwright 冒烟；对应源码 corsi/lab/frontend/ 不进入 wheel/Docker）
├── plugins/rsi_lab/        WorkSwarm 插件适配层测试（unit/ host-bridge 与 native，rsi_lab_cli.cjs）
├── cassettes/<领域>/       脱敏后的 JSONL 确定性重放盒带
└── support/                稳定的跨模块辅助与统一重放代理（tests/support/replay/）
```

### 确定性 HTTP/SSE 重放规范

模型网关、Agent 运行时与外部 HTTP 服务的集成测试优先复用 [replay 模块](../tests/support/replay/__init__.py)（支持 Chat Completions、Responses、Messages 的 JSON 与 SSE 流式录制回放），不再为新用例手写局部假 HTTP 协议桩。需按演化请求动态改写答案或注入故障的模型桩（`liteagent_http`、`codex_provider`、`jev_hybrid`、`sse_provider`）统一构建于 `dynamic_replay_server` 与 `tests/support/replay/templates.py` 之上，使响应结构从 `tests/cassettes/` 盒带派生；协议一致性与禁止新增手写 LLM `BaseHTTPRequestHandler` 桩由 [replay 引擎单测](../tests/unit_tests/test_replay_engine.py) 与 [ST 标记契约测试](../tests/unit_tests/scripts/test_st_markers.py) 强制校验。

- **模式隔离**：本地默认 `CORSI_REPLAY_MODE=replay`；仅在本地接入真实/沙箱上游重录时使用 `record` 或 `rewrite`，CI 环境（`CI=true`）强制禁止非 `replay` 模式，盒带缺失或请求失配直接失败。
- **脱敏与密钥扫描**：重放引擎在落盘前剥离易变传输头并替换 `Authorization`、`x-api-key` 等凭据与令牌模式为 `<REDACTED>`；禁止提交未脱敏密钥或私网凭据，新增盒带须通过 `scripts/verify_cassettes.py --check`（结构、协议完整性与密钥脱敏作为硬门禁；超过 90 天默认输出维护者预警不阻塞 CI，需严格卡点时显式传入 `--fail-on-stale`）。
- **防漂移与重录**：Nightly/发版前通过 `scripts/verify_cassettes.py --live-probe <cassette>` 对真实上游做协议结构防漂移探测（`CI=true` 下默认禁用除非显式设置 `CORSI_ALLOW_LIVE_VERIFY=1`）；结构变更时使用 `--rerecord` 刷新 `tests/cassettes/` 盒带并在同一 PR 审查 diff，不在代码中旁路真实返回字段。

单文件辅助随用例定义，同模块共享 fixture 放就近的 `conftest.py`。普通调用和子进程共用的组件随所属测试模块维护，以完整模块名绑定受管组件。仓库资源通过 `tests.support.paths.PROJECT` 定位。

- 从消费者或最终状态断言结果。验证文件物化时重新读取落盘内容；构造非法输入时，核对它在预期边界因预期原因失败。预期应有独立依据，例如按契约独立编码快照身份，再与实现生成的哈希比较。
- 每个参数用例从独立或已还原的状态开始。异步测试等待可观察的就绪或结束信号；获取资源后安排清理，断言失败时也能回收，涉及子进程时等待其实际退出。
- 共用流程选代表场景贯通，各实现补自己的特殊行为。合并或删除用例前，逐个参数节点核对触发条件、原断言和承接节点，并先运行承接用例。由单模块负责的校验可交给 UT，要求 UT 在该模块的入口触发同一错误并检查相应结果。跨模块交接及其副作用仍由 ST 观察。移动用例或辅助组件时检查导入、fixture、YAML 模块名、子进程和发布资源复制路径，动态加载经实际入口验证。

## 按变更选测并核对 CI 覆盖

沿实际差异追踪直接消费者，选择断言合起来能覆盖受影响行为的最小用例集合。内部实现变化可从对应节点开始；接口、持久化格式或启动入口变化时，补测承担交接的消费者。生产端恢复逻辑变了，即使恢复 ST 文件没有改动，也要核对该场景是否已执行。[当前 CI 选择规则](../tests/README.md#按变更选测)

### PR UT、`ci_smoke` 与功能组

[UT 规则文件](../scripts/ut_selection.json)仅保存 UT 选例规则：其中 `base` 保存跨层全局不变量的单个 pytest 用例节点（须为 `test_file.py::test_name` 形式，禁止登记整文件或目录，且不得与 `groups.*.tests` 重叠）。纳入 ST PR CI 门禁的纯离线确定性 `replay_e2e` 核心冒烟集中在 [ST 选例规则](../scripts/st_selection.json) 的 `ci_smoke` 字段（要求零 Docker、零 Node.js、零外网）。两类清单登记参数化函数时均覆盖其所有参数实例，测试须能在标准离线 CI 环境独立运行。

`groups` 按可验证的功能命名。`sources` 登记静态导入难以覆盖的输入，例如正式 YAML、注册短名所在文件或子进程入口。`tests` 登记能直接观察该功能的 UT 文件、目录或单个 pytest 用例节点（如 `test_file.py::test_name`）。目录条目以 `/` 结尾，文件按完整路径匹配。同一变更可命中多个组，修改组内 UT 也会带上整组。移动目标、替换资源或增加动态消费者时，同一 PR 更新关联。用 `--check-rules` 校验路径与 pytest 收集，给每个试点保留一个代表性选例回归，并用可成功装配但绑定错误的实现验证目标断言。

部分关联与自动选例重叠时，保留组内独有的关联。如果对每个来源文件和组内每个 UT，自动分析均能选中整组目标，则删除该组。按去重的“来源文件 → UT 文件”计算重叠比例。单组达到 60% 时复核该组，全表达到 20% 时复核全表。核对自动关联之外的关键动态绑定及其断言，保留必要范围，收窄其余关联。完整的 `--check-rules` 报告复核提示并拒绝完全冗余的组；Agent 在 Stop 时对已变更的选例清单做轻量检查，验证规则结构与路径。

### 按变更选测与全量回退

每个产品文件（含 `corsi/`、`plugins/` 与 `scripts/`）都命中自动关联或功能组时，UT CI 仅运行 `base` 与命中 UT 的去重合集；其中自动 `two-hop` 导入仅在同子系统（或 `tests/support/`）且中间模块直接 UT 扇出 `<= 15` 个文件时展开（高扇出枢纽自身变更仍会命中其全部 1-hop 直接 UT）。缺少关联的路径输出告警并单独记录，继续执行已选范围；`pyproject.toml` 等全局测试配置或选例器变更时执行全量 UT。规则无效时直接报告错误。PR CI 中的 UT 任务跑选中 UT，ST 任务通过 `scripts/select_st.py --ci-run` 校验盒带与 PR ST 报告并执行 `ci_smoke` 冒烟；开发者在本地运行其余未入 `ci_smoke` 的 ST 或 `live_env` 交接用例。

优先回放有真实失败记录的历史 PR。固定比较基线、受测提交、运行环境和 worker 配置，对照候选与全量的失败节点、跳过项、pytest 耗时及含选例开销的总耗时。全绿的对照用于计时，历史失败或受控负向验证用于核对漏选。审阅规则更新频率和每个功能组额外带出的 UT；漏选时查明具体依赖，再修复分析、补组或继续保留全量。

### PR 局部 ST 映射与报告

由于 ST PR CI 仅运行极简 `ci_smoke`（`replay_e2e` 核心冒烟），其余受影响模块的 ST 由开发者本地运行并贴入 PR 模板的「Associated ST Report」栏复核。[ST 选例规则](../scripts/st_selection.json) 按最长前缀精确度将产品模块映射到 1–2 个代表性 ST，并以 `ci_smoke` 声明 ST CI 门禁运行的冒烟集；[ST 选例与校验脚本](../scripts/select_st.py) 以纯 Markdown 输出 `ST Commit` 与 4 列结果表（通过数 `N passed` 或带原因的 `skipped`），通过比较 PR 最新 `HEAD` SHA 防止改代码后沿用旧报告。可用 `--plan` 预览、用 `--run-local`（需要说明环境缺口时加 `--skip-live-reason`；`replay_e2e` 默认通过 `pytest -n` 用例级并发执行，且干净工作区默认复用按工作树隔离的 Git 内容指纹缓存 `.cache/validation/st_cache.json`，改到底座或测试基建自动失效，需强刷时加 `--no-cache`）生成表格、用 `--verify-body` 本地校验正文（`gitcode.py pr preview` / `publish` 也会自动触发本地校验），检视 PR 时用 `--check-pr --repo owner/repo --pr <number>` 对接 GitCode API 复查，CI ST 任务通过 `--ci-run` 串联规则/盒带校验、PR 报告核验与 `ci_smoke` 执行。

## 解释结果与重验范围

交付时写清受测版本或工作区差异、实际入口、命令和观察结果。说明影响结论的环境条件，例如源码或仓外安装、模型替身或真实后端。区分通过、失败、跳过和因环境受限而未运行的范围。

引用旧结果前，核对该断言依赖的实现、输入、装配和环境。前提变化时重验受影响的路径；定向用例通过只支持其覆盖的行为，已有的跨边界失败仍需在相应入口复验。
