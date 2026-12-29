---
title: 宿主运行环境设计
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: D
id: D-20261124-host-runtime
modules:
- host-runtime
files:
- corsi/harness/runtime/protocol.py
- containers/liteagent.Dockerfile
sources:
- id: D-20261124-2216-corsi-host-runtime
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 7d948bdb81a5c1038aff11e20d96f664d45f2883
- id: F_20261124_2216_corsi-host-runtime
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: aed48d29cdaf48e7eaab3a67d6e002802d8a62f5
---


# 宿主运行环境设计

宿主执行准备、调度和归档，Broker 创建 Task 与模型网关；本地共享 Broker、外部 Broker 和 Compose 是显式运行方式。

## 职责与代码

选择、启动和复用本地或外部 Broker。跨模块接口沿所属 Spec 维护。

```text
./
├── corsi/
│   ├── run/
│   │   └── broker_environment.py  # 选择和准备 Broker 环境
│   └── substrate/sandbox/
│       └── local_broker.py  # 本地共享服务生命周期
└── containers/
    └── liteagent.Dockerfile  # 可选 OCI 沙箱镜像定义
```

> 注：旧版 `broker_environment.py`、`local_broker.py` 与 `compose.yaml` 已随统一 ACP 架构退役，当前宿主机与容器运行时生命周期统一由 `RuntimeProvider` 管理，可选 OCI 镜像由 `containers/liteagent.Dockerfile` 提供。

[runtime/protocol.py](../../../../corsi/harness/runtime/protocol.py) · [acp.py](../../../../corsi/harness/transport/acp.py) · [liteagent.Dockerfile](../../../../containers/liteagent.Dockerfile)

## 机制与交接

```mermaid
flowchart TD
CLI配置 --> Broker选择
Broker选择 --> 本地共享Broker
Broker选择 --> 外部Broker
本地共享Broker --> 隔离Task
外部Broker --> 隔离Task
```

Experiment 可以声明本机 Broker 的模型调用上限及产物目录来源。准备阶段将数据缓存子目录或源码环境中的产物目录解析为绝对路径，记录在运行目录，并将同一路径只读挂进 Broker。挂载声明参与本机 Broker 身份，已有无挂载声明的归档沿用原身份。需要独立模型协议的受管子评估通过自己的配方准备本机 Broker，模型和产物配置与父运行分开绑定。

自动 Broker 在准备锁内登记共享文件锁，连接上下文退出时尝试独占。最后一位使用者核对身份、镜像和受认证的清理状态后，仅停止容器。保留容器、端口映射与状态卷供恢复使用。

普通恢复先将当前配置解析为有效模型策略，并核对已记录的本机 Broker 身份。显式复用归档端点时，宿主验证私有策略，再按原网关和角色上游别名取回地址。只有替换后的完整策略仍匹配原身份，执行阶段才可重新连接原 Broker。策略读取和差异诊断留在可信宿主，命令报告只暴露差异类别。


源码和 wheel 运行按平台及实际实现身份选择环境。共享服务通过本机互斥避免重复创建；取消只能清理本次拥有的资源。帮助、预览与报告不应启动付费模型任务。运行镜像与真实模型分别验证，源码可加载不代表所有后端环境已经可用。

首次构建 JiuwenSwarm 镜像时，本地 Broker 可以将本机 Git 缓存作为独立的只读构建上下文交给镜像。镜像内的后端准备入口从这些仓库取得锁定提交并验证环境，Broker 仍按 CO-RSI 源码摘要、发行版本和平台识别镜像。

## 行为契约与经验

- [Broker 选择与环境契约](../../specs/S-25-broker-selection.md)

本模块的公开 CLI 行为与运行交接见[运行入口设计](../D-20261105-run-entry/design.md)。

## 来源与署名

以下为迁移前的文档标识与原署名。源文件正文可在 Git 基线 `4eff5b388bec85faad22ac7a0c592ba98893db25` 追溯；也可用 `git show <sources.git_blob>` 读取对应原文；本页描述当前机制，历史验收不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `D-20261124-2216-corsi-host-runtime` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261124_2216_corsi-host-runtime` | zhangzhongteng | zhangzhongteng1@huawei.com |
