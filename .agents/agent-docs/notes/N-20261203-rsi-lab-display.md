---
id: N-20261203-rsi-lab-display
type: N
title: 插件展示为何绑定正式轮次和保留版本
author: guoyork
author_email: yongkang_guo@pku.edu.cn
modules: [rsi-lab]
files:
- corsi/lab/static/app.js
- corsi/lab/tools/rsi_lab_core.py
- corsi/report/records.py
- tests/plugins/rsi_lab/rsi_lab_frontend.cjs
- tests/unit_tests/plugins/rsi_lab/test_rsi_lab.py
---

# 插件展示为何绑定正式轮次和保留版本

并行实验的最后一条评测不一定属于保留版本，多个分支也不等于多个业务轮次。插件应从正式归档投影轮次与选中版本，再显示成绩和进度，不能由页面按最后一个事件猜测结果。当前保证见 [S-33](../specs/S-33-run-control.md#轮进度与当前保留版本展示)。

## 迁移决定

选择性迁移图表视口、当前轮计数、保留版本成绩、最终测试状态、检查与同步时间及用量摘要，同时保留正式版 OPRO/AHE 绑定、LiteAgent 命名和刷新频率。游戏回放、游戏案例和 CANN 后端升级独立交付。

RRSI 的 metadata.round 从 1 开始，读取时显式适配；群体和树的控制调用不作分支，并行轮须有轮末提交。已保留但未完成 Validation 的版本显示待测评，不使用被拒绝候选或不完整评测的成绩。usage.summary 只派生显示契约，不改原生会话去重、费用账本或预算。旧归档只读，旧响应保留兼容路径。

长期插件优化跟踪于 [Issue #24](https://gitcode.com/openJiuwen/co-rsi/issues/24)，各批 PR 只关联、不自动关闭该 Issue。

## 来源与证据

源记录 F_20261203_1133_rsi-lab-display-migration，作者 guoyork（yongkang_guo@pku.edu.cn），随 fork 提交 [ef7ce2d](https://gitcode.com/guoyork/co-rsi/commit/ef7ce2d) 保存。上游适配承接当前契约与上述取舍，不恢复旧 F/B 和生成索引目录。

发货 app.js 的 Node 最小 DOM 行为组 33 passed；离线 corsi-runtime-base:local 镜像中后端相关组 15 passed，61 deselected。源码只读挂载，已有 pytest 依赖，禁用插件自动发现和缓存；覆盖轮次、RRSI 轮号、保留评分、详情 API、用量、比较与轻量首页。未运行本地全量回归、静态检查或真实模型，未更新已安装的 WorkSwarm 插件。

迁入上游时七个实现与测试文件逐字节沿用 ef7ce2d，前序热修复不作为插件改动依赖。证据对应源码行为，真实宿主的字体、滚轮和指针交互仍需安装后确认。


## 2026-12-03：上游门禁调整

按 CodeCheck 的九处诊断手动调整：共享完整保留评分筛选逻辑、拆开复杂条件与推导式、恢复 archive_stat 命名，按字典值排序轮次并避免嵌套键读取。筛选语义、数据字段、计量和轮次不变。调整后相关最小组再次 15 passed，61 deselected；前端文件未变，沿用 33 passed 证据。未运行本地静态检查或全量回归。

validate_document 对本次三个文档的校验被上游既有 .gitignore 中 .agents 规则拒绝，未记为通过，未修改无关忽略规则。上游门禁调整后的最终实现不再逐字节等同于源提交，但来源关系和其余未变部分仍可追溯。

评审修正：详情的保留版本身份不再回退到演化树的 root 展示值；只有正式终态或保留事件提供的身份才过滤评分。无保留事实的旧归档沿用原有评分显示，补充非 root 候选评分用例。前端三个 dist 文件均已包含在初始提交 378def0 中，缺文件意见与实际提交不符。
