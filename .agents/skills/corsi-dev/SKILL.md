---
name: corsi-dev
description: 在 CO-RSI 实现已确认的功能、修复或重构，验证受影响的行为并同步文档。
---

# corsi-dev

从实际调用入口找到所属模块和直接消费者。按路径读取适用的 AGENTS.md，从[模块地图](../../agent-docs/README.md)定位 Design 和 Spec，核对职责、失败条件和副作用。修复故障时，若同一现象有多个可能原因，先用能区分这些原因的证据核实根因。修改 Harness 时另读[模块规范](../../../corsi/harness/AGENTS.md)。

- 实现中遇到尚待决定的职责、行为或兼容取舍，向 [corsi-design](../corsi-design/SKILL.md) 交代具体场景和选项。
- 依据[全仓测试规范](../../../docs/testing.md)，按 [corsi-test](../corsi-test/SKILL.md) 检查现有断言能否捕获目标错误，补足缺口并运行受影响的用例。
按交付结果核对文档。机制或职责有变化时同步模块 Design，写作与核实见 [corsi-doc-writing](../corsi-doc-writing/SKILL.md)。

| 交付结果 | 文档处理 |
| --- | --- |
| 修复实现，恢复已有保证 | 对照修复后的实际行为核实原说明，仅修正失实处。 |
| 已确认的对外保证发生变化 | 更新所属 Spec；用户操作受影响时同步对应指南。 |

交付时说明实际行为、契约影响、验证结果和仍待核实之处。
