# 使用 Meta Agent 监视实验

本指南说明如何在原实验外启动独立 Meta Agent 监视进程，周期性读取已提交进度并在触发停滞、超时或平台期条件后提交受限热修复修订。

## 适用场景与前置条件

- 适用：长时间演进运行需要在轮间自动巡检异常并应用白名单范围内的小幅配置修订（原实验当前轮和已固定结果不变）。
- 不适用：手动修改下一轮配置见 [在轮次之间修改运行配置](hotfix-config.md)。
- 前置条件：原实验已准备并启动；为监视进程准备独立工作目录、`meta.yaml` 配置及独立诊断 Worker 模型凭据。

## 局部 prompt 修复

使用 `default` 串行编排的新运行可显式选择 `orchestrator.operators.optimize: {use: meta_prompt_repair, config: {repair: null}}`，并在 meta 配置中授权：

```yaml
allow:
  orchestrator.operators.optimize.config.repair:
    type: prompt
    group: prompt
    max_chars: 300
```

外层额外读取保留版本的 `prompts/system.md` 和最近 Train 的公开输入、回答与评分。模型只提交一个唯一匹配的段落替换（sha256、old_text、new_text）；每段最多 300 字符且不能换行。原文件摘要或原文不匹配时拒绝。控制器通过已有热修复入口交给下一轮 Optimize，修改仍须经过 Scope、Filter 和 Gate。验证/Test 输入与参考答案不进入诊断。

这个 Optimize 仅消费外层提案，不自主调用模型修改候选；没有提案时保持不变。不能把已有运行的其他 Optimize 实现热切换成它。它用于验证和运行外层提案驱动的 prompt 修复，数值调参可继续使用原 Optimize。

默认不启用。先准备运行并自行启动原实验，再指定独立工作目录和配置。以下命令中的路径均需替换为本机路径：

```sh
corsi meta-agent tick --output /runs/my-experiment --workspace /monitor/my-experiment --config meta.yaml
corsi meta-agent status --output /runs/my-experiment --workspace /monitor/my-experiment --config meta.yaml
corsi meta-agent monitor --output /runs/my-experiment --workspace /monitor/my-experiment --config meta.yaml
```

`tick` 巡检一次，`monitor` 持续巡检，Ctrl+C 只停止监视。后台运行由用户的进程管理器负责。不会自动重启、恢复或回滚原实验。已终止运行只做一次诊断并保存经验，不提交修订。

```yaml
metric: score
# 群体游戏例如 collector.score，必须对应已有正式保留成绩。
direction: maximize
min_improvement: 0.01
interval: 300
stall_seconds: 1800
plateau_rounds: 5
observe_rounds: 3
queued_seconds: 1800
allow:
  loop.stage_timeout:
    group: stage-timeout
    min: 10
    max: 300
    max_relative: 0.2
    step: 1
diagnosis:
  timeout: 120
  token_limit: 4096
  worker:
    provider: openai
    model_name: YOUR_MODEL
    client:
      module: corsi.substrate.metering.model_client
      name: AgentCoreClient
      config:
        model: YOUR_MODEL
        client_provider: OpenAI
        api_base: https://YOUR_PROVIDER/v1
        api_key_env: META_AGENT_API_KEY
        timeout: 60
        max_tokens: 1024
```

凭据通过环境变量提供，不写入 YAML。诊断费用单独计量，诊断 request、reply 和 usage 留在监视工作目录的 diagnoses 中。token_limit 是框架单次软预算，回复同时受 max_tokens 限制；超时由独立受管进程执行。输入摘要过大或信息不完整时记录失败，不自动扩大预算。

`metric` 可用普通名（例如 `score`）或角色限定名（例如 `collector.score`）。普通名只在能唯一确定角色时解析；多个角色共享该指标时必须指定角色。正式基线或曲线已经存在后，无法解析的名称会记录为 `evidence_unavailable`，不会静默等待一个无法完成的观察窗口。

每个字段须明确授权、组别和绝对上下限。只支持 `loop.stage_timeout`、`loop.stage_overrides.<stage>.timeout`、`loop.max_retries`、`loop.scheduling.parallelism`、`loop.scheduling.quotas.search.frontier`、`loop.scheduling.quotas.compute.slots`、`loop.scheduling.quotas.model.worker_limit`、`loop.scheduling.quotas.model.target_limit`、`loop.scheduling.clock_budget.working_timeout_sec`、`loop.scheduling.clock_budget.wall_timeout_sec`、`orchestrator.operators.rollout.config.batch_size` / `num_samples`（需原实现确实支持）。禁止修改算法、源码、目标、Benchmark、评分与 Gate、Scope、总预算和凭据。每次最多两个有效叶子字段，必须同组，默认幅度至多 20%；整数须显式声明 step，允许一个离散步长（如重试 0→1）。

模型提案的 patch 可写为 `{"loop":{"max_retries":1}}`，也可写为 `{"loop.max_retries":1}`；扁平写法仅允许已授权的完整参数名，不能与嵌套写法混用。

`queued` 仅表示请求已提交；归档确认下一轮消费后才变为 `applied`。观察窗口内不叠加修改；窗口结束写 improved、regressed 或 inconclusive。出现新异常时进入 repair_blocked，留存证据并停止进一步修改。人工热修复会中断当前效果归因；人工请求尚在排队时不叠加自动修订，采用后先等待观察窗口。没有合适的正式保留成绩、评估条件不可确认或实验提前结束时，不宣称修复有效。

异常诊断允许实验继续执行中间阶段；若其间有正常完成的轮次，则重新观察，不提交过时提案。失败按所属轮次固定的配置修订归因：修复前轮次的失败不会被当作修复后的新异常；失败归属不明时停止叠加修改。

监视起点之前的历史失败不重复触发诊断。合法长调用未超过其声明期限，不算卡死。经验文件 event-*.json 只追加，保留假设、配置差异、请求 revision、采用轮次及观察结果，重启从这些记录恢复并核对热修复请求。不要删除经验目录来“重试”未确认的请求；一个实验绑定一个工作区，换工作区需先人工处理旧绑定。策略配置变更须使用新的工作区并明确处置绑定，防止自动扩大权限。
