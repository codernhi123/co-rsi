# 配置沙箱后端与隔离网络

本指南说明如何通过顶层 `sandbox:` 块配置执行隔离档位、受控出口网络及自定义后端/准入插件。原理说明见[V2 三边界清洁沙箱架构](../../explanation/sandbox-architecture.md)。

## 适用场景与非目标

- 适用：选择 `os_light`、`docker` 或 `remote_broker` 隔离后端，配置 `no-network` / `egress-gateway`，或接入自定义插件。
- 不适用：LiteAgent 容器资源配额、模型角色路由与产物回收见[配置 LiteAgent 候选资源、模型角色与产物回收](liteagent.md)。

## 前置条件

- 使用 `os_light` 需 Linux `bubblewrap` 或 macOS `sandbox-exec`（纯原生 Windows 不支持，请使用 WSL2 + Docker）。
- 使用 `docker` 需可用 Docker daemon；强隔离 `runsc` 另需安装 gVisor 运行时。

## 操作步骤

### 1. 选择隔离后端

| `sandbox.backend` | 平台与隔离等级 | 适用场景 |
| --- | --- | --- |
| `os_light`（默认） | Linux `bwrap` + seccomp，macOS `sandbox-exec`（SBPL） | 本地轻量隔离测试与无容器依赖任务 |
| `docker` | `runtime: runc`（默认）或 `runtime: runsc`（gVisor） | 容器化任务、受控出网与两阶段 Harbor 评测 |
| `remote_broker` | 按远端 Broker 部署 | 独立部署的集群 Broker 环境 |

隔离等级严格定序为 `os_light < runc < runsc < microvm`；前置探测失败直接抛出 `SandboxUnavailableError`，不会静默降级。

### 2. 配置网络与 Egress Vault

```yaml
sandbox:
  backend: docker
  runtime: runsc
  isolation_level: runsc
  network: egress-gateway
  image_policy: standard
  allow_loopback_model: false
  admission: local
```

- `network: no-network`：完全断网执行，跨 Linux `bwrap`、macOS Seatbelt 与 Docker 可用。
- `network: egress-gateway`：经可信出口网关注入四元组 `SecretBinding` 凭据并审计用量。Linux `bwrap` 不支持内核级出口强制，需改用 `docker`；macOS Seatbelt 支持本地受控代理。
- 跨容器访问 Vault 时，显式设置 `vault_bind_host` 与 `vault_advertised_endpoint`（禁止内嵌凭据）。
- 本地开发调试可设 `dev_mount_source: true`，将当前源码根目录只读挂载至容器 `/project`。

### 3. 接入自定义后端或准入插件

- 实现 `SandboxBackend` 并注册 `corsi.sandbox_backends` entry point（或调用 `BackendRegistry.register`）。
- 实现 `AdmissionController`（返回 `PlacementTicket`）并注册 `corsi.sandbox_admissions` entry point，在配置中指定 `sandbox.admission` 与 `sandbox.admission_options`。

## 验证成功

```sh
uv run corsi doctor --config my-config.yaml --deep --image <your-task-image>
```

满足以下条件表示就绪：

- 退出码为 `0`，无 `SandboxUnavailableError` 或运行时缺失警告。
- 若使用 `egress-gateway`，执行后回执包含计量记录且容器环境未注入上游明文密钥。

## 常见问题排查

| 现象 | 原因 | 处理方式 |
| --- | --- | --- |
| 抛出 `SandboxUnavailableError` | 缺失 `bwrap`/`sandbox-exec`/Docker/`runsc` 或在原生 Windows 运行 | 安装对应运行时，或在 Windows 切换到 WSL2 + Docker |
| Egress 代理拒绝连接 | 目标域名或 `(scheme, port)` 未匹配 `allowed_domains` 或 `SecretBinding` | 补齐精确绑定；访问本地回环替身时显式开启 `allow_loopback_model: true` |
| 重试被阻止且报清理未确认 | 执行账本未抵达 `CLEANUP_CONFIRMED` | 检查残留容器或进程组并确认终止后再重试 |

## 相关参考

- [V2 三边界清洁沙箱架构](../../explanation/sandbox-architecture.md)
- [沙箱与准入控制 SPI](../../reference/api/sandbox-and-isolation.md)
