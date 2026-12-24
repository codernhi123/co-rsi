---
id: S-40-humanevalplus-judge
type: S
title: HumanEval+ 原生评估与代码裁判规约
author: sun_yuqi
author_email: sunyuqi4@huawei.com
modules: [benchmark-integration, evaluation]
files:
- corsi/adapters/benchmark/evalplus/benchmark.py
- corsi/adapters/benchmark/evalplus/official.py
- corsi/adapters/benchmark/evalplus/isolated_worker.py
- corsi/adapters/benchmark/humanevalplus/benchmark.py
- corsi/adapters/benchmark/humanevalplus/official.py
- corsi/adapters/benchmark/humanevalplus/runner.py
- corsi/adapters/benchmark/humanevalplus/judge.py
- examples/humanevalplus_judge/src/gate.py
- examples/humanevalplus_judge/src/target.py
- tests/unit_tests/adapters/benchmark/humanevalplus/test_humanevalplus.py
- tests/system_tests/adapters/benchmark/test_humanevalplus_native.py
---

# HumanEval+ 原生评估与代码裁判规约

归属 [Benchmark 接入](../designs/D-20261105-benchmark-integration/design.md)，补充 [公共裁判](S-39-configured-judge.md)。通过 Recipe 的 module/name 引用接入，不改变 Evaluator、版本管理或论文量表。

HumanEval+ 与 MBPP+ 分别继承 `corsi/adapters/benchmark/evalplus/benchmark.py` 中的 `EvalPlusBenchmark`。公共层负责准备任务、校验判分脚本快照、调度 Docker 和归档结果。两套适配器各自定义数据范围、容器脚本和报告格式。MBPP+ 的空增强测试例外仅由其适配器声明，HumanEval+ 仍要求两套测试均非空。

## 固定输入与私有边界

prepare 从本地原生 JSONL 选择显式、唯一 task_ids，将函数题面、入口名及完整源码输出要求公开；参考实现、原始和增强测试只写入私有准备产物。默认一次配置使用一个 split；可选 task_splits 必须对每个选中 task_id 恰好指定 train/val/test，不能缺失、重复或多出任务。划分保存在冻结的任务与私有记录中；不公开隐藏测试。判分固定私有数据引用、实际 Docker image ID、runner SHA256、grader_id 和指标定义。create 拒绝不匹配条件；grade 核对任务、内容、划分和 repetition，并核验私有资源摘要。

Target answer 必须为完整 Python 源码。独立模型函数 `judge_solution` 只接收公开题面和候选源码，使用公共结构化裁判；不从 native 读取答案，模型判断不回写原生正确性。

## 原生判分与结果使用

EvalPlus 0.3.1 的 trusted_exec 计算官方参考输出，untrusted_check 按原始和增强输入分别运行，沿用该版本默认最小时限 1 秒与倍率 4。每套报告必须有匹配 task_id、evaluator、输入总数及一致的状态/通过数。base_pass 与 plus_pass 分别表示整套通过；correct 仅两者均通过时为 1。不以测试通过比例、模型质量分或生成 pass@k 替代该指标。

明确的功能失败或原生候选超时是正常判分；设施错误、整项预算耗尽、报告缺失/冲突是 AdapterError，不返回错误答案分数。详细报告与候选源码摘要归档到 grading-evidence；不输出隐藏测试或验证集 public_feedback。

示例 Gate 只处理完整、同条件 Validation 汇总，要求候选全部选中任务正确且正确性严格高于父本。双方都通过不晋升；模型候选胜出不能绕过原生失败。Decision 由已有运行时消费和提交，不允许裁判直接改版本状态。

## 执行与恢复

本地镜像必须已经存在，评分禁用自动拉取。候选代码不在宿主运行；Docker 无网络、只读根、受限 CPU/内存/PID/临时空间。可信评测进程从标准输入读取私有请求并关闭输入，只接受可信题面和参考实现，以容器 UID 0 计算参考输出。限制 OpenBLAS 和 OpenMP 各用一个线程。评测进程和作答进程均须通过 NoNewPrivs 检查。每套测试用 spawn 新建作答进程，先清空补充组、切换至 UID/GID 65534，再校验身份与 Linux 能力。降权或初始化失败按设施异常处理。评测进程保留 SETUID、SETGID 和跨 UID 清理超时进程所需的 KILL。只读挂载的 runner.pyz 包含判分入口和共享降权模块，两者共同参与摘要计算。旧版单脚本的准备记录需用原环境恢复。EvalPlus 仍在作答进程内比较期望输出，使用范围限于受控模型输出。

复用 run_supervised 限制进程输出和执行范围，保留 12 秒清理预算。退出路径删除本次容器并复查；无法确认时 ExecutionUncertain。retry_safe=False，未完成评分不自动重试。已完成报告沿既有框架恢复复用。尚未提供或验证宿主强杀评分中途的容器接管恢复，不将完成后恢复测试当作该保证。

## 验证与范围

[UT](../../../tests/unit_tests/adapters/benchmark/humanevalplus/test_humanevalplus.py)验证两套测试、私有准备、身份不匹配、设施失败、冻结条件与 Gate；[ST](../../../tests/system_tests/adapters/benchmark/test_humanevalplus_native.py)验证真实容器中的正式评分、已完成恢复、不重复归档、超时和私有文件访问失败。

[使用方式](../../../examples/humanevalplus_judge/README.md)说明配置和运行边界；[实施记录](../notes/N-20261208-general-judge.md)记录具体实验。当前是函数级代码场景和 Recipe 接入，不代表 SWE-bench 仓库级修复、Experiment 自动装配或任意代码语言已支持。
