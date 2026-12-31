---
id: N-20261203-games-migration
type: N
title: 开发版游戏能力迁入正式版
author: guoyork
author_email: yongkang_guo@pku.edu.cn
modules: [werewolf-arena, rsi-lab, operator-library, run-entry]
files:
- examples/tank_arena/recipe-container.yaml
- examples/kitchen_coop/recipe-container.yaml
- examples/tetris_group/recipe-container.yaml
- examples/werewolf_arena/recipe-container.yaml
- tests/system_tests/examples/games/test_game_interface.py
- tests/unit_tests/plugins/rsi_lab/test_game_catalog.py
---

# 游戏迁移

用户要求将开发版游戏移入正式版本；基线为正式 develop 的 710f7f2，开发来源为同机 agent_evolving 工作区。具体保证见[S-36](../specs/S-36-games.md)。

迁入四类游戏、共享 Game 接口、固定留出集、按角色私有练习、最终 Test、独立展示回放与 RSI Lab 播放器。按正式目录调整 library.common 导入，并将旧 MiniAgent 引用适配为 LiteAgent。共享 Agentic 仍使用正式 WorkspaceExecution 接口，只增加停止后的留证扩展；不覆盖热修复和先前插件展示修正。

选择性迁移 artifact_group 的固定座位、Train 展示和受管 showcase，不迁入开发版 methods/submethods。模板保留自有 Worker 时，插件只注入实际存在的运行字段，避免旧连续会话的 session.directory 混入私有 Worker。自定义留出种子沿运行上下文交给练习服务，防止只禁止默认种子。

厨房为 local-kitchen-v2 的独立实现，未取得官方轨迹一致性证据。公开规则、地图和 schema 来源及许可状态保留于案例 README，不将第三方资料重新声明为本仓许可。

## 验证

使用已有离线 Linux 镜像、Node 和本地模型替身，仅选迁移相关用例；不运行本地全量回归或静态/格式检查，不调用真实 LLM，不部署已安装插件。完成时补充实际结果。真实 WorkSwarm 宿主滚轮/iframe 和专用镜像内的实网 Worker 尚未验收。

实际结果：前端 36 passed；四游戏共享接口、练习与 CLI 初始组 22 passed（目录合成曾 3 失败，修复后 6 项目录/用量组通过）；坦克/厨房规则、策略沙箱、目录与回放镜像组 44 passed；自定义留出种子、交付留证与共享 Worker 兼容组 10 passed；终态 Test 与既有 CLI 组 4 passed；Landlock 实际文件边界、未完成发布拒绝和狼人杀基础规则组 5 passed。

展示恢复单例补充种子参与任务内容身份，并要求展示 report 完整。早期挂载盘运行曾出现展示数量/并发日志缺项，未记为通过；同一候选复制到容器原生文件系统后，唯一恢复用例 1 passed（240.37 秒），确认 3 次完整展示、最终快照一致和再次恢复无重复派发。没有扩大为全仓回归。

wheel 构建成功；发现原清单缺俄罗斯方块实现后，补齐案例及任务目录，仓外解包加载四种 Benchmark，任务数分别为坦克16、厨房8、狼人杀默认29、俄罗斯方块22，并确认地图和共享 viewer 存在。这些是默认 Benchmark 任务数，群体座位展开仍由编排器及配方决定。短坦克真实本地对局完成，未调用模型。浏览器无法连接本机预览服务（连接超时），所以不宣称完成视觉验收；已停止临时服务。

逐文件文档校验被上游既有 .agents 忽略规则拒绝，未记为通过，未改无关忽略规则。

补充装配核验：开发版 syntax_check 已退役，四种正式游戏配方及相关片段统一绑定 resource_guard，保留必需文件检查。插件目录用例加入 normalize_recipe 后 6 passed，包含四种配方真实编译与镜像读取。另有冻结快照 → Tank Target → 正式 Benchmark 评分 → 回放 manifest 的本地贯通用例 1 passed。

最终 wheel 已在一次性离线容器中通过标准 pip 安装至仓外目录；四个正式配方均经 normalize_recipe 编译通过，地图和共享 viewer 资源存在。容器自带 Python 最初未带 pip，使用标准库 ensurepip 后完成安装，未修改宿主环境。

## 按门禁拆分交付

PR #11 的初始完整候选 0cab1c5 新增 18442 行，超过 15000 行门禁。按 benchmark 职责拆为两批：本批交付共享能力、坦克、俄罗斯方块、狼人杀和回放；合作厨房（规则、地图、引擎及其专项测试）在依赖本批的下一 PR 交付。上文四类游戏证据对应完整候选，本批仅复验被拆分影响的目录、共享接口和发布构建，不重跑无关规则。共同关联 Issue #25。

## PR 门禁修订

按 CodeCheck 报告手动拆分长行与条件、规范构建脚本命名并显式初始化 Target 状态。CLI 的 JSON 标准输出保持协议用途，使用显式流写入和刷新；目录只读打开仍保持原 flags，补充 mode 参数。没有运行本地静态检查或格式化工具。修订后共享接口、回放完整性、私有练习/留证、真实 Landlock 边界和用量最小组 20 passed、2 deselected（21.01 秒）。AI 审查因 117 个文件、6516 行超过服务范围跳过，不作为审查通过证据；本地按 corsi-review 阅读修订调用链与原验证。

第二轮 CI 汇总为 4 failed、2695 passed、16 skipped。修复狼人杀误用正式版不存在的公共会话模块，恢复案例内 LiteAgent/Codex 会话及实现指纹；原生历史隔离与取消 2 passed（101.13 秒）。同步角色目录可编辑范围、私有 Worker 配置的断言，并为模拟安装补齐回放模块。发现并修正启动时未经配方过滤的方法 manifest 被二次合入的问题，生成配置到启动及两种游戏 CLI 3 passed（11.66 秒）；另外两个角色/安装单例已通过。JSON 协议改为复用 progress_logger 的独立流，保持纯 JSON 和逐行刷新；未屏蔽检查规则。

## 合作厨房后续接入

本批在共享接口及三类游戏之上接入 local-kitchen-v2，恢复四类模板目录、厨房规则与地图、私有练习、团队评分和专项测试。复用完整候选 0cab1c5 中已验证的实现，不重新实现引擎。关联 Issue #25，依赖共享能力 PR #11；未进行实网模型或官方逐拍一致性验收。

共享能力 PR #11 已在正式 develop 合入（7c60530）；其最终远端 UT 2699 passed、16 skipped，CodeCheck/规模/合规/Issue 门禁全部通过。厨房提交已重定位至该正式基线，保留原生会话及启动配置修复。修订共享能力后的厨房适配、私有 JSON、策略超时与中性目标最小衔接组 4 passed、25 deselected（14.59 秒）。
