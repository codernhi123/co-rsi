---
id: S-33-run-control
title: RSI Lab 作业运行与控制规约
type: S
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
updated: '2026-12-29'
modules:
- rsi-lab
files:
- plugins/rsi-lab/tools/rsi_lab_cli.cjs
- corsi/lab/tools/rsi_lab_api.py
- plugins/rsi-lab/tools/rsi_lab_run_tool.py
- corsi/lab/tools/rsi_lab_core.py
- corsi/lab/tools/rsi_lab_records.py
- corsi/lab/static/app.js
- corsi/report/records.py
- corsi/application/experiment_run.py
- tests/unit_tests/plugins/rsi_lab/test_rsi_lab.py
- tests/unit_tests/plugins/rsi_lab/test_external_run_control.py
---

# RSI Lab 作业运行与控制规约

Lab 从用户确认的配置启动新作业，也可显式接管已存在的 CO-RSI 容器。两条路径都在作业记录中建立运行名、目录和执行身份。框架归档维护正式运行身份和业务终态，Lab 负责控制执行并展示最近成功读取的结果。日志与事件协议见 [框架 S-14](S-14-runtime-logging.md)。

## 1. 启动、接管与作业身份

同一工作区由一个 Gateway 写入作业记录。外部 CLI 通过 `plugin.rsi_lab.http` 调用公开路由，Gateway 离线时请求失败。多个客户端可并发提交请求，CLI 输出单个 JSON，成功退出 0，失败非零退出。发生超时或断连时，CLI 返回错误，变更请求只发送一次。

CLI 只接受 `start`、`adopt`、`list`、`detail`、`stop`。`--timeout` 的单位为毫秒，取值为 1 到 2147483647 的整数，默认 180000。动作和超时在连接前校验。客户端仅处理当前请求的对象响应帧。匹配请求的 `payload` 必须是带布尔值 `success` 的对象。

### Lab 启动

`POST /api/start` 使用用户确认的 Experiment 或产物 Recipe。首次准备把生成的 Experiment YAML 挂载路径传给 `--config`，框架在输出目录冻结配置并提交准备输入。标准 Experiment 的 prepare 后进入 Runner 自管的初始化和运行。插件保存运行名、原配置引用、运行目录、镜像及可控制的容器或进程身份。预演返回命令和路径，正式启动须 `confirm=true`，CLI 须显式提供 `--execute --confirm`。Gateway 受理后管理后台流水线。运行中的同名作业与尚未确认退出的执行不得重新启动。模板、Scope 及助手确认版本见 [S-26](S-26-artifact-recipes.md)、[S-30](S-30-harness-base.md)、[S-32](S-32-experiment-assistant.md)。

### 接管已有容器

`POST /api/adopt` 和 `rsi_lab_run action=adopt` 接收工作区 `root` 或 `platform_root`、安全运行名 `name`、容器名或 ID `container` 和容器内目录 `run_dir`。目录须为非根目录的 POSIX 绝对路径，拒绝路径穿越。Lab 读取目录中的正式 CO-RSI 归档及配置身份，或在归档尚未建立时读取含 `run_id` 和 `config` 的准备身份。容器名称前缀、挂载位置和运行中状态均可独立于 Lab 的启动约定。接管读取身份并登记，原容器继续保持原执行状态。

Docker inspect 返回的完整 ID 与容器内目录一起持久化。一个容器只绑定一个运行。名称、已有目录或容器绑定冲突返回 `RUN_CONFLICT`。相同运行名、ID 和目录重试返回 `adopted=false`，新绑定返回 `adopted=true`。成功响应包含 `success`、`name`、`container_id`、`execution`、`adopted`。失败响应含 `success=false`、`code` 和 `error`，包括 `CONTAINER_REQUIRED`、`RUN_DIR_INVALID`、`CONTAINER_NOT_FOUND`、`RUN_IDENTITY_INVALID`、`DOCKER_MISSING` 和 `EXECUTION_UNCERTAIN`。

接管、启动和控制操作经同一进程内的控制锁协调。接管校验通过后在作业锁内重读并原子更新登记，再发布镜像。登记失败时不发布镜像。登记成功后同步镜像发布失败时保留绑定并由后续同步重试。查询、停止、恢复与删除始终使用登记的完整 ID。同名容器重建后须单独接管，旧作业继续指向原 ID。

## 2. 查询、停止与中断

独立版未指定 `--root` 时，实验记录默认选择「全部项目」。`GET /api/runs?scope=registered` 只聚合官方空间和 Lab 已登记的项目，每个项目最多展示最近 200 项，支持按项目筛选。其他项目只读取本地记录，跳过不可用项目并提示。详情、日志、对话和控制操作按原工作区与实验名定位，同名实验互不影响。对比仅限同一项目。显式 `--root` 和桌面插件均保持当前工作区范围。

`GET /api/runs`、`GET /api/overview` 和 `GET /api/run` 使用同一显示状态。进程或容器仍活跃，以及流水线切换容器或收尾期间，页面显示运行中。退出确认后读取归档，容器镜像在首次定格前重新同步。正常退出后，首次成功读取正式结果和用量视图时同时发布已结束并定格用量。读取或同步出错时提示原因，下次刷新可继续读取。已结束状态和定格用量在后续读取失败时保留。读取成功但用量未知时显示 —，包括零模型调用的实验。确认主动停止后显示已停止，异常退出显示失败。观测失败沿用最近可信的显示状态并展示原因，缺少可信观测时显示待确认。

`POST /api/stop` 在受理前检查能否定位可控制的执行，并按运行方式核对宿主进程身份或 Docker 是否可用。没有可控制的执行时返回 `JOB_NOT_FOUND`，宿主进程身份无法确认或 Docker 不可用时返回 `STOP_UNCONFIRMED`，这些错误均保留原作业状态。

受理后先持久化 `stopping` 和停止请求时间，再交由后台停止已识别的执行。接口返回 `status=stopping`、`stopped=false`，同一停止任务进行中时重复请求返回同一状态。Docker 路径确认相关容器和本地客户端均已退出，宿主执行按受管进程确认。确认退出后写入 `stopped`，退出未能确认时保留 `stopping` 并记录错误。后台失败或完成不得覆盖主动停止意图。

Gateway 重启后通过作业记录重新发现执行。Docker 客户端采用独立进程组且禁用信号转发。停止请求由按钮显示停止中，直至执行退出得到确认。

同一服务内，宿主进程、执行线程和停止请求按工作区绝对路径与运行名共同定位。新建的 Docker 流水线将项目标识写入分步容器名，并在作业记录中保存实际容器名。缺少分步容器名的旧作业仍按原命名规则查找。Linux 下，对默认以 root 运行且未启用用户映射的 Docker 镜像，普通用户新建流水线时使用当前用户身份写入私有档案。

## 3. 原运行恢复

`POST /api/resume` 先核对旧执行。执行状态为 `running`、`stopping` 或 `unknown`，或原流水线线程仍在运行时，返回 `RUN_BUSY`。

作业记录含原 Experiment 配置引用且没有外部容器时，插件沿用原输出目录、运行名和启动环境，仅重提运行阶段，跳过插件的 `prepare`。结构化 Experiment 用 `run --resume` 或 `evaluate --resume` 读取冻结配置和已准备的 Recipe。直接 Recipe 沿原框架恢复入口。

发现可接管的外部容器时，插件先核对容器原命令是否为受支持的框架运行命令，再重启该容器。两条路径都无法确定原入口时返回 `RESUME_ENTRY_UNKNOWN`，例如仅有卷或只读镜像，或原容器命令无法核实。

原 Experiment 详情在发现恢复障碍时返回 recovery（code、message，已核实的评估故障还含 evaluation_id 和 stage），并关闭 resume_available。执行状态不明、退出证明不完整、已报告的身份冲突、已耗尽的运行预算或到期时限均须提示处理方式。共享设施失败须按本次错误指向的评估 ID 核对已提交报告及摘要，无法核实时提示检查归档。恢复接口在控制锁内重新检查，旧执行仍忙时沿用 RUN_BUSY，已识别的障碍返回 RESUME_BLOCKED。未识别的错误沿用原执行入口及框架校验。

冻结评测已提交 evaluation_incomplete 终态时，原目录将复用该结果。详情返回同名恢复障碍，提示检查停止原因和预算后新建实验。尚未提交终态的中断仍按原有恢复条件检查。

插件不修补业务结果或终止证明。是否复用、继续后处理或重派由 [运行恢复](S-07-kernel-runtime.md#72-停止与恢复) 裁定，冻结文件和摘要由 [公共装配](S-11-recipe-assembly.md#5-新建与恢复)维护。

## 4. 删除

`POST /api/delete` 可预演删除范围。对于接管作业，按登记的 ID 检查原容器，Docker 无法确认时返回错误，原容器仍运行时返回 `RUN_ACTIVE`。确认退出或缺失后，删除范围限于原容器、插件镜像与作业登记。删除原容器失败时返回 `DELETE_FAILED` 并保留登记。外部卷、宿主源目录和同名替换容器均保留。

Lab 自建作业按插件返回的删除范围处理容器、同步镜像、工作区及作业记录。关联运行卷按请求的删除选项处理。

## 5. 结果读取和同步

<a id="群体结果与原生用量"></a>
<a id="列表读取开销边界"></a>
<a id="详情摘要懒读与终态复用"></a>
<a id="概览成功快照"></a>
<a id="通用agent用量覆盖"></a>

结果展示、同步、详情懒读和概览缓存已由 [S-34](S-34-result-reading.md)维护；本规约负责作业控制及执行状态交接。

接管与脚本控制条款源自原 `S_04_external-run-control`（guoyork，yongkang_guo@pku.edu.cn）。[外部控制实施](../designs/D-20261123-rsi-lab/design.md) · [相关设计](../designs/D-20261123-rsi-lab/design.md)

## 历史分支

`POST /api/checkpoints` 提供 `list`、`preview` 和 `create`。插件解析运行名与目标工作区，将明确的历史点 ID 和 Recipe 覆盖交给框架。框架准备并发布新目录，由宿主 `corsi run --resume` 启动。启动分支沿用 Lab 的运行控制与框架运行锁。历史选择和导入清单与 CLI 共用实现。 [框架入口](S-12-unified-cli.md#历史分支入口)

运行详情的 latest_checkpoint 仅展示当前运行 checkpoint_committed 事件中已提交的最高正整数轮次，包含 source_run_id、checkpoint_id 和 completed_round。该提示不能授权创建。缺少提示时按原接口列出历史点；同一对话框内可以复用已取回的列表。预览和创建均按选中身份重新核对正式归档。

历史分支菜单按归档轮次组织候选和轮末。候选显示裁决状态及属于该快照的已完成 Train、Validation 评分。选择传递来源运行 ID 与候选节点、快照或轮末 ID。同轮多候选及跨轮复用同一快照时，各历史点均可单独选中。

树探索轮末分支的详情摘要包含导入的已提交谱系。演化图以独立节点展示原有分支，新轮候选继续连接到实际父本。历史分支菜单使用同一正式归档读取继承点。

### 轮进度与当前保留版本展示

详情新增 `round_progress` 和 `selected_version`，均由已归档事实只读投影，不改变执行、恢复或评测记录。`round_progress` 提供 `mode`、`current_round`、`completed_rounds` 和逐轮 `rounds`；每轮包含分支、阶段调用总数、运行数、已结束数和失败数。群体或树的控制调用不作为候选分支；并行轮只有轮末正式提交后才计完成。RRSI 使用已记录的从 1 开始的 `metadata.round`，其他运行按尝试 ID 推导；不把并行分支数量当作轮次数。无新字段的旧响应仍可按调用历史展示。

首页评分、详情分数卡与完整 Test 绑定当前保留版本。保留身份取正式终态、群体/树轮末提交或串行晋升；没有身份的旧归档保留原有显示兼容。完整性或 coverage 不满足要求的评测、TrainProbe 和展示对局不用于保留版本成绩；当前版本未完成 Validation 时显示待测评，不借用被淘汰候选分数。首页趋势展示保留版本的 Validation 历史。TEST 卡始终显示，缺少完整最终测试时标记“尚未完成最终测试”。

`usage.summary` 统一提供 `tokens`、`complete`、`source`，由原有已提交用量视图派生，不改计量账本、原生会话去重或费用。未知用量为 null，确实观测到的零保留为 0；旧 `reported_tokens`、`display_tokens` 与 `known_tokens` 响应继续兼容。

图表支持按钮、Ctrl+滚轮和键盘缩放，范围 50%–800%，支持拖动和复位；同一实验刷新保留视口，切换实验重置。群体曲线隐藏 Train/Validation 切换，树与普通曲线保留。最近检查时间只在详情请求成功后更新，失败保留原时间；归档同步时间独立取同步元数据。刷新频率沿用正式版。

### 游戏对局读取

游戏详情增加 game_replay 元数据（snapshot_id、ready、game_id、seed、purpose/split）。GET /api/game-replay 按实验名和预期快照读取已提交 HTML，版本变化拒绝旧请求；只从 HTML 提取数据交给插件自带的沙箱播放器，不执行归档提供的代码。容器同步只携带当前选中版本的完整对局。完整协议见[S-36](S-36-games.md)。

## 独立 HTTP 与工作区归属

独立版 `corsi/lab/server.py` 直接提供共享页面及 `/api/*`，调用与插件相同的业务路由。HTTP 成功响应为 200，业务失败为 400，JSON 保留 `success/code/error`；页面默认目录由 `/api/meta` 返回，附带 runtime 与 Agent 能力信息。默认只监听 `127.0.0.1`，拒绝跨站 Origin、非本机 Host、静态路径越界及请求切换绑定工作区。

归档、jobs 与镜像继续使用所选平台的原位置和格式。请求访问工作区前取得 `.rsi_lab/service.lock` 的 OS 进程锁，进程退出释放；第二个服务返回 `WORKSPACE_BUSY`。旧版 Gateway 不持锁，用户切换前必须停止旧版；不通过复制旧 jobs 启动两个写入服务。Agent 服务使用独立租约，允许在同一工作区独立存活。

Docker 离线且历史 completed 作业没有可确认退出码时，执行状态为 unknown，不能因空容器列表使整页实验列表读取失败。容器内路径按 POSIX 解释，Windows 宿主路径仅用于挂载源，transfer 读取原实验元数据的挂载目标保持 POSIX。


## 页面默认工作区与旧缓存

页面明确的 URL root 优先。独立版随后使用服务绑定的默认 root，不以浏览器旧目录覆盖。WorkSwarm 首次启用默认目录跟踪、或宿主默认 root 变化时，使用宿主新配置并记录该默认值；同一默认值下再次打开页面时保留用户手动选择的目录。宿主暂不可用时，WorkSwarm 可保留已有目录供显示和重连。浏览器保存目录不能长期遮蔽已变更的插件平台配置。


### 宿主沙箱存储受限

WorkSwarm iframe 可在无 allow-same-origin 的沙箱中运行。页面必须容忍读取 Window.localStorage 属性本身、以及存储方法调用抛错；连接、配置生成、数据集任务入口和助手面板不得依赖浏览器存储可用。受限时以当前页面内存保存偏好与任务快捷标识，刷新后重新使用宿主默认目录，浏览器快捷状态不承诺跨刷新保留。服务端实验归档、规划产物和会话不受此降级影响。主题使用已有受保护的读写，不扩大 iframe 权限。


### WorkSwarm 桌面 Web 代理与连接失败

默认本机桌面页面的 5173 Web 代理拒绝 opaque iframe 的 Origin:null WebSocket。适配器对本机 http:5173 布局使用相同回环主机的 Gateway 19000；其他页面默认保持同源。非默认本机端口可通过 rsi-lab-gateway-port meta 指定，只接受 1–65535 的数字，不允许远程页面借此指定本机端口。无需修改宿主 Origin 检查或 sandbox 权限。

握手阶段 error、提前 close 和超时都必须结束连接等待，显示明确失败并允许重连；不得在 close 中清理超时后留下未完成 Promise。长时间运行的业务 RPC 超时策略保持不变。
