---
title: CANNBench 官方评分适配
author: guoyork
author_email: yongkang_guo@pku.edu.cn
type: S
id: S-16-cannbench-grading
modules:
- cannbench
files:
- corsi/adapters/benchmark/cannbench/benchmark.py
- corsi/adapters/target/cannbench/client.py
- corsi/substrate/process/command.py
- examples/cannbench/src/optimize_brief.py
- examples/cannbench/src/grade_project.py
- corsi/adapters/benchmark/cannbench/feedback.py
---


# CANNBench 官方评分适配

模块机制与相邻边界见[Design](../designs/D-20261109-cannbench/design.md)。

## 输入与评分

一个 Task 对应一个算子。Target 归档源码工程 tar.gz，执行官方测量并返回 `score_receipt`、原始报告和日志。Benchmark 检查快照、任务内容、重复次数、条件身份、工件 SHA-256 与原始分数后接纳；有回执时正式 `grade()` 不启动测量；无回执时调用同一测评执行器一次，再校验接纳。流程回归测试在外部执行边界提供测试产物与报告。


配方统一选择 `use: cannbench`，并显式指定 `variant`。`operator-split` 为 Train、Validation 和 Test 选取互斥算子。`fixed-operator` 为同一算子准备两个独立任务，Train 和 Validation 使用同一公开套件。准备结果冻结模式、任务、用例策略和指标。恢复评分器时核对冻结的任务和运行身份，报告读取已提交条件。

official 通过 `client.py` 将工程解包至独立目录，并在本地或 SSH 验证机上执行配置的官方评测命令。仅接收 `result_stage=final`、`contains_performance=true`、含唯一算子且 `rel_path/operator` 匹配当前 Task 的报告。总 case 数须为正整数，passed/failed 非负且和等于总数。`correct=passed_cases/total_cases`，`score=overall_score`；分数须有限且非负，不截断超过 100 的合法官方分数。不重新实现 HAP 公式，不将中间精度报告当正式性能评分。

精度失败的已完成正式报告保留官方部分分数；该适配器不额外承诺“必须全部精度通过才接受”，晋升条件由上层 Gate 定义。缺失或不可用的正式报告作为 AdapterError，不伪造测量结果。

## 官方结果的公开反馈

固定算子模式在 grading conditions 固定 feedback_policy=cannbench-public-v1。成功评分或判分终态失败可显式发布 public_feedback：仅公开规格中可定位 case 的 shape/dtype/attrs、elapsed_us、baseline_perf_us、speedup、perf_score、t_hw_us、精度通过状态及聚合误差、已知失败类别与编译诊断行。编译信息仅提取诊断行，脱敏凭据与路径，不复制源码片段。未知 case、张量值、checker 自由文本、原始日志、嵌套原始 profiler 对象均不公开。无流水指标时明确 profiler.available=false。

Evaluator 只转存 Benchmark 显式发布的反馈；Train、Validation 和 Test 的消费权限见 [S-05](S-05-evaluation-engine.md)，领域诊断使用方式见 [S-17](S-17-cannbench-product-tuning.md#显式公开诊断反馈)。

## 远程执行

`eval.kind=ssh` 使用独立 `remote_workdir`，通过二进制 SSH stdin/stdout 传输源码和报告，不通过 PowerShell 文本管道传输 tar。未指定 `password_env` 时使用系统 OpenSSH，保留 askpass；指定时从进程环境读取密码并使用可选 `cannbench` extra 中的 Paramiko。凭证不写入 Recipe 或准备身份。Paramiko 使用系统 known_hosts 并拒绝未知主机。

准备身份固定命令、工作目录、设备、主机、用户、远程目录与超时。恢复时检查完整评分配置身份；身份不包括密码、askpass 程序路径。修改评分命令等条件后需新建运行。

命令执行后保存 exit code、stdout/stderr 和 timeout 状态；成功评分归档源码引用、正式 JSON 引用和执行日志引用。报告目录中的 `prof_data` 留在远端，避免深层 profiler 路径在 Windows 展开失败；其他报告和日志下载到本地。超时不构成成功评分，远程命令应使用 `timeout` 确保子进程最终退出，SSH 派发后的超时或传输中断产生远端终态不确定的证据，禁止按可重试失败重新派发。

## 指定验证环境

示例 `examples/cannbench/grading.ssh.example.yaml` 使用 verifier.example.invalid、现有 `/srv/cannbench/venv`、`/srv/cannbench/cann-bench`，先 source CANN 环境，再运行官方评测脚本。示例使用设备 6 及独立 flock 锁，锁只协调使用同一锁文件的调用，不能阻止其他评测程序占用设备或改装共享包。数据集本地路径需按部署修改，远端 task 版本须与准备时一致。

默认命令将本次 project 和评测仓 src 显式放在 PYTHONPATH 首部，使评测子进程优先加载本次构建的候选包，降低共享 venv 中其他 cann_bench 安装对模块搜索路径的干扰。Torch/torch_npu 等依赖仍来自指定 venv；此设置不隔离其他任务对 venv 或 NPU 的并发修改。

`examples/cannbench/grade_project.py` 为已有算子产物的单算子验收入口。它准备单个任务，交给同一评分器执行官方测量。证据目录必须不存在，保留 preparation、源码、正式报告与 result.json。单算子评分配置显式声明 `variant: operator-split` 并只选一项。

固定算子演进的 Benchmark 适配器同时提供公开逐例反馈和受管诊断测量。代表性 profiling、主动公开 case 测量和隔离微实验复用同一指标投影。调用条件见 [S-17](S-17-cannbench-product-tuning.md#benchmark-测量能力)。

## 执行评分回执与恢复

准备阶段将 CANN 的公开测量配置冻结在 execution conditions；模型、SSH 密码仍只通过
环境变量引用读取。Target 同时获得公开 runtime/grader 身份，用于绑定评分回执。
`CannBenchProduct` 执行当前源码，`CannforgeAgent` 在生成工程后执行测量，两者都返回
绑定本次版本、题目和重复号的回执。无回执时 Benchmark 调用测评执行器一次；已有回执时拒绝错条件、错题目、被修改的
工件、非最终性能报告及报告分数不一致，不因坏回执回退重测。

执行阶段承担 `eval.timeout`；正常回执接纳路径使用 60 秒配方预算。依赖缺回执测评的
手写配方须为 grading_timeout 预留测评时间；实例默认采用 eval.timeout。因无回执分支
可能执行物理测量，Benchmark 不声明 retry_safe，失败不盲目重复派发。固定算子的
按需 profiling 随执行实现迁移；设备派发交给实际测量执行侧。
显式 Benchmark 探针方法保留为执行器的兼容入口，正式 grade 与探针调用分开。
配方生成器同步执行/判分时限；旧手写配置需为执行预留测量时间。实现与准备身份变化
要求新建运行，不自动迁移已有冻结运行或把缺少评分回执的旧输出当作新协议输入。

缺回执的回退直接调用 `CannBenchExecution.score_project`，不调用 `Target.execute`，
不递归调用 `grade()`。测评返回后只进入校验；测评失败直接向上传播。显式空回执或坏
回执不等同于缺失，均报错而不回退。这是同一可选评分回执契约，不是框架中的 CANN 特例。
