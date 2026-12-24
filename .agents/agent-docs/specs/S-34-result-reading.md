---
id: S-34-result-reading
type: S
title: RSI Lab 结果读取与缓存规约
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
modules:
- rsi-lab
files:
- corsi/lab/tools/rsi_lab_core.py
- corsi/lab/tools/rsi_lab_api.py
- corsi/lab/tools/rsi_lab_records.py
- corsi/report/records.py
- tests/unit_tests/plugins/rsi_lab/test_rsi_lab.py
- tests/unit_tests/plugins/rsi_lab/test_run_loading.py
---


# RSI Lab 结果读取与缓存规约

本规约从 [S-33 作业控制](S-33-run-control.md)拆出结果展示、同步和缓存逻辑，沿用原署名。控制操作仍由 S-33 维护；本规约不授予修改正式归档的能力。所属设计见 [D](../designs/D-20261123-rsi-lab/design.md)。

| 读取入口 | 首次或失效时 | 复用边界 |
| --- | --- | --- |
| 列表 | 枚举执行与本地轻量归档状态 | 不触发完整容器复制 |
| 详情 | 同步必要摘要并读取共享投影 | 按文件签名、远端 revision 或终态身份核对 |
| 调用记录 | 通过 call_id 定位正式引用，验证路径和摘要 | 独立不可变缓存，最多 65536 字节一页 |
| 概览 | 无快照时同步生成；过期时后台更新 | 按平台 root/limit 隔离，generation 阻止旧任务回写 |

## 1. 结果与同步

实验记录、详情和 Agent 使用 `config.round_limit` 展示计划轮数，保留 `max_attempts` 作为配置上限。无法确定计划轮数或当前轮次已超过旧计划时，只显示当前轮次。提前停止不改变计划轮数。

列表和详情优先采用从 1 开始的显式轮号，其次将从 0 开始的整数 `evolution_round` 转为显示轮号，缺少轮号时再从尝试编号推断。MemEvolve 同轮候选共用一个轮号，部分候选结束时该轮仍未完成。

已有正式结果且所选版本的最终 Test 评测结束、覆盖率为零时，实验列表和详情均显示失败，并保留进程退出状态与正式结果。详情提示新建实验，禁止直接恢复。探针、展示评测和轮内评测不参与此判断，覆盖率完整的零分仍是有效成绩。

`GET /api/run` 返回调用、关联 Worker、近况事件、归档结果、执行状态及同步状态。同阶段多个调用按 `call_id` 分别展示，阶段仅用于分组。正式事实与过程事件都只读，通过正式记录及检查过的引用投影。新格式 `stage_result` 只证明算子执行，调用的后处理终态用 `call:*:terminal` 或 `call_result` 判断；缺过程事件保留正式调用，未确认的 Worker 可显示未知。 `runtime:run:finished` 给出已提交的运行终态及理由。预算耗尽与正常完成分别展示。

`evaluation_recorded` 决定评估身份、用途、指标和完整性。完整的 Test 才显示为最终评估结果；TrainProbe 显示为 Train 子集。用量读取已提交的 `usage_recorded` 并按 `(run_id, model_call_id)` 去重，区分部分、未知和未计量。事件页使用 `GET /api/events` 的归档与过程流游标，可按 `call_id`、`execution_id` 过滤。API 游标绑定运行、流、文件和字节偏移，过滤掉的事件仍推进扫描位置。运行身份取自正式归档中首条具有有效身份的完整事件。`run_id` 和用于去重的 `record_id` 均须为非空字符串。遇到完整坏行时跳过该行、推进字节游标并返回 `gap`。过期段和残缺尾部也返回缺口，未写完的尾行等待下次读取。框架的事件存储及基础读取见 [S-14 事件基础链路](S-14-runtime-logging.md#6-事件基础链路)。

本地运行直接读目录。外部容器将归档、运行状态、评估、用量、观测、日志、格式和必要身份同步到暂存目录，核对引用后发布镜像。同步失败保留最后一次成功镜像及其时间，页面显示本次错误。后续成功同步可以读到上次尚未展示的归档用量，即使容器已退出。缺少必需引用时标明结果不完整。无需复制 Worker 全部工作区或凭据；分页游标用于读取。

### 群体结果与原生用量

群体详情的 `group_series` 按已完成轮次提供每个角色的保留版本成绩。第 0 点取基线报告。角色晋升时取候选报告，其余状态取本轮父本报告。选中的报告缺少指标时，分数为 `null`。曲线点另附候选成绩、裁决状态和原因。

原生会话 Token 从受管交付的 `native-usage` 工件读取，按会话和轮次去重，在 `usage.native` 和 `reported_tokens` 单独展示。费用、费用完整性和预算沿用正式计量记录。列表、首页、详情和比较使用同一显示用量，未知显示为 —，观测到的零显示为 0。旧运行可从 Jiuwen `session_token_usage.sqlite3` 的只读快照恢复，在 `logs/native-usage.json` 保存带 `run_id` 的补充记录。

群体曲线统一使用实线，以颜色区分角色；全部显示时曲线及点的不透明度为 0.55，单独查看时为 1。相同成绩允许几何重合并混色，不偏移或改写数据。点击角色图例可单独查看，再次点击恢复全部；切换实验重置选择。

验证入口见 [Lab 停止、恢复与同步测试](../../../tests/unit_tests/plugins/rsi_lab/test_rsi_lab.py)。外部接管、同名容器替换及卷保留见 [接管测试](../../../tests/unit_tests/plugins/rsi_lab/test_external_run_control.py)。外部容器接管与卷保留另有 [真实 Docker 验证](../../../tests/system_tests/plugins/rsi_lab/test_docker_adopt.py)。自建作业的真实容器停止和恢复见 [Docker 集成测试](../../../tests/system_tests/plugins/rsi_lab/test_rsi_lab_docker.py)。




### 列表读取开销边界

实验列表只枚举Docker执行状态、已有本地归档摘要和镜像元数据，不触发运行容器或已停止adopted容器的完整归档复制。首次尚无镜像的列表项可显示执行状态与data_loaded=false；用户打开详情时由既有同步入口取得归档。列表中的归档摘要允许保留最近成功同步值，不因列表轮询重复执行docker cp和完整归档解析。


### 详情摘要、懒读与终态复用

按运行名打开助手时，详情与助手面板共用该运行的公开摘要。归档中的 Recipe 身份提供 Target 和 Worker 绑定、可编辑规则摘要，已准备的 Benchmark 提供分割题量和指标声明。检查点分支从 checkpoint_imported 读取来源检查点。投影核对引用摘要，只返回展示字段，保留冻结评估的不可编辑语义；缺少历史绑定时不借用其他会话的配置。

详情首页通过轻量公共投影返回阶段、评测、演化树、用量与运行状态，不解析调用identity或start请求中的完整输入、不内联结果正文和Agent会话日志。完整输入、结果和Agent日志由/api/call-record按归档call_id选择，返回最多65536字节原始归档JSON分页；路径必须来自本运行正式引用并验证SHA256。前端展开/切换时才请求，正文可以翻页，独立缓存不能随摘要镜像替换丢失。

摘要解析按文件size/mtime_ns签名复用并返回副本，归档及观察/用量变化失效。Docker摘要同步以本运行锁隔离；运行中remote revision未变不复制，已停止运行的FinishedAt和成功摘要版本相同时不复制；手动refresh和容器重启变化可重新同步。支持Python和volume的运行仅同步摘要依赖，原始大产物留在运行归档；旧容器首次复制兼容路径保留。缓存不改变正式归档或运行实现身份。


### 概览成功快照

概览复用轻量状态和配置摘要，不读取完整调用输入或同步容器归档。以平台根目录与limit隔离内存/磁盘快照，保留generated_at；原8秒TTL过期后先返回最近成功概览并后台单次重建。无缓存时同步生成，后台失败不丢弃旧结果。overview_cached/overview_refreshing标示缓存来源与刷新状态，启动插件/记录读取器版本变化使旧持久缓存失效。

配置摘要按输入配置、编译Recipe、正式identity及相关启动元数据的签名缓存（最长60秒），状态变更不重复解析未变配置。接管/删除实验需使内存和磁盘概览失效，后台刷新不得跨失效generation发布旧快照。


### 通用Agent用量覆盖

WorkSwarm通用Agent以归档绑定session_id的原生usage_events计量，不以上下文长度估算；request_id去重，缺失字段保留未知。插件对原生session/sequence去重。agentic_session_sqlite来源的原生合计可与独立框架known_tokens合并，reported_source表明来源；reported_complete必须同时满足正式用量覆盖和原生回执完整，不能把部分会话完整误标为全实验完整。日志恢复旁路必须绑定本运行run_id，仅作为已观测用量，不等同费用账单。


## 验证与经验

[读取与缓存测试](../../../tests/unit_tests/plugins/rsi_lab/test_rsi_lab.py)覆盖轻量摘要、分页与哈希、同步失败保留镜像、概览副本隔离与删除竞态。原问题及测量范围见 [N](../notes/N-20261126-lazy-run-detail.md)。

## 实验列表与概览的分阶段加载

GET /api/runs 默认返回原完整列表；可选 light=1 仅返回运行元数据、当前可观测执行状态或上次确认的终态和已有用量快照，并带 summary_pending=true。该响应不读取评分/用量引用、不核对全部历史容器的退出状态，execution.source=overview 表示导航摘要，不是重新确认的执行回执。页面先展示这些行，再后台补齐完整列表。

完整列表可选 `summary=1`，每行的 `summary` 随同该运行返回配置、轮次、保留版本、验证和测试成绩及趋势。`light=1` 优先，仅返回首屏元数据。未声明主指标时，单一数值指标可以按其名称展示。多指标中的无名评分保留原数值，不推断为正确率。列表与概览共用保留版本及完整评测的筛选逻辑。

概览使用相同元数据发现方式，只为首屏 limit 个运行读取摘要。完整列表和可见概览复用 .rsi_lab/run-summaries 的派生缓存，以 archive.jsonl、run-format.json、logs/native-usage.json 和镜像元数据的 size/mtime_ns 为失效依据；停止运行可保存原错误显示。缓存版本还绑定当前核心与投影源码哈希，旧实现的摘要不能直接作为新评分契约的结果。归档提交、补充用量及显式镜像刷新后重建；详情与恢复继续读取正式归档，派生缓存不承担结果或恢复权威。


### 历史副本与过期运行状态

轻量列表和概览不得以旧 runtime.log 的 run_entered、preparing 或 jobs.json 中单独的 running 标志作为当前运行证据。运行中来自当前存活的受管进程、流水线或 Docker 实时列表；缺少证据时为待确认，不能继续宣称运行中。完整列表仍通过执行检查与正式结果决定受管运行的终态，保留退出确认及最终用量要求。

明确迁入的只读历史副本可在运行目录保存 .rsi-lab-archive-copy.json：kind=archive-copy，status 为 archived/completed/stopped/failed/interrupted，archive_signature 为 archive.jsonl 的 [size, mtime_ns]。标记仅用于无作业和容器控制绑定、且未观测到当前执行的记录。存在正式终态时沿用其状态；缺少终态时 archived 显示为“归档副本”，不推断成功。该展示来源为 execution.source=archive_copy，列表和详情一致，不生成可被恢复运行沿用的终态执行缓存。归档变化使标记失效；实际执行证据优先。标记不修改正式归档、不授予原容器控制权。

完整列表仅为已有受管作业执行必要的退出归档同步，不为新发现的无作业绑定旧容器批量复制归档。打开详情仍可沿原同步入口读取需要的记录，避免一次列表刷新被所有历史容器复制阻塞。
