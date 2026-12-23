---
id: S-29-local-qa-inputs
type: S
title: 用户问答数据准备规约
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
modules:
- benchmark-integration
files:
- corsi/adapters/benchmark/registry.py
- corsi/adapters/benchmark/hotpotqa/data.py
- corsi/adapters/benchmark/hotpotqa/benchmark.py
- corsi/adapters/benchmark/searchqa/benchmark.py
- corsi/application/experiment.py
- corsi/application/experiment_run.py
---

# 用户问答数据准备规约

本规约描述 Experiment 的 `benchmark.config.source: local` 问答接入，覆盖 SearchQA、HotpotQA、NQ、TriviaQA、MuSiQue。所属模块见 [D](../designs/D-20261105-benchmark-integration/design.md)，运行准备公共接口见 [S-24](S-24-adapter-preparation.md)。它不约束 CANNBench、论文任务或内置 AIME 的输入格式。

## 1. 来源与评分绑定

| 名称 | `scoring` | 实现入口 |
| --- | --- | --- |
| `searchqa` | `skillopt_hard_f1` 或 `text_em_f1` | [data.py](../../../corsi/adapters/benchmark/searchqa/data.py)、[benchmark.py](../../../corsi/adapters/benchmark/searchqa/benchmark.py) |
| `hotpotqa` | `hotpot_answer_em_f1` | [data.py](../../../corsi/adapters/benchmark/hotpotqa/data.py)、[benchmark.py](../../../corsi/adapters/benchmark/hotpotqa/benchmark.py) |
| `nq` | `text_em_f1` | [data.py](../../../corsi/adapters/benchmark/nq/data.py)、[benchmark.py](../../../corsi/adapters/benchmark/nq/benchmark.py) |
| `triviaqa` | `text_em_f1` | [data.py](../../../corsi/adapters/benchmark/triviaqa/data.py)、[benchmark.py](../../../corsi/adapters/benchmark/triviaqa/benchmark.py) |
| `musique` | `musique_answer_em_f1` | [data.py](../../../corsi/adapters/benchmark/musique/data.py)、[benchmark.py](../../../corsi/adapters/benchmark/musique/benchmark.py) |

SearchQA 用 `variant: skillopt-hard-f1` 或 `variant: text-em-f1` 选择对应评分协议。其余数据集的评分由 `use` 绑定。内部评分名称来自[注册项](../../../corsi/adapters/benchmark/registry.py)匹配，不根据 Harness 或文件名猜测。SearchQA 的内置 `skillopt2000` 来源继续存在，与本地输入分开选择。其余四项在此注册入口要求本地文件。

最小 Benchmark 配置片段如下；文件路径相对于配置来源解析。这不是可单独执行的完整 Experiment。

```yaml
benchmark:
  use: hotpotqa
  config:
    source: local
    splits:
      test: data/test.jsonl
```

## 2. 成员与切分

| 条款 | 条件 | 保证或拒绝行为 |
| --- | --- | --- |
| QA-1 | 本地输入 | `config.splits.test` 必填，仅接受 train、val、test；声明的文件必须提供非空记录 |
| QA-2 | 解析 JSONL | 以 LF 分隔记录，跳过空白行；每条必须为 JSON 对象。字符串内 Unicode 分隔字符不作为新记录 |
| QA-3 | 生成任务 | 保留文件内的记录顺序；跨已提供切分拒绝重复任务 ID 或规范化问题分组，不承诺识别所有语义同题 |
| QA-4 | 数量配置 | 未声明 counts 时从输入推导；显式 counts 须与实际成员数量及提供的切分一致 |
| QA-5 | 训练选择 | 本地准备不使用 seed 重新抽样或切分用户成员；训练阶段的采样按所属算子规则执行 |

切分是否足以运行由 Experiment 校验，不由数据文件名决定：

| 调用条件 | 必需切分 |
| --- | --- |
| 仅评估且未提供 Train | Test；可提供 Val |
| 普通演进，或非 OPRO 配置提供了 Train | Train、Val、Test |
| 本地 OPRO 演进 | Train、Test；Val 可省略 |

OPRO 例外见 [experiment.py](../../../corsi/application/experiment.py) 的 `local_train_search` 分支及 [OPRO 用例](../../../tests/system_tests/run/experiments/test_user_qa_inputs.py)。历史 F 中“Train 必须配 Val”的笼统说法不适用于当前 OPRO 路径。

## 3. 准备产物与内容身份

本地 QA 转换后生成以下数据布局，具体运行外层目录由 Experiment 管理：

```text
dataset/
├── manifest.json   # 来源、scoring、成员顺序、数量与摘要
├── test.jsonl      # 必需，转换后的 Test 记录
├── train.jsonl     # 提供 Train 时生成
└── val.jsonl       # 提供 Val 时生成
```

转换后的 JSONL 包含准备判分所需的私有字段，不可直接作为 Target 输入。适配器再将 prompt 投影为 `Task.public_input`，将答案写成私有产物，并保存来源 manifest 的私有副本。

| 记录 | 核验内容 |
| --- | --- |
| `inputs` | 原始切分文件的 SHA-256；规划后、发布前不得静默替换输入 |
| `members`、`counts` | 转换后成员及顺序、各切分数量 |
| `sha256` | 转换后 JSONL 字节摘要 |
| `scoring`、`selection`、`dataset` | 判分协议、成员选择方式和数据集身份 |
| runtime 身份 | 参考答案准备结果与来源产物摘要共同参与 |

`verify_local_dataset` 核对格式、数据集与 scoring、成员、数量及文件摘要；身份或内容不一致时拒绝准备。代表实现见 [HotpotQA data.py](../../../corsi/adapters/benchmark/hotpotqa/data.py)与 [benchmark.py](../../../corsi/adapters/benchmark/hotpotqa/benchmark.py)。

## 4. 失败与恢复边界

| 已有状态 | 后续动作 | 保证 |
| --- | --- | --- |
| 规划完成、输入尚未发布 | 核对原始文件与已固定摘要 | 输入改变时停止，不用新字节冒充原计划 |
| 输入已经发布 | 按运行记录恢复 | 使用已保存输入；原始用户文件可以不再存在 |
| 运行已有已完成评估 | 按评估恢复协议读取 | 已完成结果不因用户再次执行 resume 而重复请求 |
| 旧 FlashRSI 数据来源 | 新建入口拒绝并提示迁移 | 不静默换题集；旧运行处理见 [相关设计](../designs/D-20261105-benchmark-integration/design.md) |

准备提交与原运行恢复仍由 [S-11](S-11-recipe-assembly.md)和评估层维护；上述条款只是本模块向这些流程交付的数据保证。

## 5. 验证入口

本地 QA 用例使用合成输入验证。运行与恢复由 [系统测试](../../../tests/system_tests/run/experiments/test_user_qa_inputs.py) 覆盖，输入校验和旧入口拒绝由 [单元测试](../../../tests/unit_tests/run/test_user_qa_input_validation.py) 覆盖。

| 用例 | 对应保证 |
| --- | --- |
| `test_musique_test_uses_user_order_and_private_aliases` | 顺序与 Unicode 内容保留、答案隔离、移走原文件后恢复、完成结果不重发 |
| `test_searchqa_train_executes_with_skillopt_scoring` | 实际 Train/Test 题面及所选评分协议 |
| `test_duplicate_members_and_replaced_inputs_are_rejected` | 重复成员与发布前输入替换被拒绝 |
| `test_opro_uses_local_train_and_test_without_validation` | OPRO 的 Train/Test 例外 |
| `test_retired_experiment_reports_migration_before_creating_output` | 旧来源拒绝时不创建输出目录 |

仓外资源交付需要在独立安装环境中核对。
