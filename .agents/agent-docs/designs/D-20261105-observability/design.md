---
title: 运行观测设计
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: D
id: D-20261105-observability
modules:
- observability
files:
- corsi/substrate/telemetry/runtime_logging.py
- corsi/substrate/telemetry/observation_stream.py
- corsi/substrate/telemetry/log_redaction.py
- corsi/kernel/dispatch/worker_events.py
sources:
- id: S_14_runtime-logging
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: abce117c9c47b238509548bcce8a0c0bed756eee
- id: D-20261105-1938-runtime-logging
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 0555e0372f3a276f2c5278199b4770e30b3b9f1d
- id: F_20261105_2010_runtime-logging
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 85da0dd97ca9447899e1da9a1bcb5593e0fc6ea2
---


# 运行观测设计

运行观测把正式提交与过程进度分开：正式事件可恢复，过程日志用于定位进行中的活动和失败。

## 职责与代码

过程日志、事件关联与脱敏。跨模块接口沿所属 Spec 维护。

```text
./
└── corsi/
    ├── substrate/telemetry/
    │   ├── runtime_logging.py  # 运行日志生命周期
    │   ├── observation_stream.py  # 过程事件流
    │   └── log_redaction.py  # 脱敏
    └── kernel/dispatch/
        └── worker_events.py  # Worker 事件交接
```

[runtime_logging.py](../../../../corsi/substrate/telemetry/runtime_logging.py) · [observation_stream.py](../../../../corsi/substrate/telemetry/observation_stream.py) · [log_redaction.py](../../../../corsi/substrate/telemetry/log_redaction.py) · [worker_events.py](../../../../corsi/kernel/dispatch/worker_events.py)

## 机制与交接

```mermaid
flowchart TD
Worker事件 --> 上下文绑定
上下文绑定 --> 正式事件
上下文绑定 --> 过程日志
过程日志 --> 脱敏展示
```

事件关联 run、attempt、stage 与物理执行，消费者使用游标分页。过程流丢失不能改变正式结果；日志和异常不得泄漏凭据、私有答案或未授权正文。分页对坏行给出缺口并继续合法记录，不能用一条异常阻断整个运行视图。

## 行为契约与经验

- [统一运行事件与观测规约](../../specs/S-14-runtime-logging.md)

## 来源与署名

以下为迁移前的文档标识与原署名。源文件正文可在 Git 基线 `4eff5b388bec85faad22ac7a0c592ba98893db25` 追溯；也可用 `git show <sources.git_blob>` 读取对应原文；本页描述当前机制，历史验收不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `S_14_runtime-logging` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `D-20261105-1938-runtime-logging` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261105_2010_runtime-logging` | zhangzhongteng | zhangzhongteng1@huawei.com |
