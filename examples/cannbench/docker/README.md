# CANNBench 完整链路运行镜像

## 固定 Jiuwen 后端的流结束检查

`patch_stream_eof.py` 可在启动前为固定版本的 Jiuwen OpenAI 接收器安装 EOF 检查。它只接受已核对的 `OpenAIModelClient.stream` 代码结构；版本不匹配会拒绝，不静默修改未知实现。对没有显式 finish_reason 就结束的响应抛出 RemoteProtocolError，由后端现有错误路径处理，避免将半截工具参数或只有思考的响应当作正常结束。usage 可选，正常 stop/tool_calls 之后的 usage-only 帧不会抹掉结束状态；length 等明确终止原因仍由原后端处理。

脚本参数是镜像内已经核对的接收器源码路径。可加 `--agent-source` 指定已核对的 ReActAgent 源码，延迟单次模型调用的正文/思考输出直到完整响应校验成功；失败调用的部分输出丢弃，使后端现有最多三次瞬态重试保持可用，避免重复发布正文或执行半截工具。模型帧仍实时进入原有超时与异常检测器，工具执行仍由原有成功调用边界控制。另可加 `--retry-source` 指定固定版本的异常检测 Rail，在成功模型调用后重置瞬态重试计数，防止较早已恢复的请求耗尽整个长会话的重试额度；连续失败仍最多重试三次，不修改供应商错误分类。该补丁仅用于本实验每进程单会话的 CLI，不声明共享 Rail 实例的多会话隔离。此选项会延迟实时文字显示，不改变已完成阶段、父本选择或正式评估。当前实验只在新容器的 bootstrap 中显式调用，不修改已有运行或宿主全局依赖。验证包含真实 SDK 对本地 SSE 服务的正常响应与无终止 EOF 对照；真实网关的具体中断原因仍需按运行记录核查，不能从缺少 usage 推断 token 耗尽。

## 核内微探针执行镜像

核内最小探针和消融工程由平台在**验证机**的独立容器中执行，不在编码 Agent 容器中执行。管理员需在验证机准备与 950DT/驱动匹配、包含 CANN 编译工具链、CMake、Python3 和 torch_npu 的开发镜像。默认标签为 `corsi-cannbench-probe:local`，可通过 profiling policy 的 `experiment_image` 指定已安装镜像；探针不会自动拉取或安装镜像。

可使用本目录 `probe.Dockerfile`，以验证机已有的获准开发镜像为 `BASE_IMAGE` 构建该标签。基础镜像必须包含 `/usr/local/Ascend/ascend-toolkit/set_env.sh`。平台固定映射所选 `/dev/davinciN`、必要管理设备及只读 driver；以 UID 10001 执行，关闭网络、禁用 capabilities、限制内存/CPU/进程数，只开放本次源码和结果目录。平台现有 SSH 与评分锁负责调度；不向探针挂载服务器数据、凭据或 Docker socket。缺少镜像、Docker、设备权限或 SDK 时，接口返回 `NO_VERDICT` 和不可用原因，不退回宿主直接执行。

镜像：`corsi-cannbench-runtime:local`。平台和通用产物 WorkSwarm Agent 在同一镜像内运行：平台以 root 管理归档和 SSH 评分，Agent 以 UID 10001 交付源码。无需嵌套 Docker，也不挂 Docker socket。正式编译、精度和 NPU 性能评测仍使用 verifier.example.invalid 的既有 venv。

## 挂载与权限

Compose 只读挂载平台源码、官方用例和准备好的 950DT 知识包。Diagnose 和 Optimize 使用通用产物算子，各自启动 UID 10001 的独立 WorkSwarm 会话。任务文件和完整知识包冻结到只读 context。平台在私有目录读取 `config.yaml` 及 `.env`，启动时复制到容器内 Agent home。验证机密码留在平台环境。知识准备见[资源说明](../../examples/cannbench/RESOURCES.md)。

启动入口确保 Agent 的 `.jiuwenswarm` 与 `agent` 日志目录归 UID 10001 且权限为 0700，兼容旧镜像中归 root 的目录。模型连接字段中的 `${NAME}` 从 Agent 私有配置目录的 `.env` 解析到权限为 0600 的运行时配置副本；不从平台验证机环境取值，也不修改宿主只读配置。

运行归档在 Linux 命名卷 `corsi-cannbench_runs`，避免 Windows bind mount 的快照硬链接和权限问题。平台 runs 目录为 0700；临时交付目录按轮次交给 Agent。Agent 启动 wrapper 使用独立 UID 并清空继承环境，再加载自己的模型配置。启动前探测 UID、验证机密码是否被继承、平台进程环境是否可读；不通过则不启动 Agent。

镜像仅保留平台必需的 CHOWN/DAC_OVERRIDE/SETUID/SETGID/KILL capabilities，启用 no-new-privileges；Agent 降权后不保留这些权限。这是正常任务的权限分离，不是任意恶意内核的强隔离保证。

## 实验配置与恢复

初始产物为 `INITIAL_PROJECT` 指定的源码 tar.gz（不是 wheel），选题由 OPERATOR 指定；MAX_ATTEMPTS、AGENT_TIMEOUT、AGENT_MODEL 控制调优。DIAGNOSIS_MODEL 省略时继承 AGENT_MODEL，DIAGNOSIS_TIMEOUT 默认 1800 秒；诊断和实现始终为独立会话。RUN_NAME 每次新实验用新名字；保留相同名字用于恢复，不能覆盖已有运行。已有单 Agent 运行不迁移为双 Agent。

实验结果保存在 Docker 命名卷中。在容器内，`/work/runs/<RUN_NAME>` 保存该实验的记录，`/work/runs/<RUN_NAME>-selected` 保存最终选中的算子源码。恢复时使用原来的命名卷、实验名、镜像、代码、知识卡和模型配置。

要从单个算子的准备和评分开始，请看[基础算子案例](../../examples/cannbench/README.md)。

## 角色与优化范围

当前完整源码调优使用 CANNBot 分析与实现角色，通用编排器负责阶段、并行分支和准入。具体任务边界与工具映射见 `examples/cannbench/task/CANNBOT.md`；旧 brief 演进的 cannforge 入口保持独立，不代表当前双阶段指令。

## 每轮经验与下一轮读取

启用 `CORSI_EXPERIENCE_ENABLED=1` 后，使用现有模型配置的默认模型，在每轮终态后通过平台 ModelCalls 生成短经验，独立记录用量。设为 `0` 可保持旧六步行为。经验模型没有文件/构建/评分工具，失败时记录结构化事实摘要，原评分和接纳决定不变。

同一实验目录下 `experience/history.jsonl`、`experience/HISTORY.md` 汇总全部轮次，包括被拒绝、失败和无变更；原始依据保存在 `experience/attempt-N-input.json`，正式记录是 Archive 的 `experience_recorded`。恢复不会重复条目，历史文件丢失可从归档重建。所有文件均位于既有 runs 命名卷。

通用 Agent 通过受管上下文获得公开历史和经验摘要；实施阶段同时获得诊断报告。默认不提供旧专用 query_history 工具。历史不放在源码快照中，拒绝候选后仍可用于后续探索。当前范围为同一运行，不自动合并其他实验。

其他 benchmark 可在 Recipe 顶层配置同一能力：

```yaml
experience:
  operator:
    use: model_summary # 或 facts_only（不需要 model）
  timeout: 60
  model:
    provider: OpenAI
    model_name: your-model
    client:
      module: corsi.substrate.metering.model_client
      name: AgentCoreClient
      config:
        model: your-model
        client_provider: OpenAI
        api_base: https://your-provider.example/v1
        api_key_env: EXPERIENCE_API_KEY
```

通用 Diagnose/Optimize 适配器通过 `ctx.experiences` 消费历史；自定义适配器需要显式使用该字段。CANNBench CLI 也接受 `--experience-config` 指向上述 experience 内容的 YAML 文件。

## 已执行的真实完整链路

2026-11-09，镜像 `corsi-cannbench-runtime:local` 运行完整 CLI，选取 `level1/exp`，真实 Workswarm 交付源码后由 verifier.example.invalid 的既有 venv 自动编译、校验和测量。父本 Gate 分数 56.8078738561，候选 56.9870161949，候选 20/20 正确；评分增益约 0.315%，低于默认 1.5% 门槛，因此终态 `rejected_gate` 并导出原父本。最终导出 17 个源码项目文件已逐字节核对。

实验名 `exp-container-real-20261109-03`，完整归档在命名卷 `corsi-cannbench_runs`。宿主结果为 `local_runs/container-e2e-03-result.json`，官方候选报告为 `local_runs/container-e2e-03-candidate-grading.json`。最终镜像相关回归 55 项通过。此次证明单轮全链路运行，不代表已获得达到门槛的性能改进。

## SSH 测评的结束证明

远端官方测评和交互探针通过 Linux 子进程监管器执行。监管器按当前调用的剩余预算设置远端截止时间，使用 subreaper 跟踪包括 `setsid()` 在内的子进程；正常退出、超时和取消均先清理后代，再写入与本次 nonce 绑定的结束回执。短探针不会继续沿用测评命令中更长的外层 timeout。

平台读取并持久化结束回执后才允许返回结果；仅 SSH 返回零不能证明整个执行范围结束。缺少回执、身份不匹配或清理未确认仍返回 `remote_execution_uncertain` 并停止该会话的后续探针。超时已确认清理时保留超时失败，不伪造正确性通过。远端须支持 Linux `/proc`、Python 3 和子进程 subreaper；既有运行继续使用冻结实现，新行为只应用于新运行。

## 本地私有配置

复制 examples/cannbench/grading.ssh.example.yaml 为被忽略的 grading.ssh.local.yaml，按本机部署填写连接参数，并将 GRADING_CONFIG 指向该文件。将 examples/cannbench/docker/.env.example 复制为被忽略的 .env 后填写本地挂载路径；示例只有占位值。

验证机账号、认证材料和模型 API key 只保存在本地凭据存储或被忽略的配置中，不写入源码、镜像、受管文档或提交信息。Windows 可用 Export-Clixml 保存 PSCredential，由当前用户加密；按现有平台 password_env 接口在启动时注入。模型配置继续从本地只读挂载。

默认诊断时限30分钟、实现时限40分钟。独立核内探针仍须部署匹配950DT的隔离SDK环境；当前真实试跑尚未验证该沙箱的NPU初始化成功，失败明确返回NO_VERDICT，不降低隔离权限。


## CANNBot 资源与当前角色协议

Dockerfile 增加独立资源构建阶段，按 `cannbot.lock.json` 获取官方仓库、Skill 与知识库，并保留许可证。`prepare_cannbot.py` 构建并验证知识索引；`stage_cannbot_skills.py` 组装可解析相对引用的只读角色目录；`pack_cannbot_index.py` 校准索引元数据但拒绝内容变化。资源在 `/opt/cannbot`，会话不再下载或安装。

修改后需在新仓库根目录构建镜像，再以新 RUN_NAME 启动；正在运行的旧实验不会自动切换。主 Skill 预载、诊断原生 profiling 探针和最终全量正确性回执见[产物流程](../../examples/cannbench/PRODUCT_TUNING.md)。默认保留官方评分。模型私有副本输出上限为65536，GLM-5.4流空闲限时300秒；不修改宿主配置。

可选 `prepare_evaluation_profile.py` 在独立评测目录暴露官方已有 case 分组参数；示例 `grading.batch.example.yaml` 使用4组、每组5例、repeat=3。它不修改运行中的评测器，保持输入恢复、正确性与评分公式。

服务器工作区应位于评测账号的 home 分区。示例使用 `/home/verifier/cannbench_ws`；请按账号与部署位置同步设置 `eval.cwd`、`eval.remote_workdir`、虚拟环境路径及 `TMPDIR`，源码、报告和临时文件均写入该工作区。迁移后使用新运行目录；已有冻结运行不会自动改写。
