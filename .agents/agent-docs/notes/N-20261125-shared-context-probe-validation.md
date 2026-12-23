---
title: 共享只读任务文件导致Agent不可读与探针提前拒绝
author: guoyork
author_email: yongkang_guo@pku.edu.cn
type: N
id: N-20261125-shared-context-probe-validation
modules:
- operator-library
files:
- corsi/adapters/worker/agentic/workspace.py
- corsi/adapters/benchmark/cannbench/measurements/public_validation.py
- tests/unit_tests/substrate/test_snapshot_projection.py
- tests/unit_tests/adapters/benchmark/cannbench/test_public_validation.py
status: frozen
sources:
- id: B_20261125_1743_shared-context-probe-validation
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: f82800827d7d870cd9b42aed409bde7623a40b93
---

# 共享资源必须沿实际消费者验证

历史四个实现分支共 20 次探针没有取得有效测量，主要拒绝在 1～3 毫秒内发生，尚未进入服务器编译。只验证共享文件不可写、普通文件探针可用，会漏掉隔离 UID 与共享链接组合后的故障。

## 根因

共享文件修复遗漏组合路径：缓存mkdir(mode=0755)被生产umask077收紧为0700，原检查只验证root归属与不可写，没有确认隔离UID能读取。原卷只读核查/work、/work/tmp权限均0711，缓存目录0700，归属root。此前测试只检查不可写及链接匹配，未测Agent实际可读与严格umask。

同时CANNProbeSession.query调用scan(workspace,max_bytes)未传共享链接表；只有最终delivery扫描传表，因此探针在扫描context链接时触发InvalidOperatorOutput。该异常名不以Error/Exception结尾，被公开错误白名单过滤成空日志，Agent无法定位平台失败。此前共享测试直接传表，探针测试使用普通文件，两者均未覆盖组合路径。

## 修复与范围

在缓存归属/安全检查后显式chmod0755，文件仍root拥有0444。scan缺省从本进程staging登记表取得该工作区的可信链接，探针与交付使用同一精确目标及字节校验；未登记链接仍拒绝。平台异常经过脱敏后以PlatformError前缀送入公共日志过滤器，额外提供error_type，保留错误而不放开任意输出。保留完整公开正确性准入，不为历史失败伪造通过。


## 验证为什么需要组合路径

当前 [S-19](../specs/S-19-agentic-mutator.md#隔离生成-agent-的只读资源共享)要求从严格 umask、已有缓存和隔离 UID 实际读取，一直验证到探针及最终交付回执。未登记链接的负例仍须拒绝。单独模拟共享暂存或普通文件探针，无法发现消费者没有取得可信链接表的问题。历史回归使用 Linux 受限容器；本次未运行模型、NPU 或旧实验。

## 来源与署名

原署名与原文 Git blob 保存在 frontmatter 的 `sources`；可用 `git show <git_blob>` 读取。历史验证不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `B_20261125_1743_shared-context-probe-validation` | guoyork | yongkang_guo@pku.edu.cn |
