# 配置 LiteAgent 候选资源、模型角色与产物回收

本指南说明如何在 `agent.yaml` 与 Experiment 配置中声明 LiteAgent 候选工具、Rail、子 Agent、容器资源规格、模型角色路由及执行产物回收。

## 适用场景与非目标

- 适用：基于 `liteagent` Target 或 Worker 配置可演进资源、限制容器配额、为不同角色绑定上游模型或回收容器执行产物。
- 不适用：底层沙箱后端（`os_light` / `docker` / `remote_broker`）与 Egress Vault 网络策略配置见[配置沙箱后端与隔离网络](sandbox.md)。

## 前置条件

- 使用 `liteagent` Harness；隔离容器执行需 Docker 与本机自动 Broker 或外部 Broker 服务。
- 若使用角色独立上游或自定义产物上限，确保外部 Broker 公布对应能力标记（`model_role_upstreams_v1`、`execution_artifacts_v1`、`artifact_size_limit_v1`）。

## 操作步骤

### 1. 声明可演进资源（Tools / Rails / Sub-agents / Skills）

LiteAgent 配方按以下约定组织可演进目录：

- **工具（`tools/*.py`）**：在 `agent.yaml` 的 `tools` 中按名选择。每个模块用字面量列表 `TOOLS` 声明工具并提供同名异步函数（如 `web_fetch(args, invocation)`）。网页工具 `web_search` 与 `web_fetch` 单次返回上限 16000 字符，经 `web_search_url_env`、`web_fetch_url_env` 与 `web_api_key_env` 配置文档服务。
- **Rail（`rails/<name>.py`）**：通过 `rails: [review]` 启用，导出继承 agent-core `AgentRail` 的 `Rail` 类，通过 `init(agent)`、`agent.register_tool(...)` 或 `after_model_call` 回调扩展行为。
- **子 Agent（`sub_agents/<name>.md`）**：通过 `sub_agents: [evidence]` 启用；正文作为系统提示词，共享父任务的回合额度、截止时间与网关请求上限，工具取声明与父授权的交集。
- **Skill（`skills/<name>/SKILL.md`）**：元数据 `name` 与目录名一致并提供 `description`。

子 Agent 定义示例：

```markdown
---
name: evidence
description: 检查给定证据能否支持候选答案。
tools: []
max_turns: 1
---

核对任务中列出的结论。指出哪些结论有直接证据，以及哪些结论需要补充材料。
```

### 2. 配置容器资源规格与模型角色

容器规格、请求超时与角色覆盖可写在 Experiment 的 `target.runtime` 或 `worker` 下：

```yaml
container_resources:
  memory_mib: 1024
  cpus: 1.5
  pids: 128
model_request_timeout: 30
gateway_binding: optimize
max_calls: 6
model_roles:
  proposer:
    reasoning_effort: low
    temperature: 0.2
    max_calls: 2
  researcher:
    upstream: research
    reasoning_effort: high
    temperature: 0.8
    model_request_timeout: 45
```

- 容器默认内存 2048 MiB、PIDs 512、CPU 沿用 Docker 默认；部署上限由 `CORSI_BROKER_MAX_MEMORY_MIB`、`CORSI_BROKER_MAX_CPUS`、`CORSI_BROKER_MAX_PIDS`、`CORSI_BROKER_MAX_MODEL_REQUEST_TIMEOUT` 控制。
- 模型物理调用上限通过 `target.runtime.max_calls` 或 `worker.max_calls` 控制（默认 Target 最多 11 次）；连接外部 Broker 时按网关公布的额度核对。
- 声明 `upstream` 的角色使用宿主 `CORSI_BROKER_ROLE_UPSTREAMS_FILE`（YAML）或旧 `CORSI_BROKER_ROLE_UPSTREAMS`（JSON）中的批准别名，例如：

```yaml
model_bindings:
  research:
    model_name: research-model
    base_url: https://www.example.com/v1
    api_key_env: RESEARCH_API_KEY
```

同名委派的 LiteAgent Task 自动选择角色；自定义 Task 可传 `X-Corsi-Model-Role` 请求头或使用网关路径 `http://model-egress:8080/roles/<角色>/v1`。角色子额度耗尽返回 HTTP 429 与 `model_role_call_budget`，共享额度耗尽记录 `budget_exhausted`。

### 3. 开启容器执行产物回收

在容器 `target.runtime` 中声明 `execution_artifacts`（路径相对容器 `/tmp/task`，`true` 为必需，空映射仅收集日志）与单项字节上限 `max_artifact_bytes`：

```yaml
execution_artifacts:
  results/summary.json: true
  results/debug.txt: false
max_artifact_bytes: 32 * 1024 * 1024
```

每项默认保留开头 64 MiB，上限由部署环境 `CORSI_BROKER_MAX_ARTIFACT_BYTES` 约束。必需产物缺失或因 `size_limit` 截断会使评测证据不完整。归档确认或 24 小时到期后释放 Broker 副本。读取产物字节时，先从 `corsi.report.reading.execution_artifact_manifests` 取得记录 ID 与路径，再调用 `Archive.read_artifact_range(record_id, path, offset=..., limit=...)`（单次最多 1 MiB）。

## 验证成功

```sh
uv run corsi doctor --config my-config.yaml --components
```

满足以下条件表示配置就绪：

- 命令退出码为 `0`，预检未报告资源或 Broker 能力超限。
- 运行后可在容器回执的 `container_resources` 核对实际规格，在 `usage_context.model_roles` 核对按阶段、角色与实际模型汇总的用量，在 `trusted_model_gateway.role_budget_rejections` 核对角色额度拦截统计。

## 常见问题排查

| 现象 | 原因 | 处理方式 |
| --- | --- | --- |
| Broker 预检报资源或超时超限 | 请求值超过 `CORSI_BROKER_MAX_*` 部署上限 | 调低 Recipe 中的请求值，或调整宿主部署环境变量 |
| 角色请求返回 HTTP 429 | 触发 `model_role_call_budget` 或 `budget_exhausted` | 核对 `model_roles.<role>.max_calls` 与 Task 共享 `max_calls` |
| 评测证据不完整且 `reason: size_limit` | 必需产物超出 `max_artifact_bytes` 被截断 | 精简输出或提高 `max_artifact_bytes`（需 `artifact_size_limit_v1`） |

## 相关参考

- [适配器、评测与模型演进契约 API](../../reference/api/adapters-and-harnesses.md)
- [配置沙箱后端与隔离网络](sandbox.md)
