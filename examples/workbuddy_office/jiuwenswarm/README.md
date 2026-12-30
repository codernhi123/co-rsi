# JiuwenSwarm × WorkBuddy-Bench Office（实验性）

用 [baseline.yaml](baseline.yaml) 测初始系统提示词，用 [gepa.yaml](gepa.yaml) 测一次 GEPA 尝试后选中的版本。两者都用原生 `target.backend: jiuwenswarm`，不需要自己实现 `sandbox_agent` 的 `/opt/agent/run`。

## 从完整仓库构建镜像

先按 [Office 共用准备步骤](../README.md#准备宿主和数据) 安装宿主依赖、确认 Docker 和数据来源。使用与源码匹配的 CO-RSI，在 **仓库根目录** 用支持 BuildKit 的 Docker 构建 Linux amd64 镜像：

```sh
docker build --platform linux/amd64 -f examples/workbuddy_office/jiuwenswarm/Dockerfile -t corsi-jiuwenswarm-office:local .
```

[Dockerfile](Dockerfile) 从构建上下文复制 `corsi/`，准备锁定的 JiuwenSwarm 环境、运行入口和办公工具。仅有 `workbuddy_office` 示例包无法构建。构建需要下载镜像、源码和依赖，不需要模型密钥。最后的[断网探针](probe.py) 用两份提示词检查 SDK 发出的请求、题目和工具，不验证真实模型或评分。若改镜像标签，同步修改两个 YAML 的 `evaluation.benchmark.config.image`。

每题由 `/opt/jiuwenswarm/run-sandbox` 读取 `/workspace/instruction.md` 和当前候选的 `/workspace/prompts/system.md`，在临时 HOME 中运行 `agent.code.normal`，关闭跨题记忆和内部自演进。评分读取完整工作区快照；进程成功退出不代表交付文件通过规则测试。

## 配置宿主模型和受控出口

选择支持工具调用的 OpenAI 兼容 Chat Completions 服务。以下为同一服务供 Target 和 LiteAgent Worker 使用的示例；先通过宿主密钥管理注入 `OPENAI_API_KEY`，再替换模型名和地址：

```sh
export OPENAI_BASE_URL=https://api.openai.com/v1
export MODEL_NAME='替换为可用的模型名'
export WORKER_MODEL_NAME="$MODEL_NAME"  # 仅 GEPA 需要，可另选模型
```

两份 YAML 只需在 `target.runtime` 指定 `max_calls: 32`。仅访问模型网关时无需配置 `allowed_domains`，默认空列表。通用沙箱入口默认为 `agent_argv: [/opt/jiuwenswarm/run-sandbox]`，单次命令 `timeout: 600`（秒）。使用其他镜像时可按实际入口覆盖这两个字段，例如：

```yaml
target:
  kind: agent
  backend: jiuwenswarm
  runtime:
    max_calls: 32
    agent_argv: [/opt/jiuwenswarm/run-sandbox]
    timeout: 600
```

确认 Docker 容器可达宿主的受控出口。后端固定使用 `egress-gateway`，向容器注入代理地址、短期令牌和 `OPENAI_MODEL`（来自宿主 `MODEL_NAME`）。不要把上游密钥写入镜像、YAML 或候选，也不要照搬自备 Agent 的网络或交付字段。GEPA 另由宿主 LiteAgent 修改提示词，不在题目容器内运行。

## 冻结方案后分别审计

两个配置都用 `mode: evolution`、`seed: 0`，按类别划分 train/val/test 为 30/10/10。先核对计划，保持数据、初始提示词、镜像、Target 模型、调用上限和评分口径一致。`plan` 不执行真实评分，也不验证模型连通性。

```sh
corsi plan --config examples/workbuddy_office/jiuwenswarm/baseline.yaml
corsi plan --config examples/workbuddy_office/jiuwenswarm/gepa.yaml
```

只用 train/val 开发和选参。**先冻结两套配置，再做以下两次独立评估**，不要根据基线 test 结果改变 GEPA 配置。使用两个新的空目录，先完成两次运行再查看报告。

```sh
corsi evaluate --config examples/workbuddy_office/jiuwenswarm/baseline.yaml --output runs/office-jiuwen-baseline
corsi run --config examples/workbuddy_office/jiuwenswarm/gepa.yaml --output runs/office-jiuwen-gepa --audit-final
corsi report --output runs/office-jiuwen-baseline
corsi report --output runs/office-jiuwen-gepa
```

`evaluate` 直接测初始版本的 10 道 test 题（`max_attempts: 0`）。GEPA 只可编辑 `prompt`，最多尝试一次；`--audit-final` 对符合条件的最终选中版本做独立 test 审计，选中的仍可能是初始版本。核对运行状态、实际选中版本、审计完成标志 `final_complete` 和失败记录。只比较两边相同 10 题的 `rules_score`，不要用验证分或 `eval50.yaml` 的 50 题成绩替代。若已用全量结果或 test 反馈调参，就不能声称这批测试题未见。

## 费用与限制

每题每次评估运行一次，评分超时 600 秒。两份示例显式使用 `variant: rule`，只算官方规则通过率，不含模型裁判。如改用默认综合评分，先[配置独立裁判](../README.md#评分费用与限制)，比较 `composite_score` 并另计裁判调用。`max_calls: 32` 限制单次候选执行的网关调用，不是总费用上限。GEPA 的训练、验证、最终审计和 Worker 都可能产生费用；一次尝试不保证提升，单次测量也不能排除模型波动。运行前在服务端设置预算，另预留逐题镜像、快照和容器资源。准备失败、网关拒绝或评分超时应单独排查，不要据此判断提示词优劣。
