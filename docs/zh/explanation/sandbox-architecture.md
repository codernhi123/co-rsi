# V2 三边界清洁沙箱架构

Co-RSI V2 沙箱将宿主机控制、执行隔离与上游凭据托管拆分为三个独立边界，通过 fail-closed 机制阻止静默降级、凭据泄漏和未确认清理下的盲目重发。

---

## 一、为什么需要拆分为三个边界

演进过程中运行的候选代码、提示词和工具都属于不可信输入。如果宿主机进程直接持有上游 API 密钥并挂载真实工作区运行候选，一次越权读取就可能泄漏密钥、污染盲测集或残留僵尸容器；如果容器运行时缺失时框架自动退回普通子进程执行，隔离承诺便会失效。

围绕这一风险，V2 沙箱确立了三条底线：

- **零密钥入箱**：执行环境内不注入任何上游 API 密钥，出网请求经可信代理按精确绑定注入凭据；
- **严格防降级**：隔离等级按 `os_light < runc < runsc < microvm` 定序，探测失败或运行时缺失直接中止并报错；
- **先确认清理再重试**：宿主机账本单向推进清理状态，未确认旧实例终止前禁止替代派发。

---

## 二、三个安全边界如何协作

一次沙箱任务从控制面发起，经过隔离后端执行候选，所有外部模型或服务调用经可信出口网关代为完成：

![V2 三边界清洁沙箱架构](../images/architecture/sandbox-three-boundaries.svg)

| 安全边界 | 核心职责 | 关键不变量 |
| --- | --- | --- |
| **宿主机控制面** | 编排请求、准入路由、维护生命周期状态账本与有界宿主机信箱 | 状态沿准备、运行、回收、销毁、确认清理单向推进；审计记录独立持久化 |
| **隔离执行后端** | 提供统一生命周期操作，加载工作区、执行候选并清洗回传产物 | 缺失运行时或能力不达标立即抛出不可用错误，拒绝路径穿越与非法链接 |
| **可信出口网关** | 按域名、协议与端口四元组注入凭据，审计并回收 JSON/SSE 用量 | 阻断云元数据与 RFC1918 私网地址，跨源重定向剥离凭据并反向脱敏日志 |

> **关键职责分界**：控制面负责准入决策、状态推进与清理确认；隔离执行后端负责容器或轻量沙箱的创建、执行与销毁。更换隔离后端时，账本状态机与恢复语义保持不变。两阶段评估（Stage A / Stage B）的隔离意义见 [评估、版本比较与结果解释](evaluation-and-comparison.md)。

---

## 三、后端能力矩阵与选型取舍

不同运行环境对内核隔离能力的支持并不相同。Co-RSI 将可用后端统一收敛到同一协议下，通过能力矩阵显式声明网络强制能力，并在配置与运行时不匹配时 fail-closed 拦截：

| 后端 | 隔离等级 | 断网模式（`no-network`） | 内核级出口网关强制 |
| --- | --- | --- | --- |
| Linux `bwrap_linux` | `os_light` | 支持 | 不支持（改用 `docker`） |
| macOS `seatbelt_darwin` | `os_light` | 支持 | 支持 |
| `docker_backend` | `runc` / `runsc` | 支持 | 支持 |
| `remote_broker` | 按远端部署 | 支持 | 支持 |

本地快速开发与无网络单测优先使用 `os_light`（Linux 基于 `bubblewrap` 与 seccomp，macOS 基于 `sandbox-exec` SBPL 策略）；涉及受控出网、不可信容器镜像或正式评测时切换到 `docker`（强隔离环境优先 `runsc`）或独立部署的 `remote_broker`。

主要源码入口：[控制面](../../../src/corsi/substrate/sandbox/control/) · [隔离执行后端](../../../src/corsi/substrate/sandbox/backends/) · [可信出口网关](../../../src/corsi/substrate/sandbox/egress/) · [Stage A 执行器](../../../src/corsi/substrate/sandbox/target_runner.py)

---

**继续阅读** · [Co-RSI 架构](architecture.md) · [存储、双线快照与受限工作区](storage-and-workspace.md) · [运行身份、调度、租约与恢复](execution-and-recovery.md) · [配置沙箱后端与隔离网络](../how-to/configure/sandbox.md) · [沙箱与准入控制 SPI](../reference/api/sandbox-and-isolation.md)
