# 配置调度并发、双时钟超时与预算报价

本指南说明如何配置 `loop.scheduling` 三层并发调度、`clock_budget` 双时钟超时、`broker.max_calls` 与冻结模型报价表，并在报告中核对真实 Token 与成本归因。

## 适用场景与前置条件

- **适用**：多候选并行压测、受限 GPU/NPU 设备排他分配、解决 429 限流或排队误超时，以及为运行启用美元/人民币费用估算。
- **前置条件**：已确认目标宿主机 CPU/内存上限（容器内自动读取 cgroup v2/v1）及所用模型的官方单价（如需估算金额）。

## 操作步骤

### 1. 选择 `loop.scheduling` 配置层级

调度统一通过 `loop.scheduling` 配置（旧 `loop.concurrency` 已废除），支持三层渐进式覆盖：

| 层级 | 配置方式 | 适用场景 |
| --- | --- | --- |
| 第 1 层（零配置） | 省略或设 `{}` | 默认按宿主机/cgroup 安全推导槽位（上限 4）并启用 AIMD |
| 第 2 层（单旋钮） | `parallelism`、`profile`（`conservative` / `balanced` / `aggressive`）、可选 `devices` | 快速调节整体并发倍率与可用设备列表 |
| 第 3 层（专家覆写） | 显式设置 `quotas.{search,model,compute,exclusive}`、`clock_budget`、`max_staleness` | 精细隔离 Worker/Target 模型池、计算槽位与双时钟超时 |

三种 `profile` 系数分别为：`conservative`（`0.5`）、`balanced`（`1.0`）与 `aggressive`（`1.5`）。第 3 层完整示例：

```yaml
loop:
  max_attempts: 8
  run_seed: 42
  budget:
    price_file: config/model_prices.yaml
    token_limit: 2000000
    cost_limit: 50.0
  scheduling:
    parallelism: 4
    profile: balanced
    max_staleness: 2
    clock_budget:
      wall_timeout_sec: 1800
      working_timeout_sec: 600
      acquire_timeout_sec: 120
      teardown_timeout_sec: 30
    quotas:
      search:
        frontier: 4
      model:
        worker_limit: 4
        target_limit: 8
        aimd_enabled: true
        base_backoff_sec: 0.5
        max_backoff_sec: 30.0
      compute:
        slots: 4
        cpu_cores: 2
        memory_mb: 4096
      exclusive:
        devices: ["0", "1"]
```

- `working_timeout_sec` 仅在活跃运行（`Running/Active`）走表，排队、429 退避、让槽与收尾时暂停；`wall_timeout_sec` 兜底总墙钟延迟。
- 设为 `null` 可取消 `working_timeout_sec` 上限；`acquire_timeout_sec` 与 `teardown_timeout_sec` 保护资源申请与清理阶段不挂死。
- 若使用本地模型网关，可在顶层配置 `broker.max_calls` 限定每题调用上限。

### 2. 配置冻结模型报价表

报价文件按 `loop.budget.price_file` → 环境变量 `CORSI_PRICES_FILE` → `${XDG_CONFIG_HOME:-~/.config}/corsi/model_prices.yaml` 的顺序查找，并在首次加载时冻结保存到运行目录的 `preparation/prices.yaml`（中断恢复沿用已冻结字节）。

复制 `corsi/substrate/model/model_prices.example.yaml` 并按渠道和模型填写单价（单位固定为 `per_million_tokens`，单价使用非负十进制字符串，未知填 `null`）：

```yaml
unit: per_million_tokens
providers:
  openai:
    models:
      gpt-4o-mini:
        currency: USD
        pricing:
          mode: fixed
          rates:
            input: "0.15"
            cache_read: "0.075"
            cache_write: null
            output: "0.60"
```

分档计价（`mode: request_tier`）规则与校验要求见[模型报价规范](../../reference/model-pricing.md)。

### 3. 预检配置

```sh
corsi agent plan --config my-experiment.yaml
corsi doctor --config my-experiment.yaml --components
```

未知字段、非法非正数、`max_backoff_sec < base_backoff_sec` 或重复报价键均在准备期直接报错拒绝。

## 验证成功

运行后执行 `corsi report --output <run-dir> --format json` 核对三项信息：

- `usage` 与成本汇总按 Target 与 Worker 分离计量，且无重复累计。
- 缺少回执或单价为 `null` 时，成本标记为不完整/未知，绝不伪造为 `0`。
- 遇 429 限流时任务进入 `Suspended` 退避而非因 `working_limit` 误超时；出现 `InfeasibleRequestError` 时检查 `quotas.exclusive.devices` 与宿主机可用资源。

## 相关参考

- [运行身份、调度、租约与恢复](../../explanation/execution-and-recovery.md)
- [实验配置参考](../../reference/experiment-config.md)
- [模型报价规范](../../reference/model-pricing.md)
- [在轮次之间修改运行配置](../operations/hotfix-config.md)
