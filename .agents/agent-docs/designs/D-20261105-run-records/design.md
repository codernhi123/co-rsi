---
title: 运行记录设计
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: D
id: D-20261105-run-records
modules:
- run-records
files:
- corsi/substrate/storage/archive.py
- corsi/substrate/storage/_archive_storage.py
- corsi/substrate/storage/run_events.py
- corsi/contracts/records.py
sources:
- id: S_04_version-records
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 95fb60f67e663b85f2c2ea9b6f1969be960c2e2b
---

# 运行记录设计

Archive 保存已提交版本、尝试、评估和事件；大产物单独落盘并通过摘要引用，阅读层从这些事实派生展示。

## 职责与代码

版本、尝试、正式事件与关联产物的持久化。跨模块接口沿所属 Spec 维护。

```text
./
└── corsi/
    ├── substrate/storage/
    │   ├── archive.py  # 正式记录与完整性入口
    │   ├── _archive_storage.py  # 持久化和原子发布
    │   └── run_events.py  # 统一正式事件
    └── contracts/
        └── records.py  # 记录模型
```

[archive.py](../../../../corsi/substrate/storage/archive.py) · [_archive_storage.py](../../../../corsi/substrate/storage/_archive_storage.py) · [run_events.py](../../../../corsi/substrate/storage/run_events.py) · [records.py](../../../../corsi/contracts/records.py)

## 机制与交接

```mermaid
flowchart TD
受管调用 --> 正式记录
受管调用 --> 具名产物
正式记录 --> 摘要引用校验
具名产物 --> 摘要引用校验
摘要引用校验 --> 阅读视图
```

写入者在运行锁下追加事实。调用键与快照身份决定复用，展示缓存不成为正式状态来源。只读查询保持原记录字节；坏行、缺失产物与错误身份必须显式报告，不能把解析失败解释为空运行。

候选谱系归属于尝试的 `snapshot_recorded`。新记录的 `generation` 分别关联编辑基线、来源尝试及 Train 评测引用。读视图从现有记录投影这些关系，沿用版本、Gate 和报表记录显示正式裁决。旧生成记录从原有父本读取编辑基线。算法裁决写入同一尝试的 `attempt_finished`，终态为 `search_decided`。载荷分别记录算法状态、来源调用、具名挂载、候选评测和参照评测。选版通过运行终态引用已提交的候选裁决和候选侧证据。

## 行为契约与经验

- [版本与演进尝试记录规约](../../specs/S-04-version-records.md)

## 相关经验

- [运行详情为何使用轻量摘要与按需读取](../../notes/N-20261126-lazy-run-detail.md)

## 来源与署名

原署名与原文 Git blob 保存在 frontmatter 的 `sources`；可用 `git show <git_blob>` 读取。历史验证不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `S_04_version-records` | zhangzhongteng | zhangzhongteng1@huawei.com |
