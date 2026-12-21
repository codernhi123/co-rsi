# 运行报告

运行报告从正式归档与已提交评测重建，读取、刷新或比较无需启动模型或评分器。报告生成与比较实现位于 [src/corsi/reports/reading.py](../../../src/corsi/reports/reading.py) 与 [src/corsi/views/comparison.py](../../../src/corsi/views/comparison.py)；方法论与四项可比性条件见 [评估、版本比较与结果解释](../explanation/evaluation-and-comparison.md)。

## 生成的产物

| 路径 | 用途 |
| --- | --- |
| `README.md` | 面向人的运行总览：成绩、完成题数、候选尝试表、选中版本、最终 Test 状态与用量汇总 |
| `changes.md` | 各尝试相对父本的实际文件修改摘要、来源尝试与参考评测链接 |
| `reports/report.json` | 面向程序的结构化报告，作为 `corsi report --format json` 与 `--compare` 的数据源 |

`corsi report --output RUN --refresh` 重新生成阅读页；`corsi report --output DIR --index` 为托管实验目录生成汇总与索引。

## `reports/report.json` 核心字段

| 字段 | 含义 |
| --- | --- |
| `selected_version` | 最终选中交付的候选快照 ID |
| `final_complete` | 托管实验的最终 Test 审计是否完成（直接 Recipe 对应 `final_audit.complete`） |
| `attempts` | 每轮尝试的记录列表，包含父本、候选快照、阶段状态、终态理由、验证裁决与来源引用 |
| `evolution_tree` | 从归档重建的公开演化树投影（父子关系、深度、子分支数、正式分数、方向与选择理由），不含 Test 与私有评分项 |
| `search_decision` / `selected_search` | 使用候选搜索编排时，单次尝试与最终选中版本关联的算法裁决状态与参照评测引用 |
| `usage_context` | 按阶段、角色（`model_roles`）与实际请求模型汇总的 Token、物理调用次数与费用估算（缺失单价或未知用量显式保留未知值） |

## 比较两次运行

`corsi report --output CANDIDATE --compare BASELINE` 在输出可比结论前执行以下核验：

- 两次运行均须拥有完整的最终 Test 结果（`final_complete` 与单次完整 Test 审计）。
- 初始快照、Test 任务成员与内容身份一致。
- 评分协议（`grader_id`、`metrics`、失败分）与运行条件身份（`runtime_id`）匹配。
- 实际答题模型一致（`check_actual_models`）。

任一核验失败时命令拒绝给出优劣结论并报告差异项。

## 诊断与产物清单

- 运行时明细日志位于实验目录的 `logs/`（或直接 Recipe 的 `logs/runtime.log`）。
- 沙箱与网关回收的私有执行产物清单可通过 `corsi.reports.reading.execution_artifact_manifests(archive, record_id)` 查询，并经 `Archive.read_artifact_range(...)` 按字节分段读取。
