---
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
title: 宿主 Broker 选择与环境契约
type: S
id: S-25-broker-selection
modules:
- host-runtime
files:
- corsi/harness/runtime/protocol.py
- corsi/substrate/container/runtime/Dockerfile
- compose.yaml
---


# 宿主 Broker 选择与环境契约

模块机制与相邻边界见[Design](../designs/D-20261124-host-runtime/design.md)。

## 选择与依赖

运行入口只为当前启用且使用容器的组件计算 Broker 需求。零次演进不因未使用的 Worker 建立额外依赖。组件需求包含镜像、网关策略和能力集合，准备时检查实际服务支持所需协议。


| 配置或环境 | 行为 |
| --- | --- |
| 同时设置 `CORSI_BROKER_URL` 与 `CORSI_BROKER_SECRET_FILE` | 使用外部 Broker 客户端 |
| 只设置其中一项 | 明确报错，不能静默选择本地服务 |
| 自动本地 Broker | 要求可访问的本地 Docker Engine 和 Linux 容器 |
| 远程 Docker Engine | 自动设置拒绝，改为显式配置外部 Broker |
| Windows 自动设置 | 要求 Docker Desktop 的 Linux 容器及支持的 named pipe |

本地 Engine 必须具有可核实身份，架构支持 amd64 或 arm64。共享服务按 Engine、运行环境和策略核对身份，不能任意复用名称相同的服务。

本机自动 Broker 由运行连接和轮间修订共享。最后一个连接退出时，只有确认所有任务已清理才可停机。状态未知、旧服务缺少确认或仍有使用者时保留服务。外部服务和只读探测不参与停机。

从源码自动构建 JiuwenSwarm 镜像时，`CORSI_JIUWENSWARM_SOURCE_CACHE` 可指向符合 `corsi agent setup --source-cache` 约定的本机 Git 仓库目录。构建使用只读 BuildKit 上下文，继续按锁定提交准备源码和依赖。已有匹配镜像时直接复用。

## 网关与资源边界

凭据通过声明的环境变量在可信宿主读取，模型端点必须可从 Docker 网络访问；本地自动网关拒绝 localhost 等仅指向容器自身的端点。相同模型名不能绑定冲突的凭据或 reasoning 策略。

本机自动 Broker 优先使用 Experiment 的 `broker.max_calls`，其次使用宿主环境的 `CORSI_BROKER_MAX_CALLS`。显式上限必须为正整数，约束 Target 和 Worker。两者均未设置时，Target 的网关限额默认为 11，Recipe 显式声明更高的 `max_calls` 可提高限额，Worker 的网关限额取操作的 `max_calls` 或有效轮数。启动本机 Broker 前拒绝超限配置并报告请求值和允许值。连接外部 Broker 时，在派发前按服务公布的网关限额校验。


`artifact_stores` 可声明数据缓存的子目录，或声明 Target 源码环境的 `artifacts` 目录。控制器记录解析后的目录，Broker 通过同一绝对路径只读访问。目录映射参与本地 Broker 的身份校验，恢复时沿用记录的映射。外部 Broker 由其部署方提供同样的受信目录。


模型凭据不交给候选。Task、网络、审计与回收协议由[沙箱契约](S-31-broker-lifecycle.md)维护，宿主入口不能用退出本地上下文代替实际结束证明。

原生进程 Worker 通过受信回环网关调用模型时，框架仅为该调用的受管子进程追加回环代理绕行。宿主进程环境和已有的非回环代理设置继续生效。

## 验证入口

旧版 `test_broker_environment.py` 与 `test_local_broker.py` 已随 Legacy Broker 退役；当前运行时生命周期与统一传输验证见 [RuntimeProvider 测试](../../../tests/unit_tests/harness/runtime/test_runtime_providers.py) 与 [ACP 传输测试](../../../tests/unit_tests/harness/transport/test_command_transport.py)。真实 Docker 与各平台仍按实际运行环境验收，测试替身通过不代表真机通过。
