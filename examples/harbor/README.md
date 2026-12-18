# Harbor Clean 多后端基准示例

本示例展示如何通过 `SandboxAgentTarget` + `HarborBenchmark` 与 CO-RSI 的 `sandbox_image` 契约和泛化 `SandboxBackend` 直接运行 Harbor 格式任务，不再依赖外部 `harbor` 调度器或 MCP Bridge。

## 快速运行（CLI 端到端评测）

需要本地已运行 Docker daemon 且缓存基础镜像（smoke 示例使用 `debian:bookworm-slim`）：

```bash
PYTHONPATH=src:. python -m corsi prepare --recipe examples/harbor/recipe.yaml --output runs/harbor-smoke --format json
PYTHONPATH=src:. python -m corsi evaluate --snapshot <ROOT_ID> --split val --evaluation-id smoke-1 --output runs/harbor-smoke --format json
PYTHONPATH=src:. python -m corsi report --output runs/harbor-smoke --format json
```

> 注：CO-RSI 核对契约要求在 `corsi run` 完成选定版本后再对 `test` 切分执行 `evaluate --split test`（或使用 `corsi run --resume --audit-final`）。

## 启用 Dockerfile 预构建、出口凭证库与自定义生产后端

1. **prepare 期冻结 `environment/Dockerfile`**：在 `evaluation.benchmark.config` 设置 `build_images: true`，`HarborBenchmark.prepare()` 会调用 `DockerCliImageBuilder` 构建并冻结不可变镜像，并将 `execution_input`（镜像、资源、公开文件包）下发给 Target。
2. **受控模型出口（Egress Vault）**：在 `SandboxAgentTarget` 配置 `candidate_network_mode: egress-gateway`、`metering: external` 以及宿主机环境变量名 `base_url_env`、`api_key_env`、`model_env`；真实 API Key 仅停留在宿主机 `EgressVaultServer`，容器内仅持有一执行一租约 Token，Stage A 结束后真实 token 用量直接回传给 CO-RSI 内核统计（`observed_execution_tokens`）。
3. **接入非 Docker 生产后端**：将 `sandbox_backend` 设为 `entry_points` 组 `corsi.sandbox_backends` 注册名或 `"pkg.module:BackendClass"`，`sandbox_options` 透传厂商参数，并根据后端是否实现 `SnapshotCapable` 自动选择不可变快照离线验证或两阶段产物打包交接（`bundle`）；若后端运行在独立 MicroVM/节点上，同时设置 `vault_bind_host: "0.0.0.0"` 与 `vault_advertised_endpoint`。

## 安全与反馈边界

- Stage A（`SandboxAgentTarget.execute`）仅接收公开底包与任务指令，完全隔离 `tests/` 与 `solution/`；完成后销毁 Stage A 容器并吊销租约，生成不可变镜像快照 `snapshot_ref` 或经路径/符号链接清洗的 `sandbox_bundle`。
- Stage B（`HarborBenchmark.grade`）在严格的 `no-network` 离线沙箱中从快照或已校验 SHA-256 的 `sandbox_bundle` 恢复现场并运行 `tests/test.sh`，评测终态确认后自动清理临时快照镜像。
- `train` 切分在 `grade()` 中发布经凭据脱敏的 `public_feedback`，`val` 与 `test` 切分严格屏蔽该字段。
