# SWE-bench Verified：单 Skill 先导配方

### 直接优化 JiuwenSwarm 原生源码

[Normal 原生提示配方](jiuwenswarm-native-normal-arm64.yaml)用 AHE 更新候选版本的 JiuwenSwarm Python 文件。基线和候选都由 Runtime 自行组装系统消息，使用原生评测模式。CO-RSI 不安装系统消息替换回调，也不注入 `repository_repair`。源码产物独立打包，不会写回产品安装目录。

使用 `backend: jiuwenswarm-source`、`resources: text` 和空的 `system_prompt: ''`。这里的 `text` 沿用源码后端的仅源码配置。选择 `workspace_transport: agentos`，将下表中的相对路径加上 `sources/jiuwenswarm/jiuwenswarm/` 前缀，同时填写到 `target.components.code` 和 `scope.modules`。

| source_layout | workspace_mode | 可编辑文件 |
| --- | --- | --- |
| `native-normal` | `normal` | `agents/harness/minimal/prompt.py` |
| `native-code` | `code` | `agents/harness/code/prompt/code_prompt_builder.py` |

Normal 配方在候选 Train 评测前运行 `JiuwenNativePromptFilter`。它复用 AHE 的作用域、语法、去重与变更清单校验，再比较 Python AST。仅允许修改 `SYSTEM_PROMPT`、`BASH_DESCRIPTION`、`READ_FILE_DESCRIPTION` 和 `READ_FILE_LIMIT_DESCRIPTION` 四个字符串常量。每项不得超过初始版本字符数的 130%，须保留格式化占位符、转换和格式说明。仅调整排版、恢复已有版本、引入 SWE-bench 标记、实例 ID 或训练仓库名称的候选会被拒绝。仓库名从 Train 的实例 ID 提取，关键词检查可能误判同名工具，也无法识别所有语义上的过拟合。

拒绝记录为 `rejected_filter`，保留父本并跳过候选评测。诊断和生成候选已发生的开销仍计入预算。Code 配置只开放系统提示构建文件。切换到 Code 时需同步更新优化目标和 `required_entries`，并改用通用的 `corsi.algorithm.ahe.operators.filter.ahe_manifest_filter.AHEManifestFilter`。Normal 专用过滤器不适用 Code 的函数式提示构建逻辑。

示例使用一体机私有的 `source_environment`。在其他机器上请换成已准备好的同版本源码环境，确保存在所选文件，且 Broker 能挂载该环境的 `artifacts` 目录。测试标记和验证用的候选不属于正式基线。

### 使用独立 Prompt 和 Skill 的启动方式

已有配方默认使用 CLI 的 `--run-json` 和 Code 模式，保留七工具白名单。要在仓库容器内复现 AgentOS 发起的单次对话，在现有 `target.runtime` 下加入以下两项，保留 `container_image`、`model_only_network: true`、`trusted_model_gateway: true` 和 `prompt_profile: native`。

```yaml
workspace_transport: agentos
workspace_mode: normal  # 可改为 code，省略此项时默认 code
```

适配器通过 Jiuwen 的进程内 Runtime 客户端调用 `chat.send`，每题新建会话，仅信任当前仓库目录。这里没有 ACP 连接，也不会加载外部 AgentOS 服务的会话、插件或配置。独立的 `normal` 使用 MinimalAdapter，`code` 对应 `agent.code.normal`。两者都使用 Jiuwen 评测模式的原生工具，不传 CLI 的自定义 Agent 和逐工具权限覆盖。

普通后端使用 `jiuwenswarm` 和 `swebench_resources`，源码后端使用 `jiuwenswarm-source` 和 `swebench_source`。两者共用候选的 `prompts/system.md` 和所选 `skills/<name>/SKILL.md`。优化 Prompt 和 Skill 时，在组件声明和算法的可编辑范围中同时选中 `prompt`、`skill`。仅选中 Skill 的配方仍固定 Prompt。

在 AgentOS 两种模式下，每次模型调用前，适配器用候选 Prompt 和所选 Skill 正文完整替换唯一的首条系统消息，保留用户任务、工具定义和历史。候选须自行提供需要的行为指令。仅改变原生系统提示拼装结果的源码修改会被覆盖。早期 AgentOS 试验将候选放在用户输入前缀，比较成绩时请重新跑同版本基线。CLI 继续通过自定义 Agent 传递候选指令。

运行期仓库测试依赖由 Agent 镜像提供，官方判分镜像独立。更新适配器后需用对应源码重新构建运行镜像。

[SWE-bench 官方数据指南](https://github.com/SWE-bench/SWE-bench/blob/main/docs/guides/datasets.md)将 Verified 定义为 500 道经人工核查的实例，数据集只有官方 `test` split。[官方 Hugging Face 数据集](https://huggingface.co/datasets/SWE-bench/SWE-bench_Verified)的接入版本固定在提交 `78f471bf655a3137b2e8a75af1501690ec009ec3`；`data/test-00000-of-00001.parquet` 的 SHA-256 为 `030cfd7f2a704c4c0226e7f104c725a3b41230b1d3517f9c915ad7ea5be3fa25`。文件来源及摘要登记在 `corsi/adapters/benchmark/swebench/assets/verified_source.json`。

`benchmark.use: swebench` 搭配 `source: swebench_verified_v1`，沿用已有 Git 工作区准备、可信补丁交接及 SWE-bench 4.1.0 官方评分器。数据准备下载约 6.3 MB 的 Parquet 并校验摘要，选中题目仍需获取固定基础提交；评分需要 Linux、Docker 和 SWE-bench 4.1.0。运行前准备绝对路径的 `CORSI_SWEBENCH_WORKSPACE_ARTIFACTS` 存储目录及[常规环境](README.md#快速开始)。

## 在 ARM64 上使用预装镜像

[ARM64 单轮配方](jiuwenswarm-verified-skill-arm64.yaml) 使用 JiuwenSwarm 单轨迹和 Component RCA，只允许修改 `repository_repair`。Train、Val、Test 各取一题，最多尝试一次。Gate 要求严格提升，父本已经通过唯一一道 Val 题时，候选即使也通过也不会晋级。查看各阶段是否完成时，请把 Gate 拒绝和基础设施异常分开。单题结果只用于验证链路。

准备好下列环境后，从仓库根目录检查配置。

- 在 Linux ARM64 上准备 Docker、SWE-bench 4.1.0、PyArrow、CO-RSI 框架镜像和可信的 JiuwenSwarm ARM64 任务镜像。示例使用 `corsi-jiuwenswarm:arm64`，可换成实际的本地引用。自动 Broker 要求该引用在 `CORSI_TRUSTED_TASK_IMAGES` 中。只允许已核验的任务镜像。
- 按[模型环境](../../.env.example)设置 `MODEL_NAME`、`WORKER_MODEL_NAME`、`OPENAI_API_KEY` 和 `OPENAI_BASE_URL`。Target 与 Worker 共享一体机的 Chat Completions 服务，地址需要从网关容器和控制器都可访问。Target 超时 540 秒，执行超时 600 秒，调用和轮次保护上限均为 512。
- 在 `evaluation.benchmark.config.local_images` 中设置 `arch: arm64`、`namespace` 和 `tag`。本机需预装至少三份匹配的 Linux ARM64 实例镜像。镜像名为 `<namespace>/sweb.eval.arm64.<转换后的实例 ID>:<tag>`，将实例 ID 转为小写并把 `__` 替换成 `_1776_`。镜像内的 `/testbed` 应对应题目基线提交，Python 和测试依赖应已就绪。离线使用还需预缓存 Verified 数据、Git 工作区和官方 harness 生成测试脚本所需的依赖文件。

```sh
export CORSI_TRUSTED_TASK_IMAGES=corsi-jiuwenswarm:arm64
uv run corsi doctor --config examples/swebench/jiuwenswarm-verified-skill-arm64.yaml --components
uv run corsi run --config examples/swebench/jiuwenswarm-verified-skill-arm64.yaml \
  --output local_runs/swebench/verified-skill-arm64 --audit-final
```

未指定 `instances` 时，先取 Verified 与本地可用镜像的交集，再按下节的规则划分。可用镜像集合变化可能改变下一次抽样。复现时请保存清单和镜像 ID。显式指定的成员不会自动替换。镜像不足、缺失或准备后被换标会导致报错。

本地模式沿用官方测试和报告，跳过预装环境已完成的 Conda 激活及可编辑安装，设置 `PYTHONPATH=/testbed`，并禁用评分容器网络。检查评分工件中的 `image.key`、`image.id` 和 `resolved`。本地模式使用独立评分身份。省略整个 `local_images` 字段即可沿用官方默认 CLI 和原有抽样范围。

## 本地 Train/Val/Test 划分

示例 [单 Skill 配方](jiuwenswarm-verified-skill-smoke.yaml)采用 `seed: 42` 与 `counts: {train: 2, val: 1, test: 1}`。不提供 `instances` 时，适配器按 `SHA-256("<seed>:<instance_id>")` 对固定版本的 500 个 ID 排序，再按 Train、Val、Test 顺序取所需数量。生成的 `dataset/manifest.json` 记录实际成员和工作区工件，运行归档保存该身份。选中 ID 必须唯一，且总数不超过 500。

需要人工指定成员时，添加 `instances: {train: [...], val: [...], test: [...]}`；三组列表的长度须分别等于 `counts`，各组 ID 不能重复，未知 ID 会在数据准备时失败。数据源摘要、成员划分、seed、评分器版本和模型设置应一起记录。配方只允许优化 `skills/repository_repair/SKILL.md`。

```sh
uv run corsi doctor --config examples/swebench/jiuwenswarm-verified-skill-smoke.yaml --components
uv run corsi run --config examples/swebench/jiuwenswarm-verified-skill-smoke.yaml \
  --output local_runs/swebench/verified-skill-smoke --audit-final
```

这里的 Train/Val/Test 是从官方 `test` 数据集中建立的**本地研究划分**，其 Test 分数不是标准 500 题 Verified 榜单分数。要与公开榜单比较，应使用与开发集不重叠的训练来源，并让 Verified 的 500 题全部只作为最终 Test；该配置会准备大量 Git 工作区和 Docker 镜像，需另行规划资源。官方仓库采用 MIT 许可证；Hugging Face 数据卡当前没有单独声明 license 字段，题目涉及的上游仓库各有许可证，发布或再分发时需逐一核对。

### ARM64 原生 Normal 评测

使用 `jiuwenswarm-native-normal-arm64.yaml` 或 `jiuwenswarm-autosaddler-normal-arm64.yaml` 前，将 `source_environment` 替换为已准备的 JiuwenSwarm 源码环境目录。源码检出模式下，自动 Broker 优先使用预装的 `corsi-runtime/jiuwenswarm:<源码摘要前32位>-linux-arm64`，校验镜像架构、发布版本与完整源码摘要。缺少该标签时沿用 amd64 构建路径。

`workspace_transport: agentos` 在任务容器内调用 Runtime，`source_layout: native-normal` 保留原生系统消息。默认 CLI 路径继续可用。AutoSaddler 示例要求 84 道可用实例，按 60/12/12 划分训练、验证和测试。训练集按种子 42 打乱，五轮各取 12 道。每轮可用同一批题复测候选。配置中的 `max_turns: 2147483647` 在原生模式下省略 CLI 轮数参数，仍受任务超时和 Runtime 自身限制。

JiuwenSwarm 目标使用受信 Chat 网关时，网关对可重试的 HTTP 429 最多追加七次请求，依次等待 2、4、8、16、30、30、30 秒。每次仍占用调用额度。只有后续同一请求取得有效用量时才允许恢复判分，缺失的用量仍如实记录。Worker 不启用此策略。
