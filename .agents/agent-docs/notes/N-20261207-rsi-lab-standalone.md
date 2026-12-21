---
id: N-20261207-rsi-lab-standalone
title: RSI Lab 独立入口与共享插件实施
type: N
author: guoyork
author_email: yongkang_guo@pku.edu.cn
modules: [rsi-lab]
files:
- tests/plugins/rsi_lab/rsi_lab_frontend.cjs
- apps/rsi_lab/frontend/experiment-assistant.js
- apps/rsi_lab/frontend/index.html
- apps/rsi_lab/frontend/app.js
- plugins/rsi-lab/frontend/dist/host-bridge.js
- README.md
- README.zh.md
- docs/zh/how-to/setup/run-in-browser.md
- docs/en/how-to/setup/run-in-browser.md
- apps/rsi_lab/README.md
- plugins/rsi-lab/README.md
- apps/rsi_lab/server.py
- apps/rsi_lab/agent_service.py
- apps/rsi_lab/agent_client.py
- apps/rsi_lab/http.py
- scripts/select_ut.py
- tests/unit_tests/scripts/test_select_ut.py
- tests/README.md
- tests/unit_tests/plugins/rsi_lab/test_agent_client.py
- apps/rsi_lab/tools/rsi_lab_api.py
- apps/rsi_lab/tools/rsi_lab_core.py
- plugins/rsi-lab/deploy.py
- tests/system_tests/plugins/rsi_lab/test_standalone.py
designs: [D-20261123-rsi-lab]
---

# RSI Lab 独立入口与共享插件实施

本文保留独立入口迁移、宿主沙箱兼容和旧归档展示的实施证据。原标识为 F_20261207_1102_rsi-lab-standalone；按最新上游格式迁为 N，保留首次日期与原作者。下文为各阶段当时的记录，当前保证以 RSI Lab Design、S-33/S-34 及测试导航为准；早期临时 CI 选择器已由官方版本接替。

## 实施范围与决策

2026-12-07，基于 ef7ce2d，在 codex/rsi-lab-standalone 实现共享前端和业务、独立 HTTP、本地持久 Agent 服务及插件组装。设计依据为关联 D 的“独立入口与 WorkSwarm 适配”节和本次用户确认。

共享实现迁到 apps/rsi_lab，保留插件 Python 旧入口转发，发布包把共享源码装配到原插件布局。WorkSwarm 的原生 Agent SDK、WebSocket 桥与 CLI 留在插件侧。插件不强制启动独立 Web 服务，两端发布产物使用同一页面与业务代码。

Agent 首版使用 Codex CLI 的 JSONL 与 resume 接口；SQLite 保存去重请求与会话 ID，CLI 维护会话历史，Lab 保留产物校验、版本确认及启动语义。Web 刷新或重启可重新附着实验规划请求；Agent 冷恢复对未知执行不重放。数据集接入流程仍由 Web 进程管理，尚不支持完整流水线冷恢复。宿主会话与独立会话不互相转换。

继承原平台记录时使用相同 root，无 schema 转换或数据库搬迁。工作区租约覆盖读请求，因为读取也可能刷新 jobs、镜像或缓存；这比只对 POST 加锁更符合现有副作用。旧版本无锁，需要先停原 Gateway。

Windows 回归发现 transfer 的容器目标路径被宿主 Path 转成反斜杠，改用 PurePosixPath；checkpoint 复制替身的绝对卷路径改为宿主有效路径。真实旧记录验证发现 Docker 离线、completed 缺少退出回执时空容器列表越界，修复后保持 unknown，补回归断言。

## 验证与边界

验证版本为以 ef7ce2d 为基线的 codex/rsi-lab-standalone 工作区，环境为 Windows、Python 3.13、仓库 .venv，PYTHONPATH=src;.、PYTHONUTF8=1。已运行的独立 HTTP、持久任务、去重、会话续接、取消和插件组装用例使用真实本机网络与确定性子进程；未调用真实模型。前端原有行为验证覆盖共享页面和宿主桥。

旧平台位于 D:/code/agent_evolving，登记 68 个作业，65 个本地归档镜像。只复制记录并验证副本，原平台不运行写入接口、不操作容器；副本排除大于 8MB 的引用，不能证明完整快照导出。对比来源固定为 ef7ce2d 的插件实现，时间观测字段独立处理。

实际 Docker 生命周期、真实模型工具调用与会话修订、WorkSwarm 桌面加载及市场上传尚待对应环境联调。离线契约通过不替代这些证据。插件包可通过 deploy.py 在本地生成，本次不发布市场、不升级已安装插件。


## 实际验证结果（2026-12-07）

| 入口与范围 | 实际结果 | 证据边界 |
| --- | --- | --- |
| `node --test tests/plugins/rsi_lab/rsi_lab_frontend.cjs` | 33 passed | 共享页面行为及 WorkSwarm 宿主桥 |
| `python -m pytest tests/plugins/rsi_lab/ -q --tb=short --basetemp=.cache/t2` | 124 passed、1 failed、2 skipped | 唯一失败为 Windows 旧 transfer 占位引用被解析成 D:/work；随后修复并定向复测通过。两项真实 Docker 验收因未设置测试镜像跳过 |
| `python -m pytest tests/plugins/rsi_lab/test_rsi_lab.py::test_lab_flat_transfer_preserves_source_method_when_saved -q --basetemp=.cache/w` | 1 passed | 复用原完整表单保存与启动预演链，核对原实验元数据挂载 |
| `python -m pytest tests/plugins/rsi_lab/test_standalone.py tests/plugins/rsi_lab/test_plugin_integration.py tests/plugins/rsi_lab/test_persistent_session_lifecycle.py -q --basetemp=.cache/a2` | 17 passed | 检视修复后的 HTTP、SDK 适配、进程互斥、持久会话、取消回执与插件打包 |
| `python -m pytest tests/plugins/rsi_lab/test_standalone.py::test_command_line_starts_both_services_and_agent_survives_web_exit -q --basetemp=.cache/a3` | 1 passed | Agent 子进程脱离 Web 进程组后，Web 退出仍可提交任务 |
| `.cache/verify_lab_legacy.py`（本地验证脚本） | 68 登记作业、65 归档镜像、22,000 引用文件副本；67 个 HTTP 响应成功 | 63 个响应业务字段一致，4 个响应修复基线空容器列表异常；刷新与尝试时间不参与比较；原登记与归档哈希未变化 |
| `python -m build --wheel --no-isolation --outdir local_runs/standalone-dist` | wheel 构建成功，检查页面、字体许可、数据集模板及服务模块均在包内 | 未构建 Docker 镜像 |
| `.cache/verify_lab_wheel.py`（本地验证脚本） | 仓外临时安装最终 wheel 后，HTML、JavaScript、元数据和运行列表 HTTP 请求全部通过 | 强制 Docker 离线，无源码路径依赖 |
| `python plugins/rsi-lab/deploy.py --destination local_runs/standalone-release/rsi-lab --upgrade` | 完整插件包组装、更新成功；独立安装与重复部署由测试覆盖 | 未上传市场、未替换本机旧插件 |

真实记录证据保存于 `local_runs/standalone-legacy-evidence/evidence.json`，包含逐条查询和结果；验证脚本、归档副本、构建包与本地日志均不纳入 Git。该测试强制 Docker 不可用，未对原作业发起停止、恢复、删除或模型调用。副本排除大于 8MB 的引用，因此不承诺所有快照或产物已经完整迁移。

## 检视与修复

按 corsi-review 固定基线 ef7ce2d，检查本次 apps、插件入口、发布、容器构建输入与契约，包含新增文件。修复了 Windows 会话 UTF-8、取消调用返回码、并发回执替换、跨 provider 误续接、Web 退出时 Agent 进程组归属、宿主工具绕开工作区租约以及 Agent HTTP 错误内容丢失；相关路径经上述定向回归复查。检视不代表真实模型、Docker 控制或市场发布联调完成。


## 加载优化移植与浏览器复验（2026-12-07）

用户在独立版预览中指出加载过慢，并要求检查和移植 D:/code/agent_evolving 的既有改进。来源为该仓库工作区，HEAD 6a9e309c；核心及测试均存在未提交修改，不能把此次移植归因于单个提交。来源核心 SHA256 为 c6c2d9e08eabb1857c329bfb50bf7bbc9d83fc5f44b9c02de2638596291f6af4，测试为 36357c42ef23ee61f1fae7a0e15f9c57cd2d4caf792e0011d607974a56ecb305。

移植 _list_run_state 持久摘要、discover_runs 的 overview_only 元数据路径、只对可见概览行取摘要，以及接管作业复用已有实时容器列表。保留本分支的 retained 评分筛选、用量完整性和过期概览后台更新行为；没有覆盖迁入来源中的游戏模块、算子改名或较旧的评分实现。派生缓存版本绑定当前核心及 records 投影源码哈希，明确拒绝旧工作区 version=1 的摘要，以免沿用旧评分语义。

独立版与插件共享的页面增加首屏两阶段读取：首次 /api/runs?light=1 先列出记录、标记评分和用量待加载，随后后台请求原完整接口；已有行在摘要补齐期间保留，切换工作区后丢弃过期响应。完整接口默认行为保持原约定。

验证：移植缓存及新增轻量接口/旧缓存兼容测试 8 passed；相关列表、概览、终态及错误显示回归 26 passed；独立 HTTP 与加载测试组合 16 passed（旧缓存专门回归随后另测）；前端 34 passed。真实浏览器已显示 82 条合并记录，并打开 tetris-group-20r-20261204-ui，核对轮次、Train/Validation 指标、六个尝试及阶段记录。

最终服务重启后，同一记录副本实测：首屏轻量列表 3.1249 秒；首次全部摘要重建 20.3318 秒，在后台进行；随后完整列表 0.4989 秒；8 行概览 0.2975 秒。此前已建立缓存的轻量响应为 0.1898 秒，不能将它当作冷启动耗时。耗时记录位于 .cache/lab-loading-final-timings.json；这些是当前 Windows 环境下的单次观测，不作为性能上限承诺。

按用户选择，19000 的 WorkSwarm Gateway 保持运行。8080 预览使用 local_runs/standalone-legacy-evidence 副本，启动脚本拒绝写入类 API 并禁用 Docker 自动发现，不操作原实验。预览里的 unknown/docker-not-found 来自这一隔离方式，不等同原实验失败。


## 网页端文档入口更新（2026-12-07）

按用户要求，将中英文 README 的默认快速上手改为独立网页：源码安装后执行 uv run corsi-lab --no-agent，打开 127.0.0.1:8080，在页面准备模型、镜像与实验参数。助手配置单列，配置本机 Codex CLI 后移除 --no-agent 启用；明确实验模型与助手配置分别管理。

新增中英文 run-in-browser 操作指南，覆盖基线/演进、结果比较、原记录继承、分阶段加载、工作区互斥、端口和服务退出。首次实验教程以网页开头，保留 CLI 章节及原章节锚点。同步安装页、文档导航和正式支持清单；WorkSwarm 改为可选适配入口，保留原指南文件及主要旧首页锚点，纠正默认安装目录并移除必须构建宿主前端的旧上手步骤。独立应用 README 同步为面向用户的启动与配置说明。

仅修改说明文档，未修改运行代码、服务配置或当前预览。核对 16 个文档的 182 个本地链接及章节锚点，全部可定位；通过 server 和 agent_service 的 --help 核对 root、port、no-agent、agent-port、stop 等参数。没有为本次文档修改重复执行模型、Docker 或完整行为回归。

## 提交前整体检视（2026-12-07）

按 corsi-review 对 ef7ce2d 基线与本次共享应用、宿主适配、打包、历史记录及中英文文档改动整体检视。发现插件组装提前于原 source==destination 保护，目标误设为源码并使用 --upgrade 时可能覆盖源码目录；在组装前恢复 unchanged 返回，并在现有部署行为用例追加断言。修复后原问题与插件独立组装、重复安装复测 1 passed。

最终完整行为回归：python -m pytest tests/plugins/rsi_lab --basetemp=.cache/review-final -q，135 passed、2 skipped；两项跳过均需显式真实 Docker 测试镜像。前端 Node 34 passed；最终 wheel 构建与仓外临时安装后的 HTML、JavaScript、meta/runs HTTP 验证通过。真实模型、真实 Docker 控制和 WorkSwarm 市场发布仍未联调。未发现其余阻断本次基线交付的问题。

远程前端长期跟踪项为 openJiuwen/co-rsi #24，要求关联而不自动关闭。个人 fork 的 develop 与官方上游包含不同提交；本次基线证据不能直接视为官方上游整合后的验证。工作区中另有 meta-agent 设计草稿和相关索引变化，不纳入本次提交。


## 官方上游整合（2026-12-07）

按用户确认，以官方 openJiuwen/co-rsi develop 的 a2c3c64 为当前模块基线。内核、Benchmark、游戏、模型演进、测试 UT/ST 布局和既有模块文档保留上游实现；将独立网页增量迁入共享应用，而非覆盖上游插件能力。同步四种游戏播放器、回放业务与资源生成器，插件发布仍组装旧布局。新 HTTP/进程交接测试置于 system_tests，缓存逻辑测试置于 unit_tests。原阶段文档变更由官方 D-20261123-rsi-lab、S-26/30/32/33/34 承接，不恢复上游已退役索引。当前 F 保留本分支实施与证据来源；最终验证结果在收尾补充。


### 整合后验证与复查

整合候选相对官方 a2c3c64 不修改 src、library 或 adapters 的后端行为。复查共享路由、宿主注入、游戏播放器、持久任务、旧记录、打包及当前模块文档，保留上游新增协议与正式组件目录。发现并补回源码模式的 artifact_runtime_root 插件配置读取；独立安装包原有相对配置位置继续适用，增加配置迁移断言。

- Python 完整选测的 UT 阶段 140 passed。游戏目录仅核对配方语义，使用官方 configuration_checks fixture，真实进程由 Web/Agent ST 及独立预检验证。更新旧安装 fixture 使其复制共享源码；用户工作区 fixture 加入官方 adapters 目录；cp fixture 改为真正的宿主绝对路径。
- 首次长路径 ST 因 Windows MAX_PATH 中止；随后 python -m pytest tests/system_tests/plugins/rsi_lab --basetemp=.cache/sf -q --tb=short -x 完整复测 10 passed、4 skipped。跳过项为真实 Docker 接管、两个 artifact-runtime 场景和真实 Docker 控制，均缺少要求的本地镜像。分组最终共 150 passed、4 skipped。
- node --test tests/plugins/rsi_lab/rsi_lab_frontend.cjs：38 passed，覆盖新增的游戏回放组件与单位比较。
- 最终 wheel 构建成功；仓外临时安装后 HTML、桥脚本、meta/runs API、游戏 HTML 和播放器脚本通过 HTTP 验证。未构建镜像或调用真实模型。
- 冻结官方 a2c3c64 插件，在独立历史记录副本比较 67 个响应，全部成功；63 个业务结果一致，4 个修复旧版空容器列表异常。来源归档 SHA256 未改变。证据在 local_runs/standalone-upstream-evidence/evidence.json，不提交原始归档或凭据。
- 8 份当前模块受管文档通过官方 validate_document 校验；17 份使用文档的 217 个本地链接存在。使用当前 D/S 承接旧阶段文档，未重新引入上游退役索引。保持已有作者署名。

未发现剩余阻断本次范围交付的问题。真实模型、真实 Docker 镜像控制和 WorkSwarm 市场联调仍待相应环境验收。PR 关联长期前端 issue #24，显式不自动关闭，并保留草稿等待 Maintainer 与平台门禁。


### WorkSwarm 页面目录缓存修复（2026-12-07）

用户指出插件看不到迁入记录。已安装配置和 Gateway 默认 root 为 D:/code/co-rsi，27 条导入记录经真实宿主 RPC 验证可读；但页面 boot 对 WorkSwarm 优先读取 rsiLabRoot，导致插件新配置可被浏览器旧目录遮蔽。此前后台验收未覆盖页面初始目录选择，不能据此声明用户界面已经连接同一目录。

新增默认目录跟踪：首次迁移或宿主配置变化优先配置目录，之后保留同一默认值下的手动选择；URL 显式目录及独立版固定 root 保持原规则，宿主离线可保留已存目录。更新 app.js 资源版本，避免沿用旧启动脚本。现有 Node DOM 用例追加旧缓存、配置变化、手动目录、URL、独立版和离线场景，39 passed。已将两个页面资源复制到实际 WorkSwarm 插件并核对 SHA256，旧资源有本地备份；不操作鼠标或运行中的浏览器数据库。已打开的旧页面需刷新或重新打开才执行新启动逻辑。


### 沙箱 localStorage 属性异常修复（2026-12-07）

用户进一步提供了确切报错：WorkSwarm iframe 缺少 allow-same-origin，读取 Window.localStorage 属性即抛 SecurityError，页面在取得默认路径前中断。上次只覆盖路径优先级，未覆盖这一宿主沙箱条件。

共享页面增加统一受保护的存储访问，当前页面内存兜底；连接、配置、数据集状态、初始目录和实验助手的全部浏览器存储读写通过该入口。主题已有独立 try/catch，保留原行为。应用与助手脚本更新缓存版本。没有修改沙箱权限或浏览器数据库。

Node DOM 回归 41 passed。新增抛出 localStorage 属性 getter 的真实启动流程断言，沿实际 connect 函数验证受限存储下轻量 bootstrap 不阻塞，打开实际助手脚本面板，并检查方法抛错时的保存与删除。已更新实际插件 app.js、experiment-assistant.js、index.html 并核对 SHA256，旧资源留有本地备份。当前桌面 Gateway 已退出，Origin:null 在线握手连接被拒绝，因此该额外联调未完成，不将其记为通过。此次无 Python 后端变更。


### 宿主连接卡住修复（2026-12-07）

用户反馈页面卡在连接宿主。真实 Gateway 19000 的 Origin:null 握手及 plugin.rsi_lab.meta 调用成功；桌面 Web 5173 日志则明确记录 proxy ws rejected origin: null、GET /ws 403。适配器此前按页面同源连接 Web 代理。桥接 close 回调还会清除握手超时，却不拒绝连接 Promise，使 boot 永久等待。

本机默认桌面布局改为连接相同回环主机的 Gateway 19000；保留其他页面同源行为，提供仅本机有效的端口 meta。连接 error/提前 close/超时都结束等待，失败允许重连。未更改宿主服务、Origin 检查或沙箱配置。

Node 前端 44 passed，新增默认桌面、显式本机端口、远程页面同源、非法配置拒绝及失败重连断言。实际已安装桥接脚本在后台连接 ws://127.0.0.1:19000/ws，取得 D:/code/co-rsi 和 27 条 ae-week 记录，状态 ready=true；证据位于 local_runs/workswarm-validation/bridge.json。页面资源已更新并留有旧资源备份。该证据验证桥接脚本与真实 Gateway，未操作桌面页面或宣称当前旧页面已自动刷新。


### 历史记录误显示运行中修复（2026-12-07）

真实轻量列表把迁入副本的旧 runtime.log 及作业标志作为执行状态，导致已结束记录显示运行中；完整列表还为无作业绑定的旧容器执行退出归档复制，实际请求超过 180 秒，状态无法及时补齐。轻量入口改用可观测执行证据，保留确认终态；未知不显示运行中。完整列表只对已有受管作业执行必要的退出同步，详情原有同步能力保留。

27 条 ae-week 记录为不带控制绑定的历史副本。逐条验证迁入清单 SHA256 并按正式投影写入旁路副本标记：8 条 stopped，19 条 archived。后者显示“归档副本”，不推断实验成功。标记绑定归档 size/mtime_ns，变更后失效，当前执行优先，且不冻结成可被恢复过程沿用的终态执行回执。正式 archive.jsonl 未修改。

新增后端断言覆盖过期日志与作业、列表/详情一致、归档变化失效、实际进程优先、无效元数据拒绝，以及无管理绑定旧容器不批量同步。受管容器的退出同步、最终用量和终态冻结断言保留。前端 45 passed，状态与终态选测 34 passed。真实根目录由 WorkSwarm 占用，额外单元测试改在独立源码快照运行，避免停止真实服务或绕开工作区互斥。


最终在 .cache/sv 独立源码快照运行 python -m pytest tests/unit_tests/plugins/rsi_lab --basetemp=D:/code/co-rsi/.cache/st8 -q --tb=short：149 passed（623.16 秒）。8 份受管文档通过官方逐文件校验。实际根目录的共享发现入口验证 light/full 均为 8 stopped、19 archived，全部 27 条 SHA256 不变；耗时分别 10.23 秒、24.88 秒。证据位于 local_runs/workswarm-validation/status-source.json。本机插件 core/app/index 三个文件已备份、更新并核对哈希；Gateway 缓存旧模块，尚需重新加载插件或重启 WorkSwarm 才能在线验收。未停止 Gateway、AgentServer 或原实验容器，未操作鼠标。


### 最新官方 develop 整合与合入门禁（2026-12-07）

用户明确授权合入后，官方 develop 已前进至 6440a74（适配器迁移与测试精简）。保留全部上游 src/library/adapters 变更。唯一文本冲突位于 build_game_players.py：Tetris viewer 读取新 adapters/targets/games 位置，输出继续使用 apps/rsi_lab/frontend/games；实际构建资源无额外内容变化。用户已有依赖自动安装及 meta-agent 草稿保持未暂存。

隔离索引快照回归插件 UT 149 passed（412.71 秒）、前端 45 passed。wheel 构建及仓外安装后 HTML/JavaScript/meta/runs/游戏资源 HTTP 验证通过。PR #23 已移除 WIP，保留 squash 与 #24 不关闭。

PR 专用评论确认既有 CI 的 UT、Ruff、禁用词和防投毒成功，失败项为 OpenLiBing 静态检查及开源合规。内置后台浏览器可读取报告：静态 48 项；合规仅一处 http.py 40–45 行的常见 HTTP 响应调用序列，匹配度 8%。后续修复按具体问题处理，不修改门禁结果、权限或标签来强制合入。


### 远端门禁问题定向修复（2026-12-07）

最新上游整合的 ST 最终为 10 passed、4 skipped（缺少显式真实 Docker 测试镜像）。随后根据内置浏览器实际读取的 48 项报告进行定向修改，不运行本地静态检查或格式化工具。

Agent HTTP 客户端分别在成功响应和 HTTPError 分支用上下文管理关闭资源，新增四个断言验证成功、错误及两种 JSON 解码失败均关闭响应。公开 load_ownership 供独立服务共享锁生命周期，避免跨模块调用私有加载器。标准 HTTP do_GET/do_POST 保留协议名称，逐处标明必要的命名例外；13 个旧入口以模块字典更新 __file__ 加载元数据，继续在原命名空间执行共享源码，保留旧入口的 monkeypatch 和资源定位行为。使用 logging、URI query 编码和 Windows 系统目录中绝对 taskkill 路径，并拆分报告列出的长行和复杂条件。

合规报告仅匹配本地 HTTP 发送头部中的六行标准库调用（8%），没有采用报告中的第三方项目代码。响应头改为集中映射逐项发送，保留原 Content-Type/Length、no-store 与 nosniff 语义。合规平台“分析”要求新增涵盖组织、公钥、仓库、Hook 等的 OAuth 授权，未授权；没有提交误报结论或屏蔽项，是否清除由远端复查确认。

在独立快照复测客户端资源关闭、旧插件入口、列表及全部插件 ST：37 passed、4 skipped（64.70 秒）。真实根目录测试曾按预期返回 WORKSPACE_BUSY，隔离后同一用例通过。实际远端 CodeCheck/合规结果以新提交重新运行的报告为准，不能以本地行为测试代替。


### 剩余静态门禁修复（2026-12-08）

2163d80 对应的实际 CI 报告中，开源合规、UT、Ruff、禁用词与防投毒均成功，CodeCheck 由 48 项减少至 3 项。剩余两项是标准库要求的 do_GET/do_POST 方法名，另有一项将 URL 查询拼接识别为文件路径拼接。已有逐行 pylint 例外并未被此远端工具采用。

HTTP 层以 functools.partialmethod 将两个标准协议回调绑定到同一个 handle_request，移除重复包装方法及无效例外注释；BaseHTTPRequestHandler 仍通过原协议名称调用，Origin/Host 验证、POST 请求体限制与错误映射保持一致。Agent 查询 URL 由 urlunsplit 与 urlencode 组合生成，不再手工拼接查询分隔符。

隔离源码副本执行 test_agent_client.py 和 test_standalone.py：13 passed（31.54 秒），覆盖响应关闭、真实 GET/POST、Agent 持久化/恢复/取消、工作区互斥及插件组装。本地没有运行静态检查或格式化工具。远端结果仍须由新提交的实际流水线确认。


### CI 选测入口缺失修复（2026-12-08）

5395d6d 的远端 CodeCheck 日志于 09:21:03 返回 state=pass、taskCount=0，静态作业最终 SUCCESS。继续读取本轮 UT 实时日志，发现尚未执行 pytest 即以退出码 2 失败：外部 CI 调用 python scripts/select_ut.py --ci-run --head <受测合并提交> --base 6440a74，但仓库和最新官方 develop 均未交付该脚本。

按 tests/README.md 已有选测契约补齐仓库入口，未改变前端或实验框架行为。产品代码、运行时技能及测试辅助改动运行全部 UT；追加新增或修改的 ST；重命名按旧/新路径分别处理，删除 ST 仅记录；仓库技能与已识别文档可返回 77 显式跳过。Git 类型变化、空范围、无效提交及 CI HEAD 不一致不能被当作成功。pytest 使用已声明的 pytest-xdist 双 worker/worksteal，并原样转发 CI 参数及失败退出码。更新测试导航的实际命令与状态码说明。

新入口回归 10 passed（13.86 秒），其中在隔离 Git 仓库真实运行 pytest，证明只执行全部 UT 与变更 ST、不执行未变更的失败 ST，并验证真正失败时返回 1。覆盖重命名、文档跳过、运行时 Markdown、类型变化、测试辅助和无效/未检出提交。仅安装仓库已声明的 pytest-xdist 开发依赖，未运行静态检查工具。


新增入口在真实 CI 成功核对受测合并提交并启动 3212 项测试，先前缺少脚本的错误消失。远端对新增入口仅提出一项日志规范提示：sys.stdout.write 的手工换行。将机器可读 JSON 留在默认预览模式，CI 模式通过 logging 记录计划，移除手工换行；选测与退出语义保持原样。针对真实 Git/pytest 交接的同范围复测 10 passed（23.34 秒）。


## 官方 067ad9d 整合

整合最新官方 develop 的本地反馈与 PR 选测工作。保留官方选择器、基础测试与动态绑定机制，退役本分支临时选择器用例；为动态绑定补入共享 apps 工具路径，并将 apps 纳入静态导入分析。官方选测规范取代早期全 UT/文档跳过方案；本地 ST 仍从实际交接入口验证。

对插件整理前后的语法树作比较，上游插件工具仅 _ensure_broker 有可执行语义变化：通过已解析 Docker 可执行路径启动 Broker，缺少 Docker 时明确失败。该变更已迁入共享应用；其余规范整理沿用上游，独立入口、轻量加载、历史副本状态和宿主适配增量保留。旧插件入口继续转发共享实现，不恢复第二套业务源码。

官方选择器回归新增共享 API/Core 消费者断言。Windows 无法创建带换行的文件名时保留空格文件名的真实 Git 重命名检查，并独立核对 NUL/换行解析；无符号链接权限的真实类型变化场景明确跳过。临时 pytest 项目添加自身配置，防止继承仓库配置而改变 nodeid。


## 官方 e109a79 继续整合

验证期间官方 develop 合入 SWE-bench paired harness evolution，继续整合至 e109a79。框架、算子和适配器内容与该上游提交一致；英文安装指南同时保留独立网页入口和上游源码实验安装说明，官方新增选测绑定与共享 apps 绑定同时保留。

Windows 回归将容器复制测试中的绑定路径改为本机绝对路径，不改变生产复制行为。Git for Windows 对 CRLF ignore 空行的目录匹配误判会使新文档门禁失败；以 .gitattributes 固定 .gitignore 为 LF 后，本地实际仓库文档门禁通过，忽略规则内容不变。13 个插件兼容入口及共享 Agent 服务只做本次涉及范围的导入排序与格式整理，遵循当前上游静态规则。

最终隔离副本中选择器、全部受管文档、HTTP 客户端及独立服务 ST：57 passed、1 skipped（Windows 账户无符号链接权限）；真实仓库受管文档门禁另验 1 passed。前端 Node 测试 45 passed，CLI 真实本地 WebSocket 测试 8 passed。

最终全量 RSI Lab UT：153 passed（361.02 秒）。按上游新 Ruff 规则整理本分支两份测试文件，显式绑定复用的 lab fixture 并移除未使用导入；受影响的加载回归与独立服务 ST 再验 27 passed（13.37 秒）。本分支相对 e109a79 改动的全部 Python 文件 Ruff 检查通过。推送前再次 fetch 确认官方 develop 仍为 e109a79。


## CodeCheck 切片空格修正（2026-12-08）

1491419 的本轮 CodeCheck 于 15:03:20 返回 no pass。实际报告 MR_c04fd3b125054b1dbc5be27a3fe7bcf7 / fe00d15c81c2f87d87c581beb62230b9 仅有五项 G.FMT.04 whitespace before colon：共享 core 的批量 inspect、卷名提取、列表批处理、uv 恢复入口切片各一处，以及官方选测器的 pytest 参数切片一处。删除这五个切片冒号前的空格；两份文件与修正前的完整 AST 相同，运行行为不变。相关 Ruff 检查和选测规则轻量校验通过；没有屏蔽规则或调整门禁标签。

隔离副本中运行全部选测器用例及容器批量检查、重新发现、旧容器恢复入口和检查点复制相关回归：55 passed、1 skipped（Windows 符号链接权限），65 个非相关用例未选择，耗时 110.57 秒。8 份 RSI Lab 当前受管文档校验通过。


## 官方 b0d5fd8 冲突消解（2026-12-08）

官方 develop 在 #18、#26 及选测调整合入后推进至 b0d5fd8，#23 的 CI 保持成功，但两份英文启动文档产生冲突。在独立 worktree 整合上游，README 保留网页优先与可选宿主入口，同时保留上游新增的自有问答数据链接；WorkSwarm 指南保留共享页面与独立助手边界，并合入上游结果读取和恢复说明。上游架构图、架构文档、CANNBench 构建超时与仅依 PR 提交差异选测逻辑完整保留；apps 静态分析与共享工具动态绑定继续生效。

相对 b0d5fd8，框架、算子与适配器没有额外差异；相对 e4cc24e，apps 与插件业务代码未改。轻量选测规则校验、相关 Ruff 检查及差异空白检查通过；7 份本轮变更文档的 177 个本地链接均有效。选测器、规范反馈、受管文档、CANNBench 与独立服务交接合计 70 passed、2 skipped、10 failed（本机环境受限）：8 项规范钩子测试在 Windows shell=True 下无法执行 POSIX 命令替换，2 项构建测试的 bash 指向缺少 /bin/bash 的 WSL；跳过项为符号链接权限与 POSIX 专用测试。远端 Linux 流水线负责复核这些场景，未改动测试断言或忽略检查。原工作区正在开发的改动保持原样，不纳入本次整合。
