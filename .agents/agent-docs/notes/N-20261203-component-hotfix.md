---
id: N-20261203-component-hotfix
type: N
title: 轮间配置修订与恢复身份保持
author: guoyork
author_email: yongkang_guo@pku.edu.cn
modules: [orchestration, kernel-runtime, run-entry, host-runtime]
files:
- corsi/kernel/hotfix.py
- corsi/application/hotfix.py
- corsi/orchestration/runtime.py
- corsi/application/broker_environment.py
- tests/system_tests/run/hotfix/test_component_hotfix.py
- tests/unit_tests/run/test_hotfix_validation.py
---

# 轮间配置修订与恢复身份保持

运行中调整算子或 Worker 时，先固定整轮修订水位，再派发该轮调用。不能覆盖冻结 Recipe 或在恢复时直接读取最新补丁，否则同一个逻辑调用键可能指向另一份输入、实现或会话。当前保证见 [S-21](../specs/S-21-orchestration.md#16-轮间组件配置修订)，使用入口见[热修复指南](../../../docs/zh/how-to/operations/hotfix-config.md)。

## 决定与取舍

控制端只验证并发布顺序请求，运行进程独占 Archive 写入，并把整轮选中的完整修订快照提交到 Journal。同轮并行分支共享水位，轮内中断仍使用原配置，后续请求在下一轮生效。旧归档已经开始一轮、但没有修订水位时，先沿原绑定完成该轮。

状态按角色与修订隔离，不推断任意第三方状态是否可迁移。未修改角色沿用原目录，变化与回滚角色获得新目录；资源修订不重建组件。初始状态目录只在派发时加入执行上下文，避免改变旧调用的公开输入身份。共享 Worker 更新不覆盖显式按角色绑定，本地 Broker 环境只传入对应子进程。

预算继续累计，总时间以原开始时间计算；已派发调用的截止时间不改。终态拒绝补丁，审计只读最后已生效的资源配置。需要替换实现时保留旧模块并使用新的模块或类，不支持同名源码在线覆盖。

## 迁移约束与证据

源记录为 F_20261203_0944_hotfix-migration，作者 guoyork（yongkang_guo@pku.edu.cn），位于 fork 提交 [e18f743](https://gitcode.com/guoyork/co-rsi/commit/e18f743c3fabfce76382979396112d5a4670d700)。原详细流水通过该提交追溯，本文承接恢复取舍和证据边界，不恢复上游已移除的 F/B 与 INDEX 目录。

正式版调度器使用 call_limit/execution_limit，不能照搬开发版子控制器的 capacity。ACE 扩展轮次后的汇总必须读取实际进入轮次，而不能继续用原始 steps 截断。

迁移使用本地模型替身和真实算子子进程：Linux 核心、恢复、OPRO 与基础流水线组 30 passed；增强验证确认旧归档兼容、状态计数、并发资源、报告与审计复用，并通过 ACE/AHE 策略断言。三轮累计用量为 90 tokens，已提交 Select 不重复派发；Diagnose 计数 1/2/3，替换后的 Optimize 为 1/1/2。Windows 完整装配受到快照原子写入权限限制，配置与归档重载定向组 9 passed。

Linux 证据来自 Python 3.12.12、openjiuwen 0.1.20.post1、filelock 3.32.7 的已有本地镜像，未联网，未调用真实 LLM、Docker Worker 或外部 Broker；不是 uv.lock 全量复现。原始临时日志未随仓，测试入口与断言保存在 tests 中。上游文档重组后的适配不改动已验证的 src、library 与 tests 内容；通过 Git 内容比较核实证据适用范围，不将文档合并等同于重跑测试。

## 影响识别与恢复

升级前未包含本功能的运行进程不会消费请求。先用新版运行代码恢复；冻结了旧源码的运行应从已有候选或检查点另开运行。自定义组件若使用全局数据库或固定远端会话，需要改用受管目录或由修订身份派生资源名，框架不会扫描或搬迁这些状态。


## 2026-12-03：PR #9 流水线回归修复

CI 在候选 0b2db9f7 上报告 6 个失败，均来自 test_filter_input_binding 的同一参数化用例：模拟 Kernel 没有新增的 round_configuration，工件校验尚未执行便抛出 AttributeError。补齐 model 与真实 RoundConfiguration；保留正常、缺失、损坏、未提交、错误阶段、错误候选六种工件断言，不在生产路径添加缺字段降级。

按远程 CodeCheck 报告手动处理六处诊断：嵌套定义空行、lambda 赋值、两处复杂推导式和两处长行。只改表达方式，配置字段、归档身份和恢复语义保持不变。未运行本地格式化或静态检查工具。

在已有 corsi-runtime-base:local 镜像、离线 pytest 依赖和只读源码挂载下复现原问题（6 failed, 6 passed）；修复后原用例文件 12 passed，配置校验与 Broker 定向组 8 passed，合计最小验证集 20 passed。按用户要求停止扩展恢复回归；中止运行不计作通过，不执行本地全量回归。该环境沿用前述依赖边界，不等同于 CI 全量或真实模型验收。


## 2026-12-03：评审边界修订

轮次上限降低、恢复原上限或普通上下文不能放开 EpochBatchSampler 的 num_epochs。仅当修订 max_attempts 高于初始运行上限时向 Rollout 注入 run_max_attempts；采样器同时要求新上限高于原 epoch 容量。无效或仅存在的字段不跳过边界校验。

Worker 修订沿用当前 connection 的离线策略。初始本地连接的环境与真实外置 Broker 分开识别；外置路径核对选中 Worker 的能力和调用预算后继承原连接，不创建本地 Broker。角色已固定本地来源却出现外部连接变量时拒绝，缓存不能绕过该检查。未修订 Target 的环境不变。

GEPA 的 limit=None 由 RoundConfiguration.begin 明确视作无上限，不是 run 上限，调用点无需分流。新增真实 rounds/begin 路径断言确认即使 run 上限为 1，显式 None 仍可进入 0/1/2 轮，有限上限和默认 run 上限仍停止。

最小验证命令选择 tests/unit_tests/run/test_hotfix_broker.py、tests/unit_tests/run/test_hotfix_round_limits.py 和 tests/unit_tests/orchestration/common/operators/rollout/test_epoch_training.py，已有离线镜像与 pytest，19 passed。未运行本地全量回归或静态工具，不调用真实模型或真实 Broker。文档校验仍受上游 .gitignore 中 .agents 规则阻断；不为此修改无关规则。
