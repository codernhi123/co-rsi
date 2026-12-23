---
title: 环境诊断与启动预检规约
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: S
id: S-20-doctor
modules:
- doctor
files:
- corsi/application/doctor.py
- corsi/application/doctor_probes.py
- corsi/application/native_methods.py
- corsi/kernel/dispatch/preflight.py
- tests/unit_tests/doctor/test_probes.py
- tests/system_tests/cli/test_doctor.py
- tests/unit_tests/kernel/test_recipe_input_resources.py
---


# 环境诊断与启动预检规约

本规约定义环境检查的适用条件、结果及副作用边界。doctor 已提供独立 CLI 入口，检查器也接入正式启动预检。检查器供 doctor 与正式启动共同使用；命令参数和退出码归 S-12，配置校验顺序归 S-11，进程结束证明归 S-10。

## 1 范围与输入

检查器根据操作类型、统一输入配置（`--config`，兼容 `--recipe` / `--experiment`）和显式探测选项形成检查计划。`workspace` 目标直接进入 S-11 校验核心；`agent` 目标先在内存生成编译计划与内部 Recipe IR，再使用同一核心。启动 preflight 只执行实际操作需要的检查，不将未选后端作为全局依赖。

没有配置时，主机检查仍运行，配置相关项列为 skip，并提示提供输入。读取已有报告不运行检查器。检查结果反映本次观测；后续实际资源访问失败仍按运行错误处理。

## 2 检查结果与归属

检查器返回操作及检查列表，CLI 按 S-12 计算 exit_code 并编码最终输出。text 和 JSON 使用同一结果；诊断及进度走 stderr。所有输出通道均脱敏，插件输出不能原样转发。

| 层级 | 必需字段及含义 |
| --- | --- |
| 最终结果 | schema_version 表示格式版本；operation 表示检查操作；checks 保存逐项结果；exit_code 由 CLI 汇总 |
| 检查项 | id 为稳定检查标识；status 取 pass/warn/fail/skip/blocked；required 表示本次操作是否必需；reason 解释结论；remediation 给出可执行修复建议；blocked_by 列出依赖检查 ID；evidence 只保存脱敏事实 |

凭据仅展示环境变量名称及是否存在，不输出密钥、原始配置或客户端参数。LiteAgent 的 Broker 容器模式只在调度端检查模型引用，不要求由网关持有的上游密钥和地址变量，也不因调度端缺少 Docker CLI 而失败；process 模式仍检查实际使用的凭据引用。脱敏同时作用于结构化结果、异常、组件诊断及模型费用提示。JSON 模式 stdout 只包含一个可解析结果，发生检查失败时仍保留失败和未执行项。

| 状态 | 含义 | 对操作的影响 |
| --- | --- | --- |
| pass | 本项检查目标已满足 | 允许依赖检查继续 |
| warn | 已知非阻断风险 | 保留警告；strict 和组合错误的退出处理唯一见 S-12 |
| fail | 检查失败 | 阻断依赖工作并保留原因 |
| skip | 不适用或没有请求该探测 | 不作为能力已验证的证明 |
| blocked | 因前置失败无法判断 | 列出依赖；必需项 blocked 在总体判断中按失败处理 |

数据错误不得阻止独立主机检查执行；无法解释配置的检查须明确 blocked。检查结果同时保留原始状态与必需性，不用单一退出码隐藏残留或未确认状态。

## 3 稳定检查目录

以下标识按操作和后端启用。doctor 对本机 Broker 使用 Docker CLI 读取 Engine、容器及镜像信息，并对已运行的服务执行认证就绪查询。其余默认诊断只读取本地信息。

| ID | 检查对象与适用条件 | 检查动作 | 判定结果 |
| --- | --- | --- | --- |
| host.python | 平台、解释器及项目 Python 要求 | 核对平台、版本及所选解释器位置 | 满足为 pass；不支持为 fail，原生 Windows 正式执行提示使用 Linux 容器 |
| process.scope | S-10 平台后端；显式主动选项及启动 preflight | 默认只查后端可用性；主动自检验证完整观测、终止和回收 | 后端可用性检查满足为 pass，不可用为 fail；未请求主动自检为 skip；自检通过为 pass，不完整为 fail 并使组件检查 blocked |
| container.runtime | 所选容器运行时及本地镜像 | 读取静态镜像和运行时信息；仅 --deep 创建并删除测试容器 | 不需要为 skip；必需资源缺失为 fail；未主动验证连接可为 warn；主动验证及清理通过为 pass，失败为 fail |
| config.data | 公共结构、类型、路径及模式 | 委托 S-11 数据校验 | 通过为 pass；失败为 fail，保留字段路径 |
| config.components | 所选组件的方法、参数和能力 | 显式组件检查及启动时，先自检再校验组件 | 默认 skip；前置自检失败为 blocked；组件非法为 fail；通过为 pass |
| data.cache | Experiment 源数据缓存计划 | 按明确的文件清单和 SHA256 检查源文件 | 可用为 pass；离线必需输入缺失或内容不符为 fail；允许在线获取的缺失为 warn；无数据计划为 skip |
| input.resources | S-11 组件声明及框架明确的 target.source 和可选的 target.context | 检查已有输入文件/目录的类型和可读性；目录还需可访问 | 缺失或类型、权限不符为 fail；明确声明无输入为 pass；未声明或未执行组件检查为 skip；计划生成项准备前 skip、准备后检查 |
| model.credentials | 所选服务的凭据引用 | 核对必需变量是否存在，只输出变量名称及存在性 | 存在性检查通过为 pass；必需变量缺失为 fail；未请求模型探测为 skip，不表示服务已验证；显式模型探测通过为 pass，失败为 fail |
| model.prices | 所用费用口径及价格数据 | 按 S-06 核对本次预算所需数据，不以缺失价格冒充零费用 | 完整为 pass；缺项为 warn，即使配置 cost_limit 且没有 token_limit 也不因此阻断；费用降级与有效限额按 S-06 报告 |
| run.directory | 本次目录及恢复输入 | 检查最近存在父目录的写权限、冲突及恢复输入可读性；不创建或试写业务目录 | 满足为 pass；冲突、必需权限不足或恢复输入不可读为 fail |
| agent.backend | 所选 Agent 的解释器、安装、资源及所需能力 | 只查所选后端；需要运行程序时，该项验证会启动程序，不属于默认只读路径 | 未选为 skip；必需资源缺失为 fail；依赖未满足为 blocked；只读检查满足为 pass；未授权的程序验证为 skip |

配置相关检查在没有输入时为 skip，因前置失败无法判断时为 blocked。静态检查与主动探测分别记录状态，通过检查项的 mode=static/active 区分；同一 ID 可以分别保留两种模式。不能用静态 pass 表示主动探测通过。kind=configuration/environment 交给 CLI 判断错误类别，不携带退出码映射。

doctor 选择 Broker Task 时用 `broker.readiness` 报告本机 Broker 是否通过认证及能力检查、执行时能否自动准备或是否需要人工处理。就绪检查读取 Docker Engine 和已有服务状态。镜像构建、拉取和服务启动由执行命令触发。支持认证就绪接口的外部 Broker 返回协议、能力和模型调用限额，宿主核对所选 Task 的要求。缺少派发前限额或所需能力的旧外部 Broker 需要升级。SWE-bench 双轨迹配方使用在线 DSH 参考时，`broker.dsh_reference` 单独核对参考侧的本机 Messages 配置与调用上限，或检查显式外部 Broker 的认证、能力和调用上限。

### 3.1 输入资源的检查依据

输入资源检查只接受 S-11 的组件声明和框架拥有的明确路径，不递归按 train、val、test、manifest 等字段名猜测路径。组件字段含义由组件决定。文件须存在、为普通文件且可读；目录须存在、类型正确且可读和可访问。失败输出完整配置位置、期望资源类型和原因，不输出文件内容。未声明资源的组件逐项标为 skip，不能将其他检查的 pass 当作这些输入已验证。

**后端字段按组件契约解释。** 原生后端检查当前仅解释 `SnapshotHarness` 和 `AgentClient` 的 `config`。普通插件中的 `environment`、`source_dir`、`python_executable`、`backend` 或 `container_image` 仍由插件定义，不能仅因同名就按原生后端检查。

Broker Task 的模型密钥和地址由网关持有。使用本机 Broker 时，doctor 核对宿主模型变量以及 Docker Engine 和 Broker 的就绪状态。使用外部 Broker 时，调度端检查模型引用和 Broker 认证配置。JiuwenSwarm 在宿主执行时，`agent.backend` 检查其独立环境元数据、路径和平台。

第三方组件通过 [S-11](S-11-recipe-assembly.md) 的 `input_resources` 声明文件和目录依赖，组件校验负责检查配置语义。未识别的后端检查为 skip，表示未验证。

Experiment 内存准备计划明确列出将生成的资源，按完整字段位置、解析后的绝对路径与类型精确匹配，只有匹配项可以延期检查。当前计划包含 source 目录和 dataset/manifest.json；源缓存继续由 data.cache 检查。适配器不得通过声明“待生成”绕过检查。准备完成后检查实际生成位置；临时目录发布前按计划基准映射到临时位置验证，缺失时保留准备失败证据，不发布为已准备输入。

已建立运行的恢复使用冻结资源，不重新要求原始输入路径存在；input.resources 明确 skip，冻结资源仍由原恢复流程校验。仅完成 Experiment prepare、尚未建立运行时，resume 仍检查准备好的输入。资源检查是本次只读观测，不替代后续使用时的错误处理。

## 4 主动检查与启动交接

默认 doctor 读取配置、资源、缓存、报价和运行目录前置条件。选择本机 Broker 时还执行只读就绪查询。显式选项增加下表中的操作，选项组合时同一检查只执行一次。

| 授权 | 执行动作 | 完成条件 |
| --- | --- | --- |
| --active | 用 S-10 启动最小短命进程 | 证明可观察、可终止、可回收，确认范围为空并完成临时资源清理 |
| --components | 执行最小范围自检、Recipe 组件校验和非侵入式适用环境检查 | 使用 S-11 同一核心，无资源准备；自检失败则组件 blocked |
| --deep | 创建并删除测试容器 | 只使用指定的已有本地镜像；不拉取镜像；删除失败保留残留并报告失败 |
| --probe-model | 先在 stderr 明示可能费用，再发一次最小请求 | 只探测所选服务，不自动重试、不扩展为任务评估 |

`--components` 增加组件契约检查，并沿用默认环境项和 Broker 只读就绪检查。容器 Target 的宿主环境检查只涉及数据、资源和 Broker。独立运行的 JiuwenSwarm Target 或 Worker 使用其自身托管环境，并检查宿主 Linux x86_64 条件。容器创建探测和模型请求分别由 `--deep` 和 `--probe-model` 显式触发。

init/run/prepare 按 [S-11 §3.6](S-11-recipe-assembly.md) 执行强制 preflight，不复用历史 doctor 结果，不自动执行 deep 或 probe-model。组件检查属于可信第三方代码执行；临时进程范围管理不能提供文件或网络沙箱。非零尝试的 AHE 在启动时检查内置 LiteAgent 资源，或检查 `process` 命令编辑器在宿主是否可执行。使用 `container` 时，Broker 在所选镜像中启动编辑命令，命令缺失由容器执行结果报告。 [AHE 预检入口](../../../corsi/application/native_methods.py)

## 5 失败与资源生命周期

主动检查超时或取消后，Runtime 按 S-10 完成终止确认。只有确认终止才能删除本次归属明确的探测资源；清理失败或终止未确认必须报告失败、范围身份及残留，保留诊断，不自动重试可能残留的探测。

检查器不写业务归档。校验失败时实验目录及已有内容保持不变；进入资源准备后的失败证据归 S-12 管理。进程范围与旧执行的复查统一使用 S-10，不因检查器获得业务结果而提前认定进程结束。

## 6 验证与实施边界

验收依据见 [doctor 设计 DOC-V01–DOC-V08（当前设计）](../designs/D-20261114-doctor/design.md)。默认路径应通过文件树及进程、网络、模型调用计数验证只读；主动路径须用真实进程验证终止确认与资源清理。FakeScope 只能验证状态分支，平台支持结论需要对应平台的真实证据。

主动范围自检与组件检查各使用 5 秒期限，清理另有独立的 5 秒窗口。容器探测使用 30 秒期限，--deep 必须配合 --image 指定已有本地镜像。模型探测使用 30 秒期限，最多 16 个输出 token，单次无重试；多个配置引用时使用 --model-ref 显式选择。模型探测首批支持 OpenAI-compatible 服务，其他协议明确报告不支持，不切换服务。

各 Agent 后端按所选解释器可执行性、安装元数据、资源及能力做只读检查。Skill 的流程和模板引用本规约、S-11、S-12 与 Adapter 原有契约，不另设检查协议。
