# 平台记录与结果解释

RSI Lab 读取正式运行记录，并用过程事件补充执行进度。解释实验时分别回答：实验是否已有终态、执行是否仍在运行、读取的数据是否新鲜。本文件提供当前 detail 返回字段与存储的对应关系。

## 运行目录与数据来源

平台根目录就是 CO-RSI 仓库根目录。Lab 创建的运行挂载宿主目录，外部容器运行则先复制展示所需文件到本地镜像副本。以 detail 返回的 run_root、run_dir 和 container 为准。

```text
local_runs/.rsi_lab/configs/generated/<name>.yaml   # Lab 生成配置
local_runs/<name>/
  experiment/                       # 当前 Experiment Runner 输出目录
    input/                          # 冻结配置与准备输入
    run/                            # 正式运行目录
    reports/                        # Experiment 派生报告
  logs/lab-{prepare,run}.log         # Lab 捕获的容器输出
  result.json                       # 命令输出副本
```

旧运行可能使用顶层 `input/`、`run/` 和 lab-init.log。正式 run 目录包含 archive.jsonl、runtime/、evaluations/、usage/、snapshots/ 与 logs/；过程事件位于 `observability/events-*.jsonl`。

外部容器同步 archive.jsonl、runtime/、logs/、evaluations/、usage/、observability/ 和 run-format.json。副本用于展示，恢复使用原正式运行目录。`container.state=volume` 表示原容器已删除，仅从卷读取。

## 实验结果、执行状态与同步

正式结果来自 Archive 中 `runtime_recorded` 对 `run:finished` 的引用，并校验文件摘要。日志中的 run_left 记录运行作用域退出。

| detail 字段 | 含义与解释方式 |
| --- | --- |
| experiment_status | finished 表示读到正式终态，否则 unfinished；继续读取 result.reason 判断结束原因 |
| execution.status | running、stopping、stopped、interrupted、failed、exited 或 unknown，表示当前执行情况；unknown 表示执行状态待确认 |
| status | 兼容展示字段，有正式结果时为 completed，否则使用执行状态；评估完整性与成绩分别读取 |
| result | 已提交的运行终态，检查 reason、完成范围与 final_audit 等实际字段 |
| sync | 同步时间与同步错误；刷新失败时可能仍展示旧副本 |
| archive_error | 正式记录或引用文件的读取问题，应随结果一起报告 |
| resume_available | 存在可提交恢复的入口提示，恢复时由框架检查身份与期限 |

同一实验可能已有正式终态，而容器仍在退出；应同时报告结果和执行状态。没有正式终态且执行已停止时，表述为“实验未完成，执行已停止”，按运行操作资料选择恢复入口。

## 调用、worker 与过程事件

attempt 表示一次演进尝试；call 表示一次算子调用；worker 表示某次受管执行。同一阶段可以有多个 call，一个 call 可以关联多个执行与评估。调用提交结果后才完成，worker 退出后仍可能有后处理。

| 字段 | 使用方式 |
| --- | --- |
| calls | 按 call_id 区分调用，读取 stage、role、attempt_id、status、finished_at、result 和 reason |
| calls[].workers | 按 execution_id 区分执行；查看执行状态、last_event、events；调用状态读取 calls[].status |
| phase.current_calls | 未完成调用的标识列表，包括等待或中断的调用；结合 calls[].status 判断正在运行的对象 |
| phase.concurrency | 保存配置中的 max_operator_calls 和 max_active_workers；null 表示缺配置证据 |
| events | 正式事件与过程事件的近期摘要，最多 1,000 条；单个调用或 worker 的 events 最多保留 100 条用于展示 |
| observation_status.warnings | 过程记录存在过期、缺失或不可读片段；正式结果独立读取 |

`attempts[].stages` 是兼容的阶段摘要，同阶段多次调用仍可能只保留最后一个状态。并发汇报使用 calls；活跃 worker 数按调度记录统计。

页面事件 API 支持按 archive/observations 分页，并按 call_id、execution_id 过滤。使用返回 cursor 继续，遇到 has_more=true 即使本页 events 为空也继续读取，因为 limit 同时限制扫描条数。gap=true 表示读取不完整；跨页或重复请求按 record_id 去重。

## 正式记录与日志

Archive 每行为含 sequence 与 event 的 JSON；event.kind 决定含义。runtime 记录保存结构化调用身份与状态，过程事件补充执行细节，已提交终态保持不变。

| kind 或记录 | 用途 |
| --- | --- |
| runtime_recorded | 引用 recipe:identity、run:finished、调用 identity/terminal、批次 plan 等运行记录 |
| attempt_started / attempt_finished | 尝试的开始、结束与原因 |
| stage_result / call_result | 阶段结果与调用完成；新调用的 call_result 在后处理完成后提交 |
| evaluation_recorded | 评估标识、purpose 划分、metrics、complete 和 coverage |
| usage_recorded | 引用已提交用量，按运行与调用身份去重 |
| snapshot_recorded / version_promoted | 版本保存与晋升 |

日志读取使用 detail.logs 返回的文件名，通过 monitor log 的 offset 与 next_offset 增量读取。runtime.log 用于定位 run_error、execution_dispatch 等诊断信息；执行状态读取 detail.execution。

## 评分、用量与对比

Train 为优化提供依据，Validation 用于候选选择，Test 为最终留出评估。TrainProbe 仍属于 train，不计入 Validation 曲线。接受条件由实际 gate 组件与配置决定。

- metrics 名称由 benchmark 决定；读取返回键和场景定义。latest 可能来自非完整评估，解释时检查对应 evaluation.complete 与 coverage。
- detail.metrics.val/test 选择对应划分中 complete=true 的记录；没有完整记录时显示缺失。
- usage 只统计 usage_recorded 引用且摘要校验通过的文件，按 `(run_id, call_id)` 去重。未被正式引用的 usage 文件不计入统计。
- known_tokens 是已知小计。complete=false 时检查 incomplete_usage、unknown_call_counts、unmetered 和 errors；无记录时标注用量未知。
- 费用从框架报告读取，核对价格依据、已知费用和完整性；缺失费用标注未知。
- 对比时核对数据划分、模型、题数、评估完整性和预算。缺少 Test 时标注最终留出尚未完成。

源码追溯位于 `corsi/lab/tools/rsi_lab_records.py`（读取、关联与去重）、`rsi_lab_core.py`（详情、对比与同步）和 `rsi_lab_api.py`（页面路由）。本文件解释当前行为，操作步骤见同目录的[运行操作](run-operations.md)。
