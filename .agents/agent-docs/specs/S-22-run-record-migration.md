---
title: 运行记录格式与恢复入口
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: S
id: S-22-run-record-migration
modules:
- run-entry
files:
- src/corsi/run/run_format.py
- src/corsi/kernel/assembly.py
- src/corsi/kernel/state/journal.py
---


# 运行记录格式与恢复入口

模块机制与相邻边界见[Design](../designs/D-20261105-run-entry/design.md)。

运行入口在持有 `run.lock` 时发布 `run-format.json`。标记记录 `schema_version: 1`、`record_format: recipe-v1-benchmark-v2` 和独立的 `framework_version`。恢复、报告、比较和 SWE-bench 参考导入使用同一格式校验，错误给出字段、期望值和实际值。无标记运行按当前 Recipe 身份结构校验。身份发布前中断时，调用方可提供原 Recipe 继续准备。

当前归档使用 Optimize 和 Filter 阶段以及 `orchestrator.operators`。已有当前格式记录中的源码摘要只在读取视图中省略，原记录字节和产物引用保持有效。恢复核对冻结绑定、输入、运行模式和归档引用。

运行在同一个目录内持有单一调度锁。已提交阶段由调用键和阶段输入确定，可直接返回已保存结果。在途执行的回执与所有权见 [S-10](S-10-managed-execution.md)，快照与产物完整性见 [S-02](S-02-snapshot-management.md) 和 [S-04](S-04-version-records.md)。
