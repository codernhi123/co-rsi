---
id: D-20261123-rsi-lab
type: D
title: RSI Lab 模块设计
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
modules:
- rsi-lab
files:
- corsi/lab/tools/rsi_lab_core.py
- corsi/lab/config/shortcuts.yaml
- corsi/lab/tools/rsi_lab_api.py
- corsi/lab/tools/rsi_lab_local_model.py
- corsi/lab/tools/rsi_lab_records.py
- corsi/lab/tools/rsi_lab_experiment_assistant.py
- corsi/lab/acp_planner.py
- corsi/lab/planner_mcp.py
- corsi/lab/planner_context.py
- corsi/lab/skills/corsi-lab/SKILL.md
- corsi/lab/static/assistant-store.js
- corsi/report/records.py
- corsi/lab/static/app.js
- corsi/application/recipe/scope.py
sources:
- id: D-20261123-1634-rsi-lab-module
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 697e333ca5b79ac90d979bf0ae80321a15712132
- id: D-20261123-1840-rsi-lab-native-sessions
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 8f05f76be0a467301d6c0d97206eeada5f510150
- id: D-20261118-1509-rsi-lab-harness-base
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: b6c78b2fafe0d878020e3a00b84a04109fe932c6
- id: D-20261117-1936-rsi-lab-yaml-editor
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: bb063c4ca4789dffd7423fe099c58f5c186209f7
- id: D-20261118-1003-rsi-lab-paper-artifact
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 136f1479ee504298eb824cb6a3b00c15151e4f88
- id: D-20261118-1707-rsi-lab-experiment-assistant
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 8c3346781654b6de8e34f80b827cd4f8c350ee60
- id: D-20261119-1954-rsi-lab-cannbench-product
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 7ac950462eea68b35182f26e9645d845d3509b13
- id: D-20261123-1644-rsi-lab-external-run-control
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: b33173e00d5cab5e9be84266ac23daf8cbf3ffae
- id: D-20261117-2021-rsi-lab-editable-scope
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 86f0dfb049bd2ca48b3771fd5a6a9dd0d6916331
- id: F_20261118_1723_rsi-lab-experiment-assistant
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 9217022db20d19e54f16cbf130b92751770317b3
- id: F_20261117_2030_rsi-lab-editable-scope
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: c8df4bc8e48b6db11a110363273e376fcf333568
- id: F_20261117_1930_rsi-lab-theme
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 5bc030b3871bc2be345474f1f80c1ac6f45d3328
- id: F_20261118_1509_rsi-lab-harness-base
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 671234372e0beaa4cacd653d1b253def074af12f
- id: F_20261123_1707_rsi-lab-external-run-control
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 8567d9fc3d2d41ecc9a4cb785abd4bd4cb7c66ae
- id: F_20261119_2019_rsi-lab-cannbench-product
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: aa2d70a3b83b2bb61ca397077056dbc383a99ce0
- id: F_20261119_1119_rsi-lab-harness-scope
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 0acff4616b4f921cda6939c1a11da9c05d43001b
- id: F_20261117_1945_rsi-lab-yaml-editor
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 30f9129b03ece657804e952ef7e85e29de6bde73
- id: F_20261123_1850_rsi-lab-native-sessions
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: cedfaebd1ad2e970342ea43b194e7fa21326c7e6
- id: F_20261117_1739_rsi-lab-package
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 55340c0db52a22a49bd729e47bf9887a149f3940
- id: F_20261118_1059_rsi-lab-artifact-recipes
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: bd3af4638090dd1f80b7f584cc65ee466dba5436
- id: B_20261123_1542_coding-standards-rsi-lab-entrypoints
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 86dce7dac9c6f9da92a5bbb0a3aec0f370ded816
- id: B_20261118_1732_rsi-lab-dataset-validation-handoff
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: d47695b4242d4cf5c82dcb9d8155fa208575da01
- id: B_20261118_1548_rsi-lab-jiuwenswarm-method-catalog
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 90969da6b9ca72e58b350bc103159f167dde278c
- id: B_20261118_1241_rsi-lab-gateway-artifact-catalog
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: a5c5bed419c47f8e2094e5872ab6183406b9d476
- id: B_20261124_0955_rsi-lab-input-boundaries
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: aadfe5139ebe50a2b6e03cfe3ad322b126ef821a
- id: B_20261123_1746_rsi-lab-host-integration
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 01c1bc9835ec8005ee71da70f82243d09c2b8aef
- id: B_20261123_1707_rsi-lab-external-run-control
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 78943bc78a79a87591bc7dd8da8335727e92e9c4
---

# RSI Lab 模块设计

RSI Lab 将用户确认的实验配置交给 Runner，持续读取归档并展示状态、成绩和选中版本。前端负责选择和预览，插件保存配置和组织作业，框架解析配方、裁定 Scope 并执行。 [插件入口](../../../../plugins/rsi-lab/README.md)

[产物模板](../../specs/S-26-artifact-recipes.md) · [方法与 Scope](../../specs/S-30-harness-base.md) · [作业运行与控制](../../specs/S-33-run-control.md)

## 职责与代码组织

```text
corsi/lab/
├── static/                 # 共享页面、助手状态库、游戏播放器与独立桥
├── tools/                  # 业务路由、工作区、作业控制与派生缓存
├── server.py               # 独立 HTTP/SSE 服务
├── acp_planner.py          # 单进程 ACP 规划驱动（复用 InteractiveHost）
└── planner_mcp.py          # 只读规划 MCP 工具集
plugins/rsi-lab/            # WorkSwarm 桥、兼容入口及发布组装
corsi/report/records.py  # 框架公共运行记录投影
```

| 数据 | 事实归属 | Lab 的处理 |
| --- | --- | --- |
| 配置草稿、用户确认与作业绑定 | Lab 工作区 | 保存确认版本、原配置引用和实际执行身份 |
| 业务结果、版本和用量 | 框架正式归档 | 只读投影，不凭页面状态补写结果 |
| 执行活跃状态 | 容器或受管进程观测 | 与业务终态分别展示 |
| 同步镜像、详情缓存与概览快照 | Lab 派生资料 | 可重建，失败时保留最后成功结果及时间 |

## 选择模板与确定 Scope

首页先读取平台连接设置并开放概览与实验记录。完整模板及环境检查在后台加载，新建和数据集导入等目录就绪后开放。这样已有作业的查询无需等待模板装配。 [首页加载契约](../../specs/S-26-artifact-recipes.md#首页连接与目录就绪)

用户选择场景、Harness 或产物、任务模板和方法。Harness 底座取自实际展开的模板 agent.backend，切换底座会切换可用模板，候选编辑器按独立 Optimize 配置选择。方法兼容与 Scope 从框架查询取得：模板资源声明、方法要求、不可访问规则与用户收窄请求共同决定范围。指令方法展示固定路径；AHE 可在模板开放范围内选择路径。冻结评估可以展示资源而不授予编辑权。插件校验生成前后 Scope 一致，框架在运行时执行。 [Scope 查询](../../../../corsi/application/recipe/scope.py) · [Harness 契约](../../specs/S-30-harness-base.md)

## 编辑 YAML、生成工作区并启动

源码工作区生成容器实验时，Lab 按当前 Broker 策略补齐缺省推理强度，保留显式设置。启动时重新核对受管镜像与模型上限，禁止通过自动放宽服务策略来适配模板。独立工作区只读取本地记录和明确接管的容器，不从宿主全局容器名或卷名发现其他实验。

以选研究配方并切换方法为例，表单生成草稿，高级编辑器校验并应用 YAML；选择恢复表单时改用表单输入。预览可在保存前完成，原模板保留，凭据由独立环境设置提供。

1. 用户应用 YAML 并确认生成后，`save_experiment_yaml` 将原文保存到宿主的 `local_runs/.rsi_lab/configs/generated/<实验名>.yaml`。
2. 首次启动时，插件为准备阶段构造 `corsi prepare --config /opt/corsi/local_runs/.rsi_lab/configs/generated/<实验名>.yaml --output /work/experiment`，Runner 解析并冻结配置，再生成 `input/recipe.yaml`。
3. 随后的运行和中断恢复沿用 `/work/experiment`，使用 `--resume` 读取 `reports/experiment.yaml`，核对 `reports/experiment.json` 与已发布的 `input/recipe.yaml`。 [启动参数](../../../../corsi/lab/tools/rsi_lab_core.py) · [冻结配置读取](../../../../corsi/application/experiment_run.py) · [Recipe 装配](../D-20261105-recipe-assembly/design.md)

详情页和助手共用 /api/run 的 recovery 提示。Lab 按当前作业错误定位正式评估，通过 records.artifact 核对摘要，读取失败阶段、时限和判分进度。读取运行记录中的绝对截止时间后，详情查询和恢复提交分别按当前时间判断。查看恢复方案沿用检查点列表与预览，创建分支和启动分开确认。新建草稿经 preview-yaml 读取当前模板，清除运行确认，交由新建页核对。见 [作业控制规约](../../specs/S-33-run-control.md#3-原运行恢复)。

运行详情从归档事件提取最高已提交轮次，打开恢复方案时直接展示。用户选择预览后才检查接续条件。需要完整候选列表时，Windows 优先在本机用同一框架 catalog.history 读取和校验，缺少本地运行环境时回到 Docker。预览和创建仍在隔离容器中执行。

### 原生会话与实验助手

独立版启动时登记当前项目。未指定 `--root` 时可切换 `workspaces.json` 中已有项目，每个项目独立绑定规划驱动和工作区租约。指定根目录时只展示该工作区。用户目录默认是 `~/.corsi/`，可由绝对路径 `CORSI_HOME` 覆盖。模型连接与 Harness 接入保存在 `config/`，跨服务的修订校验与更新共用文件锁。旧项目配置留在原处，首次使用需重新设置。

`application/assistant_store.py` 将会话、消息和工具步骤写入 `assistant.sqlite`，按宿主身份、工作区和会话 ID 限定访问。桌面插件分发时包含同一存储模块，宿主从连接中读取用户身份。同一 Gateway 用户已连接的项目登记在 `config/workswarm/<身份摘要>/workspaces.json`，与独立版和其他宿主用户的清单隔离。项目内的规划回执继续承载草稿和原生会话信息。规划目录被清理后，页面仅从事件记录还原历史，不恢复执行权限。删除对话不修改实验进程、归档或快照。

独立网页启用助手时默认打开 Co-RSI Agent 首页（`#/agent`），与工作台（`#/lab`）共用同源服务与任务契约。页面直接展示服务端记录：案例匹配当前模板清单，不以模拟任务替代实验；首页环和进展条反映服务端规划状态与已有归档。在助手页确认启动后记录回执中的 `run_name`，跳转到工作台的同一条详情，离开首页即停止首页轮询。首页不部署第二个服务、不维护实验运行副本。未启用助手时仍默认显示概览，工作台旧路由保持不变。

独立版主页和浮窗从同一个未绑定会话读取规划助手、模型连接与模型名。优先采用本次显式选择，其次采用用户的规划角色配置。自动模式随接入状态更新，优先选用已接入且就绪的 JiuwenSwarm，否则使用 LiteAgent。首条规划请求将选择绑定到任务，后续修订沿用该绑定。

独立版首页从当前 Lab 安装包的 `corsi/lab/config/shortcuts.yaml` 读取 GEPA 周期数，按工作区官方案例标识匹配配方，仅在生成快捷方案时应用。文件缺失或预算格式无效时，首页提示错误并阻止依赖该预算的快捷规划。手动新建实验仍沿用原配方。

切换页面保留当前工作区的 Agent 视图，暂停轮询和主环动画，返回时刷新状态。切换工作区时销毁旧视图。首页复用模板列表，按当前工作区的 Harness 状态判断依赖。关闭再打开浮窗会保留同一工作区内正在提交的请求。独立版恢复失败时保留任务标识，用户可重试加载原会话或选择「新建对话」解除绑定，已有实验不受影响。将方案应用到新建实验表单后，调整 Token 预算会保留同一模板和方法下的训练周期及算子选择。

JiuwenSwarm 规划会话使用临时主目录，显式关闭强制初始化，并识别初始化程序创建的 `.jiuwenswarm` 数据目录。新实验准备时由 Harness 注册表为未指定环境的本地角色绑定所选目录，显式环境优先。普通虚拟环境冻结解释器路径，受管环境仍校验元数据。恢复时使用已归档的角色配置。

独立版通过单进程 `AcpPlannerDriver` 复用 `InteractiveHost`。LiteAgent 通过 ACP 会话接收 Lab 的 stdio MCP 服务。JiuwenSwarm 从临时配置的 `mcp.servers` 加载同一个服务，规划时直接向模型展示工具。两个后端共用 `corsi-lab` 技能、模板清单和预览校验。保留旧版结构化回复兼容路径。独立版显式切换规划助手或连接时，先核对可用角色及任务版本。驱动关闭原 ACP 会话，控制面从已保存的消息、实验配置、运行概况与提案状态生成有界的 `HandoffBrief`。新助手在下一轮接收脱敏摘要。历史事件和待确认卡片继续归属原对话。LiteAgent 仅在 Lab 启用 `session/load`，重启后由宿主传入最近的对话正文。

独立版按 ACP 消息块累积正文，通过 SSE 推送步骤和回复快照。LiteAgent 仅在规划进程开启流式请求。Agent 首页和悬浮助手共用 Markdown 渲染，连接断开时用轮询获取后续快照。停止生成时，Lab 通知当前轮次的规划进程退出，保留已确认的运行绑定或可核对的草案。

启动后继续使用绑定会话。Lab 提供实验概况，助手可按轮次主动查询当前实验的运行状态、指标、近期事件和脱敏错误。工具没有运行名、日志路径或命令参数。前端从 `action_proposal` 展示待确认的操作。用户点击确认后，由独立审批接口派发作业控制。查询进度和自动刷新无需调用模型。生成回复期间，运行监控仍独立刷新。独立版的 MCP 子进程通过本机回环地址向 Lab 查询绑定运行，Lab 校验会话 ID 和版本后，结合主进程持有的执行状态返回脱敏摘要。

用户也可从新建页打开助手并描述实验。插件用当前连接的宿主身份经注入的 Agent 客户端创建原生项目和持久会话，保存宿主返回的两份 ID。相同任务的后续反馈复用这些 ID，并通过原生 Gateway 提交聊天。选择宿主持久会话让桌面端可以按原 ID 找到同一规划任务，并沿原交互通道处理审批、取消或续接。

`application/assistant_service.py` 将配置摘要、目标实验、操作和表单绑定到提案。SQLite 在同一写事务内校验并将待处理提案标为执行中，提交后再调用运行入口。重复请求不能再次执行。配置变化和新提案使旧卡片失效，拒绝和失败均写入会话事件。启动前重新生成预览并核对运行配置，产物实验按实际保存的描述文件还原 Recipe 后核对。删除会话保留原实验目录和归档。

外部 IDE 通过 `corsi/application/assistant_recipes.py` 接入独立版的审批流程。MCP 在独立进程预检配置，登记会话和待审批操作。Lab 在审批后将审阅过的 YAML 交给受管流水线。Workspace 保留源文件的目录基准，Agent 使用解析后的配置快照。两端用会话 ID 关联提案与作业，旧 MCP 回执只读，MCP 连接退出不再触发停止。

规划任务在工作区返回结构化方案或澄清问题。插件通过与页面相同的预览入口校验方案。用户要求修订时暂停确认，新方案成功生成后只接受最新版本。用户确认该版本后，插件保存对应运行配置并按既有启动入口提交作业。重复确认返回同一个运行。会话 ID 定位对话，运行名定位作业和结果。宿主会话适配在补充设计维护，助手的方案版本及确认契约由 S-32 维护。 [原生会话补充设计](design.md) · [实验助手契约](../../specs/S-32-experiment-assistant.md)

### 模型连接与角色选择

面向本机单用户，首次只需保存一个默认连接即可规划实验。模型连接包含名称、服务地址、模型名和服务端密钥。规划助手、Target 与 Worker 默认共用连接，需要时可各自选择不同连接。后端与模型分开：前者决定由谁处理任务，后者决定向哪个服务发出推理请求。由外部 CLI 管理模型时明确标注，不显示无效覆盖项。

**交互决策**：选择独立设置页管理长期默认值，在输入框旁选择本次对话的规划助手，在环上点击 Target、Worker 调整本次实验。只用设置页会打断单次实验调整，输入框常驻三套选项又增加首次使用门槛。首页和工作台均可直接打开设置，保存或取消后回到原入口，保留任务和输入草稿。统一导航、字体、蓝紫主色、明暗主题与控件状态，工作台保留高密度记录、图表和日志，不重复首页动画。

**生效边界**：先检查模板能力，再按本次覆盖、角色默认、共享连接解析。Target 后端改变需匹配同一任务的可用模板，Worker 受实际方法与 Optimize 算子约束。产物 Target 不显示 Agent 选项；冻结评测无 Worker。若两个角色共用模型环境变量，须为可配置的角色分配独立变量并确保运行环境按角色注入；无法分开时说明原因，不能假装保存成功。预览列出有效角色、模型与来源。变更已审查的绑定须生成新版本，启动时复核；不改动已运行的实验。

**数据与验收**：复用 Lab 设置服务，用户目录支持单连接和多连接。密钥仅在服务端保存，不回显、不写进方案、URL、浏览器持久存储或归档。打开页面不调用模型；保存失败保留当前输入。使用离线端点验证角色分流、继承、仅本次覆盖、旧版本拒绝及密钥隔离；验证桌面与窄屏下的设置往返、主题切换及工作台记录和详情。

**实现**：`#/settings` 维护连接，`model_config` 只返回公开元数据。规划会话固定连接 ID 与版本；实验的 `role` 操作只允许改已审查方案中的可编辑角色，复用模板、Scope 和 YAML 校验。运行端按版本生成只含所需连接的环境文件。隔离运行使用独立 Compose 项目和命名 `model_bindings`，保留可信镜像与配额限制；不同连接同名时拒绝推断路由。恢复时继续用作业原有的环境文件。

## 产物模板与专用 Runner

通用产物入口从受信任运行时的声明发现模板，将模板路径、支持的算子、编辑文件和参数交给表单。插件限定覆盖范围，确认后生成实际 Recipe，通过运行容器初始化并执行。论文模板配置编译、证据和评估端口，通用 Runner 使用该 Recipe 启动。 [产物契约](../../specs/S-26-artifact-recipes.md) · [论文模板](../../../../examples/paper_refinement/rsi-lab-artifact.yaml) · [论文设计](../D-20261112-paper-refinement/design.md)

CANNBench 源码优化复用产物入口，使用受信任模板绑定专用 Runner、种子和本地资源。预览只检查条件并列缺项，正式启动使用专用容器及卷，验证机执行官方测量；凭据和挂载由本地受信配置决定。插件投影作业进度和评估事实，恢复使用同一运行身份和卷，导出选中快照。 [专用 Runner](../../../../corsi/lab/tools/rsi_lab_cannbench_runtime.py) · [平台契约](../../specs/S-17-cannbench-product-tuning.md)

### 模型优化与 LocalModelRunner 协议

模型微调类实验（`optimization_objects: ["model"]`）通过 `config/official_cases.json` 的可选 `"models"` 段与 `rsi-lab-model.yaml` 清单发现，模板发现、配置生成、启动编排与运行时钩子均收敛在扁平模块 `rsi_lab_local_model.py` 中（`rsi_lab_core.py` 仅保留线程安全懒加载与薄分发入口）。`LocalModelRunner` 与带默认空实现的 `BaseLocalModelRunner` 完整声明 `catalog` / `configuration` / `start` 及可选的 `read_projection` / `overview_config` / `phase` / `can_resume` 协议；正式入仓模板须在 `BUILTIN_RUNNERS` 静态登记 Runner，运行期 `register_runner()` 仅用于单测和外部插件。Lab 服务端本身不直接导入 `torch` 或推理框架，环境与 GPU 探测通过受限子进程完成；具体后端 Runner（如后续多卡训练适配器）按 `plugins/rsi-lab/deploy.py` 的扁平 `tools/rsi_lab_*.py` 布局接入即可保持插件安装隔离。

## 读取运行进度与结果

Agent 对话和实验详情使用同一份运行记录，复用 `pipelineStages` 和事件说明。仅评测时按准备记录、版本快照和最终测试记录展示三个阶段。演进时按所选轮次展示算子、执行器和准入情况。环形图、时间线和记录弹窗共用渲染入口。ACP 传输层在当前请求的运行上下文中发布工具活动，只保留预设类别和执行状态。活动事件用于解释进展，评测完成和用量仍由正式记录确定。

插件分别展示实际执行状态、归档结果和最后成功同步时间。分数、尝试、选中版本和导出文件来自框架归档与快照；CANNBench 使用对应的公开投影。进程退出可以改变执行状态，正式结果仍以归档终态为准。验收走完选择研究配方、切换方法、编辑 YAML、确认、启动和查看结果，核对生成配置、冻结配置、正式记录和页面指标。产物入口分别检查论文的通用 Recipe 和 CANNBench 专用启动。 [记录读取](../../../../corsi/lab/tools/rsi_lab_records.py) · [工作区与报告](../D-20261109-run-views/design.md)

独立版的「全部项目」由 HTTP 服务读取 Lab 登记清单，合并官方归档、项目归档和各项目 `local_runs/` 中的实验。跨项目读取复用列表摘要和运行状态，只读扫描其他项目，不为它们启动规划驱动、占用服务锁或写入管理缓存。未登记的最近运行不授予项目访问权。列表以工作区绝对路径和实验名关联摘要与选中态，打开详情和对话时切换到对应根目录。显式 `--root` 和插件沿用单工作区查询。

实验记录通过 `/api/runs?summary=1` 复用列表已经读取的归档摘要，范围跟随已结束容器选项。工作区快照只取最近 5 项的成绩与趋势。旧服务尚未返回逐行摘要时，页面按运行名关联旧版概览。规划预览和运行详情从同一套 Recipe 绑定中提取组件标识及可编辑范围，由 Lab 生成简短说明。

### 详情摘要与按需读取

当前记录读取器由 `rsi_lab_records.py` 加载框架的 `corsi/report/records.py`，不在插件再维护一份评分与用量解释。列表不为了轮询复制完整容器归档，详情首页使用轻量摘要；用户展开调用时再按正式引用和摘要读取输入、结果或 Agent 日志分页。

```mermaid
flowchart TD
    A[打开运行详情] --> B[读取本地归档或同步摘要依赖]
    B --> C[按签名复用或构造轻量摘要]
    C --> D[展示阶段、成绩、用量与执行状态]
    D --> E{用户展开调用记录}
    E --> F[由 call_id 查正式产物引用]
    F --> G[核对路径与 SHA256，按页读取]
```

概览过期时可先返回最近成功快照，再后台单次刷新；删除或接管使快照失效，旧后台任务不能跨 generation 重新发布旧结果。详情契约见 [S-34](../../specs/S-34-result-reading.md)，性能原因与历史测量见 [按需读取 N](../../notes/N-20261126-lazy-run-detail.md)。

### 启动或接管，再控制作业

Lab 启动时保存运行名、配置引用和可控制的执行身份。外部脚本也经同一个在线 Gateway 启动，避免两个进程竞争同一作业记录。已有容器可由用户显式接管。Lab 验证容器内目录的框架身份，并绑定 Docker 返回的完整 ID。同名容器重建后会取得新 ID，旧作业的控制操作仍指向原 ID。

1. 列表和详情分别展示 Docker 或宿主的执行观测、框架业务终态以及最近成功的同步结果。容器可能已确认退出，页面同时展示上次成功同步的分数和时间。
2. 停止通过前置检查后，插件先写入停止意图，再由后台控制原执行。确认退出才写 `stopped`。恢复自建作业时跳过插件 prepare，交给框架按原目录和冻结输入继续。接管作业须核对原框架入口，再按原 ID 恢复。已提交步骤的复用由运行底座裁定。
3. 删除接管作业只处理绑定容器、插件镜像和登记，保留宿主源目录与外部卷。容器退出一时无法核实时，页面保留相应的执行观测。同步失败继续展示最近成功镜像及错误，下一次同步可重试。

验收分别使用 Lab 启动和外部接管，检查执行身份、停止受理和实际退出是否能在页面区分，恢复是否使用原执行入口，并在同步失败时核对页面保留的结果时间。 [作业控制规约](../../specs/S-33-run-control.md) · [运行底座](../D-20261105-kernel-runtime/design.md)

### 查看论文候选的 TeX 差异和 PDF

打开产物实验详情，进入「论文产物」，选中根稿或候选快照，再选择文件查看相对父稿的 TeX 差异。在同一候选下打开 PDF 预览，可查看现有构建。无缓存时可请求编译该快照，页面显示构建状态、可用页面和 PDF 下载入口。产物导出仍由归档的选中版本决定。 [预览接口](../../specs/S-26-artifact-recipes.md#论文候选预览) · [快照与构建身份](../D-20261112-paper-refinement/design.md)


## 来源署名

本文迁自原 RSI Lab 模块设计，保留其 author 与 author_email。详情懒读及概览缓存内容承接 [B_20261126_1033](../../notes/N-20261126-lazy-run-detail.md)，原作者为 guoyork（yongkang_guo@pku.edu.cn）；对应独立 N 保留该署名。原生会话的既有补充设计仍保留其原署名与历史依据。

## 行为契约与经验

- [RSI Lab 产物 Recipe 接入契约](../../specs/S-26-artifact-recipes.md)
- [RSI Lab 结果读取与缓存规约](../../specs/S-34-result-reading.md)
- [运行详情为何使用轻量摘要与按需读取](../../notes/N-20261126-lazy-run-detail.md)
- [插件展示为何绑定正式轮次和保留版本](../../notes/N-20261203-rsi-lab-display.md)


## 宿主生命周期与输入边界

安装升级保留实例配置；模块缓存按安装路径与源码内容隔离，只发布初始化完成的模块，运行实例仍按宿主生命周期重载。外部执行经公开 adopt 核验并登记，查询与控制共用完整身份；单一 Gateway 管理作业文件，不依赖外部脚本直接改内部状态。归档对象、CLI 帧及原生会话回执在各自输入边界验证，部分会话创建成功后仅继续未完成步骤。当前保证见 [S-32](../../specs/S-32-experiment-assistant.md)、[S-33](../../specs/S-33-run-control.md) 和 [S-34](../../specs/S-34-result-reading.md)。

## 来源与署名

原署名与原文 Git blob 保存在 frontmatter 的 `sources`；可用 `git show <git_blob>` 读取。历史验证不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `D-20261123-1634-rsi-lab-module` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `D-20261123-1840-rsi-lab-native-sessions` | guoyork | yongkang_guo@pku.edu.cn |
| `D-20261118-1509-rsi-lab-harness-base` | guoyork | yongkang_guo@pku.edu.cn |
| `D-20261117-1936-rsi-lab-yaml-editor` | guoyork | yongkang_guo@pku.edu.cn |
| `D-20261118-1003-rsi-lab-paper-artifact` | guoyork | yongkang_guo@pku.edu.cn |
| `D-20261118-1707-rsi-lab-experiment-assistant` | guoyork | yongkang_guo@pku.edu.cn |
| `D-20261119-1954-rsi-lab-cannbench-product` | guoyork | yongkang_guo@pku.edu.cn |
| `D-20261123-1644-rsi-lab-external-run-control` | guoyork | yongkang_guo@pku.edu.cn |
| `D-20261117-2021-rsi-lab-editable-scope` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261118_1723_rsi-lab-experiment-assistant` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261117_2030_rsi-lab-editable-scope` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261117_1930_rsi-lab-theme` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261118_1509_rsi-lab-harness-base` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261123_1707_rsi-lab-external-run-control` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261119_2019_rsi-lab-cannbench-product` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261119_1119_rsi-lab-harness-scope` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261117_1945_rsi-lab-yaml-editor` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261123_1850_rsi-lab-native-sessions` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261117_1739_rsi-lab-package` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261118_1059_rsi-lab-artifact-recipes` | guoyork | yongkang_guo@pku.edu.cn |
| `B_20261123_1542_coding-standards-rsi-lab-entrypoints` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `B_20261118_1732_rsi-lab-dataset-validation-handoff` | guoyork | yongkang_guo@pku.edu.cn |
| `B_20261118_1548_rsi-lab-jiuwenswarm-method-catalog` | guoyork | yongkang_guo@pku.edu.cn |
| `B_20261118_1241_rsi-lab-gateway-artifact-catalog` | guoyork | yongkang_guo@pku.edu.cn |
| `B_20261124_0955_rsi-lab-input-boundaries` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `B_20261123_1746_rsi-lab-host-integration` | guoyork | yongkang_guo@pku.edu.cn |
| `B_20261123_1707_rsi-lab-external-run-control` | guoyork | yongkang_guo@pku.edu.cn |

游戏配方可分别声明选手资产根目录 `target.source` 与只读材料根目录 `target.context`。RSI Lab 从选手资产列出可编辑文件，优先从案例源目录的 `context/task.json` 读取角色声明，兼容旧配方的独立只读材料目录，并在生成容器配方时重定位这两个路径。

游戏执行与回放迁移见[S-36](../../specs/S-36-games.md)和[迁移记录](../../notes/N-20261203-games-migration.md)。

独立版的官方工作区优先使用源码模板，wheel 提供四款游戏的本机配方、初始策略和练习资源。仅向官方工作区补充这些模板，显式绑定的项目保持原目录范围。游戏预检和执行共用随包安装的 Node.js。SWE-Bench 卡片按配方区分评分时下载和预装镜像，详见 [S-38](../../specs/S-38-swebench.md)。

## 独立网页与宿主适配

用户确认以独立网页为主维护产品。`corsi/lab` 持有共享页面、业务路由、工作区工具及独立 HTTP/Agent 服务；`plugins/rsi-lab` 保留 WorkSwarm SDK、Gateway/CLI 桥和部署组装。源码兼容入口加载共享实现，deploy.py 将共享文件组装为自足的旧插件布局。游戏回放资源同样只维护一份，生成器输出到共享页面目录。

网页服务在显式指定 `--root` 时绑定单个目录，提供同源 `/api/*`。两种入口使用相同 jobs、镜像和归档，不转换历史实验。进程租约阻止同一工作区启动第二个管理服务；旧 Gateway 不持有新租约，使用原目录前仍须停止旧版。

独立版在单进程内由 `AcpPlannerDriver` 持有受管 ACP 会话池（LRU 上限 8），回执落盘到任务目录的 `agent-session.json`；进程冷重启后，遗留的 `planning` 任务在读取时直接标记为 `failed`，不静默重放 LLM 调用。WorkSwarm 会话与独立 ACP 会话不互换。实现入口和启动方式见 [应用说明](../../../../corsi/lab/README.md)，助手保证见 [S-32](../../specs/S-32-experiment-assistant.md)，读取优化见 [S-34](../../specs/S-34-result-reading.md)。


独立入口与宿主兼容迁移的历史证据见 [独立 RSI Lab 实施记录](../../notes/N-20261207-rsi-lab-standalone.md)。

## 统一交互契约收敛（2026-12-25）

以原独立版 Agent 首页（`agent-view.{js,css}` + `agent.js`）为唯一前端产品基线，抽出共享 `assistant-store.js` 统一管理 `/api/experiment-assistant`、独立版 SSE `/api/experiment-assistant/stream` 与插件轮询/状态同步；新建页悬浮小蜜蜂（`experiment-assistant.js`）在启用助手的独立版和 WorkSwarm 插件 `#/new` 显示，并与 `#/agent` 共享同一会话状态。后端统一收敛到 `corsi/lab/tools/rsi_lab_experiment_assistant.py`（零 `import corsi`）：独立版由单进程 `AcpPlannerDriver`（复用 `InteractiveHost` + 受限 `planner_mcp.py`，零 `openjiuwen`，无需独立 8081 守护进程）驱动；WorkSwarm 插件在 Gateway 侧复用 `NativeSessions` 与 `rsi_lab_native.cjs` 对接同一契约，已移除平行 `/api/interactive/*` 壳与 `rsi_lab_native_interactive.py`。

新建作业持有 `experiment_uid`。对话索引通过 `assistant_bindings` 保存该身份，旧记录保留原有名称索引。查询与审批核对作业身份，名称复用时仅展示原对话历史。恢复提案从同一份冻结配置字节计算摘要并识别宿主授权要求。

案例卡与手动配置页读取当前运行方式的预检结果。支持多种运行方式的模板按所选方式重新核对依赖并保存到实验配置。Lab 与 MCP 复用 `host_execution_state`，结合运行锁、进程身份和已有作业回执判断状态。停止前验证控制权，后台派发前再次核对。
