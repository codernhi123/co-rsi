---
name: corsi-doc-writing
description: 在 CO-RSI 编写、修订或核实 README、使用指南和工程文档，也用于代码变更后的文档同步。
---

# corsi-doc-writing

从读者要完成的任务定位已有页面。用户操作与概念说明从[文档导航](../../../docs/README.zh.md)查找；模块机制、行为保证和长期取舍从[模块地图](../../agent-docs/README.md)查找，按[文档生命周期](references/lifecycle.md)选择 Design、Spec 或 Note。

说明有分支的流程时用纯文本线框图，对照条件和结果时用表格，解释目录归属时用文件树。平台托管的检查写清贡献者能观察到的行为；外部脚本名和部署路径留在所属平台的维护文档。

操作指南写明前置条件、读者执行的命令和判断成功的方法。核实恢复命令的选项名和组合时，查公开 CLI 帮助或调用参数解析器。核实“恢复会复用已提交结果”时，从文中约定的运行状态执行恢复，检查实际复用的记录。可沿用版本、环境和场景相符的运行证据；环境受限时，交代哪些步骤只核对了源码或帮助信息。

若实现偏离现行契约，指出条款和实际行为，交由开发处理。改变保证须有已确认的依据。读者可按原任务直接使用文档时，核对示例、链接及受影响的导航；存在对应语言版本时，检查本次事实变化是否也影响该页。

## 用户与开发者文档（`docs/`）成稿要求

编写或修订 `docs/zh/` 与 `docs/en/` 下的文档时，遵循[开发者文档风格与治理规范](references/docs-style-guide.md)，并按读者意图选用对应象限模板：[Tutorial](templates/tutorial.md)、[How-to](templates/how-to.md)、[Reference](templates/reference.md) 或 [Explanation](templates/explanation.md)。`docs/zh/` 为权威源，`docs/en/` 的 `tutorial/`、`reference/`（含 `reference/api/`）、`explanation/` 保持文件对称。

面向扩展开发者的公开 API 参考统一维护在 `docs/{zh,en}/reference/api/`（纯 Markdown），只收录公开 SPI 与稳定 Python 入口，遵循“精简签名 + 语义参数/属性表 + 返回/异常 + 最小示例”体例。

提交前运行 `python scripts/verify_docs.py --check`（已并入 `make lint`），核对零误报硬门禁：链接与锚点（含 `examples/*/README.md`）、旧语法、注册表一致性、`cli.md` 选项与后端、围栏 Shell 代码块中的 CLI 示例、公开 API 签名及风格规则；仓库 CI 通过 `tests/unit_tests/test_managed_documents.py` 在 `docs/**/*.md` 变更时自动触发该检查。

涉及目录重构、大范围文档同步或发版前审查时，额外运行只读软审计脚本 `python .agents/skills/corsi-doc-writing/scripts/audit_doc_drift.py`，按输出分组逐项结合上下文人工复核 `env_vars`（未出现在 `corsi/`、`plugins/`、`scripts/` 的 `CORSI_*` 环境变量，区分示例私有变量与真实漂移）、`inline_cli`（正文行内反引号 CLI 片段，区分反例/简写与过期选项）和 `legacy_paths`（疑似重构前废弃路径，区分领域路径/历史说明与失效引用）。

## 受管文档成稿要求

按 [Design](templates/design.md)、[Spec](templates/spec.md) 或 [Note](templates/note.md) 模板写作。成稿删除填写说明、占位内容和不适用的空章节。核对正文、图表和示例中的角色、状态、条件与同版本实现是否一致。

从成稿位置核对相对链接，外部来源使用稳定的 HTTP(S) URL。对本次变更的受管文件按[元数据与引用规范](references/document-metadata.md#逐文件校验)执行校验。
