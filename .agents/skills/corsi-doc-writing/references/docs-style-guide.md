# 开发者文档风格与治理规范（`docs/`）

本规范定义面向用户与开发者的 `docs/` 四层正交文档标准，适用于仓库内纯 Markdown 渲染（不依赖外部文档站构建工具）。内部架构设计与契约归档仍放在 `.agents/agent-docs/`，遵守 [模块文档生命周期](lifecycle.md)。

```text
信息架构与象限判据 ──▶ Diátaxis（四象限边界、反混写、Explanation 深度与 How-to 四门禁）
措辞、语气与步骤写作 ──▶ Google Developer Style Guide + Microsoft Writing Style Guide
Python 公开 API 规范 ──▶ Google Style Docstrings + openJiuwen/agent-core 实体结构（纯 Markdown）
仓库治理与自动校验   ──▶ openJiuwen/community 治理清单（目录、双语对称、相对链接与 CI）
```

## 1 信息架构与象限判据（Diátaxis）

| 象限 | 读者意图 | 核心要求与禁用项 | 命名规则 |
| --- | --- | --- | --- |
| `tutorial/` | **学习**（首次上手） | 单一主路径、可重复、安全闭环；不展开分支选项或内部实现细节 | `NN-<kebab-case>.md`（如 `01-first-evolution.md`） |
| `how-to/` | **完成任务**（解决具体问题） | 必须通过下文“四条建档门禁”与“3 工作流目录 + 根级扩展入口”；假设读者具备基础概念 | 3 子目录（`setup/`、`configure/`、`operations/`）+ 去叠词 `kebab-case`（禁数字前缀）；`configure/` 用纯对象名词（禁 `configure-` 前缀），其余目录用动宾短语；`develop-corsi.md` 暂留根层 |
| `reference/` | **查证信息**（CLI、配置、API） | 客观、完整、结构化；API 文档只收 Public API，不倾倒内部辅助函数 | `<kebab-case>.md`（禁止数字前缀） |
| `explanation/` | **理解原理**（设计取舍与边界） | 回答“为什么这样设计、放弃了什么替代方案、哪些边界会打破直觉”；禁止复读 `architecture.md` 概览表 | `<kebab-case>.md`（禁止数字前缀） |

### `how-to/` 四条建档门禁

新增或拆分独立 `how-to/` 页面前，必须同时满足以下 4 条判据，否则并入相邻指南、`reference/` 或 `examples/<case>/README.md`：

1. **独立且高频的用户目标**：标题可直接表述为“如何完成 X”，对应真实生产或开发任务。
2. **独立的前置条件或决策取舍**：涉及特定环境、凭据、外部服务，或在两种以上路径间做取舍；仅改动 1–2 个 YAML 字段时留在 `reference/experiment-config.md`。
3. **多步闭环与可核验结果**：包含跨文件或跨命令的连续步骤、明确的成功判据以及该任务特有的排错项。
4. **跨案例通用性**：仅服务单个内置案例或内部研发测试的内容，放在 `examples/<case>/README.md` 或 `.agents/agent-docs/`；单一算法参数收口到 `reference/orchestrator-catalog.md`，不再为每个算法或 Benchmark 单独建档。

### `how-to/` 3 工作流子目录与根级扩展入口

`docs/{zh,en}/how-to/` 使用 3 个高频工作流子目录，单文件 `develop-corsi.md` 暂留根层（待扩展指南达 2–3 篇以上再拆 `extending/`）；`NN-` 数字编号严格限定在 `tutorial/` 内，`how-to/` 目录名与文件名均禁止编号：

1. **环境、入口与数据准备（`setup/`）**：`install.md`（含离线环境）、`run-in-browser.md`、`prepare-dataset.md`
2. **实验与基础设施配置（`configure/`，纯对象名词、禁 `configure-` 前缀）**：`judge.md`、`liteagent.md`、`sandbox.md`、`scheduling-and-budget.md`、`search-strategies.md`、`model-rsi.md`
3. **运行控制、迁移与观测（`operations/`）**：`manage-runs.md`、`transfer-candidates.md`、`branch-from-checkpoint.md`、`hotfix-config.md`、`monitor-with-meta-agent.md`
4. **二次开发与扩展（根层白名单）**：`develop-corsi.md`（单文件完整覆盖算法、Benchmark、Harness 与高级编排契约）

## 2 措辞、语气与排版（Google / Microsoft Style）

| 维度 | 规范要求 |
| --- | --- |
| 语气与语态 | 使用主动语态、现在时与直接祈使句；面向读者的操作直接说明动作，不写空泛铺垫 |
| 先条件后动作 | 存在前置条件或适用分支时先写条件，再写操作（如“如需复用历史结果，执行 `corsi run --resume`”） |
| 禁用词 | 禁止“简单地 / 只需 / 显然 / 很容易 / 请注意 / 值得注意的是”等填充或居高临下措辞（英文对应 `simply` / `just` / `easy` / `obviously` / `please note`） |
| 标题词性 | Tutorial 写里程碑；How-to 写动宾短语；Reference 写名词或符号名；Explanation 写核心论点或问题 |
| 标题层级 | 仅使用 `#`、`##`、`###` 三级标题，禁止 `####`；标题结尾不加标点；不再设置机械的“每页 20 标题”上限 |
| 表格与脱敏 | 表格空值填 `－`；表内使用“支持 / 不支持”等文字，禁用 `✓` / `✗`；示例域名使用 `www.example.com`，IP 使用 RFC1918 私网地址 |
| 视觉图表与 SVG | 面向开发者的 `docs/`（尤其是 `explanation/` 与复杂 `how-to/`）优先绘制双语 SVG 图（`docs/{zh,en}/images/architecture/<topic>.svg`），对齐既有旗舰图（`architecture-overview.svg` / `substrate-isolation-recovery.svg`）语言：`1080px` 纯白底 `#FFFFFF`、左上蓝竖条 `#2867D6`、标题 + 一行“左/中/右阅读导引”副标题、浅蓝/浅绿/浅灰分区与正交路由箭头；图内只写面向开发者的直白职责与流向，**严禁堆砌内部异常类名或字段清单**；交付前必须用浏览器渲染 PNG 目视核验无重叠与溢出，并保持中英文文件名对称与合法 XML |

## 3 纯 Markdown Python 公开 API 规范

参考 `openJiuwen/agent-core` 实体文档结构与 Google Style Docstrings，面向扩展开发者的 API 文档统一置于 `docs/{zh,en}/reference/api/`，并遵循三条硬标准：

1. **严格划定 Public API 边界**：只文档化扩展 SPI（算子、上下文、协议、准入、适配器契约）与稳定 Python 入口（实验装配、检查点、热修复、`ScopeGuard`）。内部辅助函数不进入 API 文档，仅通过架构源码目录索引定位。
2. **单符号具备完整语义结构**：按 `### SymbolName` → 精简签名代码块 → 一句话职责 → **参数 / 属性**表（`名称 | 类型 | 默认 / 必填 | 说明`）→ **返回 / 异常** → 关键入口最小可运行示例的顺序组织。禁止只倾倒裸签名和字段名。
3. **源码对齐与自动校验**：每个 `##` 模块标题必须链接到真实源码路径（如 `[src/corsi/contracts/interfaces.py](../../../../src/corsi/contracts/interfaces.py)`），并由 `scripts/verify_docs.py --check` 校验符号存在性与签名参数一致。

## 4 仓库治理与双语校验

| 规则 | 要求 |
| --- | --- |
| 权威源与对称性 | `docs/zh/` 为中文权威源；`docs/en/` 的 `tutorial/`、`how-to/`（含 3 子目录与根级 `develop-corsi.md`）、`reference/`（含 `reference/api/`）与 `explanation/` 必须文件一一对称且篇幅对等 |
| 单一真相源 | 目录注册表各有唯一权威页：`operator-catalog.md`、`orchestrator-catalog.md`、`supported-components.md` |
| 相对链接与锚点 | 全部使用相对链接；重命名或迁移被外部引用的章节时，用 `<a id="..."></a>` 保留既有锚点或同步更新全部入链 |

## 5 四象限模板索引

- 教程（Tutorial）：[templates/tutorial.md](../templates/tutorial.md)
- 操作指南（How-to）：[templates/how-to.md](../templates/how-to.md)
- 参考手册（Reference / Public API）：[templates/reference.md](../templates/reference.md)
- 解释说明（Explanation）：[templates/explanation.md](../templates/explanation.md)

## 6 自动校验

`docs/` 变更后运行：

```sh
python scripts/verify_docs.py --check
```

该脚本校验链接与锚点、已移除旧语法、注册表与文档一致性、CLI 命令覆盖、公开 API 符号与签名、双语对称性、禁用 `####`、文件命名及表格文字规则。仓库 CI 通过 `tests/unit_tests/test_managed_documents.py` 在 `docs/**/*.md` 变更时自动执行。
