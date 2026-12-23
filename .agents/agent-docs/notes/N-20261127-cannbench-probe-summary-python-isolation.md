---
title: CANNBench 探针汇总器隔离继承的 Python 模块路径
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: N
id: N-20261127-cannbench-probe-summary-python-isolation
modules:
- cannbench
files:
- corsi/adapters/benchmark/cannbench/measurements/profiling.py
- tests/system_tests/examples/cannbench/test_cannbench_product.py
status: frozen
sources:
- id: B_20261127_1214_cannbench-probe-summary-python-isolation
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: b77dc07493cd6cb95f641110e841180c3fdf0824
---

# CANNBench 探针汇总器隔离继承的 Python 模块路径

本文保留 `B_20261127_1214_cannbench-probe-summary-python-isolation` 的故障分析与取舍，记录发生时的行为和修复边界。历史运行数值及测试结果未在本次文档迁移中重跑；旧命名按当时记录理解，当前接口见[模块设计](../designs/D-20261109-cannbench/design.md)及其 Spec。


CANNBench 单用例探针运行 `run_evaluation.sh` 后，汇总器用验证端的 `python3` 读取评分报告。监督进程的 `PYTHONPATH` 包含调用方的模块搜索路径。macOS 上，调用方 Python 3.13 的标准库路径进入验证端 Python 3.9 的搜索路径时，汇总器导入 `io` 失败并退出。探针返回 `probe_summary_unavailable`，实现阶段缺少最终源码的正确性回执，尝试终态为 `failed`。

## 如何识别

先看 Optimize 调用的 `profiling-probe-*.json`。如果响应同时含有 `build_status: passed` 和 `reason: probe_summary_unavailable`，检查汇总命令的退出状态、stderr、实际解释器与继承的 `PYTHONPATH`。本次观察到 `ImportError: cannot import name 'text_encoding' from 'io'`。

在本地和 SSH 共用的汇总命令中使用 `python3 -I`。汇总器只依赖标准库，隔离模式排除调用方 Python 环境变量和用户包目录。对退出非零的汇总器继续报告不可用，避免在缺少测量和正确性证据时生成交付回执。

## 验证范围

历史修复通过[探针到交付的集成测试](../../../tests/system_tests/examples/cannbench/test_cannbench_product.py)中的 `test_generic_loop_accepts_rejects_and_resumes_without_replaying_diagnosis` 复验。该用例执行真实探针和汇总入口，评分脚本使用本地替身，检查最终源码回执、晋升及拒绝、恢复复用诊断。真实 NPU 和远程验证机需要对应环境复验。

## 来源与署名

原署名与原文 Git blob 保存在 frontmatter 的 `sources`；可用 `git show <git_blob>` 读取。历史验证不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `B_20261127_1214_cannbench-probe-summary-python-isolation` | zhangzhongteng | zhangzhongteng1@huawei.com |
