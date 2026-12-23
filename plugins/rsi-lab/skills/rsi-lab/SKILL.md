---
name: rsi-lab
description: 通过 WorkSwarm 的 RSI Lab 侧边栏与插件工具创建、启动、查看和控制 CO-RSI 实验。用于用户明确要求在实验室界面操作、查看并发进度、日志或实验对比的场景。
---

# RSI Lab 实验操作

通过插件操作实验，并以实际运行记录解释进度和结果。常规操作所需规则位于本 Skill：启动或恢复前读取[运行操作](references/run-operations.md)，解释状态、事件、评分和用量时读取[平台数据模型](references/platform-model.md)。

## 确定入口

`platform_root` 是CO-RSI 项目根目录的绝对路径，应包含 `examples/`、`corsi/`。路径缺失时先核对插件设置和用户提供的仓库位置。

界面位于 WorkSwarm 侧边栏「CO-RSI」（`app:rsi-lab`），通过宿主 WebSocket 调用插件 API。看不到入口时检查扩展安装状态并重新加载 Gateway。查看请求使用只读入口。

## 选择操作

对话工具与页面 API 的能力不同。按下表选择对应入口。

| 需求 | 当前入口 | 读取资料 |
| --- | --- | --- |
| 查看模板、算子与环境 | `rsi_lab_catalog`，传 `platform_root` | 运行操作的环境与参数 |
| 创建实验 | `rsi_lab_run action=create_experiment` | 运行操作的创建与启动 |
| 启动实验 | `rsi_lab_run action=start`，先 dry run | 运行操作的创建与启动 |
| 接管外部容器 | `rsi_lab_run action=adopt`，传 name、container、run_dir | 运行操作的外部接管 |
| 查看运行、详情、日志 | `rsi_lab_monitor action=list/detail/log` | 平台数据模型 |
| 停止 | `rsi_lab_run action=stop`，再查 detail | 运行操作的停止与恢复 |
| 专用恢复、事件分页、强制刷新、删除 | 侧边栏页面及其 API | 运行操作的入口差异 |

`rsi_lab_run` 声明 create_experiment、start、adopt、stop；`rsi_lab_monitor` 只声明 list、detail、log。实际执行命令通过 dry run 返回的 commands 核对。

外部脚本使用插件 README 中的 `tools/rsi_lab_cli.cjs`，通过已在线的 Gateway 启动和接管。`.rsi_lab/jobs.json` 是内部实现，禁止脚本直接读改写；相同工作区由单个 Gateway 负责状态写入。

## 执行与汇报

启动前核对任务范围、模型、题数、输出上限、总预算与时限。已有授权覆盖本次调用时直接执行；缺少会改变费用或范围的决定时再询问。真实启动必须设置 `confirm=true`。

汇报运行名、配置或运行路径、实验终态、执行状态、已完成数量、关键评分、用量完整性和证据位置。并发进度使用 `calls` 与关联 workers。缺评分和未知用量分别标注；带日期和时区说明记录时间。

恢复使用原身份和原目录，停止等待实际结束确认。遇到身份冲突、执行状态未知或清理未确认时保留证据，待框架确认后再继续。新增适配器按独立开发任务处理。
