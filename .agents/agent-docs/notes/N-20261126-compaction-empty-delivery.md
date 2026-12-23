---
title: 过大启动提示词触发压缩后空交付被记为无改动
author: guoyork
author_email: yongkang_guo@pku.edu.cn
type: N
id: N-20261126-compaction-empty-delivery
modules:
- operator-library
files:
- corsi/adapters/benchmark/cannbench/measurements/public_validation.py
- tests/unit_tests/adapters/benchmark/cannbench/test_public_validation.py
status: frozen
sources:
- id: B_20261126_1002_compaction-empty-delivery
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 6e9079af29b71d00b71b172d8b20a519d813367e
---

# 压缩后的空交付为何不能视为已验证无改动

历史启动任务约 57.8 万字符，Agent 在读取源码前触发上下文压缩，最后只返回 state_snapshot，明确尚未修改或测试。CLI 退出码为 0、Diff 为空、没有探针调用。这条因果链说明：进程成功退出与空差异，不能区分主动保留原实现和根本没有完成任务。

## 根因与修复

AgenticMutator把完整路径权限、Scope、诊断、历史及阶段输入直接内联到初始prompt；知识库路径多时即使未读文件也会占满上下文。修复为每块超过8192字符时无损写入受管会话state/evidence-*.txt，prompt携带绝对路径和读取要求。文件不进入候选工程，在UID隔离派发前随state移交访问权限。小证据保持原样，不删任务内容、不裁剪知识库。

CANNPublicValidationSession.validate_delivery原先在源码没变或仅改说明时直接返回，未检查真实回执；因此CLI正常退出就能走到no_change。修复为正式完整公共验证模式始终检查最终源码digest的完整公共用例回执。没有回执明确报InvalidOperatorOutput；主动保留原源码仍可在跑过完整验证后按no_change收尾。旧的可选A/B会话不在本次改变范围。未修改外部JiuwenSwarm压缩器，也未加入按日志字符串猜测或无限重试。


## 两道边界分别解决什么

证据外置降低启动上下文压力，不能保证外部压缩器恢复执行；最终源码的完整公共验证回执才证明已履行交付要求。不能用日志关键词猜测成功或无限重试替代回执。当前要求见 [S-19](../specs/S-19-agentic-mutator.md)与 [S-17](../specs/S-17-cannbench-product-tuning.md)。本次未重跑历史实验。

## 来源与署名

原署名与原文 Git blob 保存在 frontmatter 的 `sources`；可用 `git show <git_blob>` 读取。历史验证不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `B_20261126_1002_compaction-empty-delivery` | guoyork | yongkang_guo@pku.edu.cn |
