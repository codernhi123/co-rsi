---
title: CANNBench 产物优化设计
author: guoyork
author_email: yongkang_guo@pku.edu.cn
type: D
id: D-20261109-cannbench
modules:
- cannbench
files:
- examples/cannbench/src/optimize_operator.py
- examples/cannbench/config/operators.yaml
- corsi/adapters/benchmark/cannbench/benchmark.py
- corsi/adapters/benchmark/cannbench/device_selection.py
- corsi/adapters/benchmark/cannbench/tools.py
- corsi/adapters/target/cannbench/client.py
- corsi/adapters/target/cannbench/execution.py
- examples/cannbench/src/gate.py
sources:
- id: S_17_cannbench-product-tuning
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 88c63fc73b930bbfe2bb2dccb74c09d1d2ff52f4
- id: F_20261126_1135_transpose-baseline
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 41a92fe0c443f422dc4b0fc3062f3f18cea9bd66
- id: F_20261109_1222_cannforge-product-loop
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: e8e2474b11dc7f770cbffc444a38f9e679d02578
- id: F_20261110_1610_cannbench-profiling-api
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: d5ba90cafa540903c787cc0ffcc3d365a9201359
- id: F_20261120_1441_cannbench_diagnosis_plan
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 4fe7a66179b6794993cf1ce9e70b6e2ea9ff5c05
- id: F_20261109_1456_cannbench-runtime-image
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 88d42129ec80a2b38a1c24fe092252f14fafd8a3
- id: F_20261109_1150_cannbench-official-grading
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 5017df121b76a720c6c4bd4753eebd909093cdc2
- id: F_20261110_1520_cannbench-two-agent-operators
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: e7cae35e65078620a9fb9a71c443915e9033f202
- id: F_20261110_1500_cannbench-950dt-knowledge
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: b2a87b953f81a10e08e3face7da3267a71f49f83
---


# CANNBench 产物优化设计

CANNBench 场景用通用产物算子修改固定算子源码，由 Target 在指定设备执行官方正确性和性能测量，Benchmark 校验原报告并接纳分数。

## 职责与代码

固定算子源码、官方评分、受管探针与准入。跨模块接口沿所属 Spec 维护。

```text
./
├── examples/cannbench/
│   ├── config/
│   │   └── operators.yaml  # 通用阶段绑定
│   └── src/
│       ├── optimize_operator.py  # 运行装配与恢复
│       ├── checks.py  # 交付检查
│       └── gate.py  # 领域准入
└── corsi/adapters/benchmark/cannbench/
    ├── benchmark.py  # 官方评分
    └── tools.py  # 受管探针
```

[optimize_operator.py](../../../../examples/cannbench/src/optimize_operator.py) · [operators.yaml](../../../../examples/cannbench/config/operators.yaml) · [benchmark.py](../../../../corsi/adapters/benchmark/cannbench/benchmark.py) · [tools.py](../../../../corsi/adapters/benchmark/cannbench/tools.py) · [gate.py](../../../../examples/cannbench/src/gate.py)

## 机制与交接

动态设备评分为每份候选创建独立评测 venv 和 OPP vendors 目录。隔离 venv 继承父解释器的直接 site-packages，以及父环境通过 `.pth` 展开后实际可见的 site-packages/dist-packages 路径，避免嵌套环境丢失 wheel、Torch 或 SDK 依赖。候选安装仍写入自身工作区，不改装父环境；工作目录和候选源码路径不写入继承清单。该交接由 `test_isolated_venv_inherits_dependencies_expanded_by_parent_pth` 验证，真实评测仍须核对完整覆盖率、正确率及执行终态，不能只用 `attempt_limit` 或报告 `complete` 判定基线可用。

运行入口绑定通用六阶段策略，CANNBot 的分析与实现主 Skill 在装配时预载，官方依赖 Skill 和知识库由镜像按固定提交提供。平台替代主 Agent 管理父本选择、联合诊断、并行实现、最终评分及演化树提交。

Select 默认按质量、增益、探索与停滞四项权重选择 batch。一个诊断 Agent 联合比较全部父本，并为每槽位交付方向与验证计划；重复父本不代表不同版本。诊断探针只操作已分配父本或隔离源码变体。新产物配方允许先交付待验证源码，平台保存尝试检查点并自动维护有大小上限的经验索引。确认结束的超时由平台选择检查点或最后工作区，不要求 Agent 报告及交付前全套回执。正式正确性、性能和 Gate 仍由系统执行；独立并行与异步补位由 execution 配置控制。显式联合诊断仍保留原有结构化槽位协议。

Benchmark 保留原有官方综合分。同运行中同源码、同条件的完整 Validation 可供 Train 复用；默认不预采固定 profiling，诊断按需补采。探针会话和原生采集由适配器维护，核心框架继续负责受管调用、Scope 和归档。未知远程终态不触发盲目重试。

CANNBot 资源、源码和适配协议变更须新建运行；不将已有冻结实验切换到新实现。原有 Worker 后端选择和具名 Benchmark 工具接口保留。

## 行为契约与经验

- [固定 CANNBench 算子产物调优](../../specs/S-17-cannbench-product-tuning.md)
- [CANNBench 官方评分适配](../../specs/S-16-cannbench-grading.md)
- [CANNBench 探针汇总器隔离继承的 Python 模块路径](../../notes/N-20261127-cannbench-probe-summary-python-isolation.md)

## 来源与署名

以下为迁移前的文档标识与原署名。源文件正文可在 Git 基线 `4eff5b388bec85faad22ac7a0c592ba98893db25` 追溯；也可用 `git show <sources.git_blob>` 读取对应原文；本页描述当前机制，历史验收不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `S_17_cannbench-product-tuning` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261126_1135_transpose-baseline` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261109_1222_cannforge-product-loop` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261110_1610_cannbench-profiling-api` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261120_1441_cannbench_diagnosis_plan` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261109_1456_cannbench-runtime-image` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261109_1150_cannbench-official-grading` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261110_1520_cannbench-two-agent-operators` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261110_1500_cannbench-950dt-knowledge` | guoyork | yongkang_guo@pku.edu.cn |


## 执行同步评分、资源租约与远端脱离派发

CANN 执行主体迁入 `corsi/adapters/target/cannbench/execution.py`，本地/远端传输迁入同目录 `client.py`。`device_selection.py` 保留 CANN 领域配置校验与隔离命令构造，动态选卡通过 `leased_device_config` 委托底座 `SqliteResourceLeaseManager`（默认使用宿主机共享 SQLite 账本 `~/.cache/corsi/leases/resource-leases-<host>.sqlite3` 或 `CORSI_LEASE_DB_PATH`）与共享探针 `AscendNpuProbe`（SSH 模式通过远端 `ps` 查询 `uid_lookup`，不探测本地 `/proc`）持有排他 SQLite 租约（绑定 `affinity_group` 同卡亲和并在结束时执行 `VerifyingRelease` 清场核验，`ProbeError` 标 `retryable=False`，释放异常/隔离通过 `runtime_logging.emit` 记录）。`paired_comparison.py` 使用 `leased_device_config(..., affinity_group=...)` 保障配对臂同卡租约绑定；远端脱离执行在 `corsi/adapters/target/cannbench/client.py` 的 `dispatch_detached` 中自包含实现（仅支持 `local`/`ssh`/`detached_ssh`，移除 `remote_daemon`，独立 `runner` 目录、远端 `/bin/bash`、`pgid` 终止与 Fail-Closed 空观测核验、仅拉取 `stdout.log`/`stderr.log`、有限次 SSH 轮询重试、`verify_clean == False` 或 `returncode is None` 报 `_remote_uncertain`），编译失败与确定性超时标为 `retryable=False`。Target 的单次执行保存源码包、原始报告和日志，并返回绑定执行与条件身份的 `score_receipt`。Benchmark 的正式 `grade()` 有回执时核对工件摘要、算子及分数，投影公开
反馈，不重复测量；无回执时直接调用同一执行器一次，再校验结果。历史 Benchmark 探针接口和 client 导入委托到同一执行实现。

原有 profiling 和动态设备派发跟随执行侧。评估器仍单独提交
execute 和 grade；因此已完成测量后的校验失败可重试或恢复，无须重复远程调用。
新配方把官方测量时限分配给 execute，grade 默认 60 秒。原有绑定名称保持可用，但
已冻结运行按旧身份继续或另建运行，不在恢复过程中升级输出协议。

缺回执回退是单向调用执行器，不重新进入 Target 或 grade；已有但无效的回执失败时
不回退。由于无回执分支可能测量，评分不声明 retry_safe，手写配置按需增加判分时限。


## 独立远端任务与可靠回执

显式 eval.remote_execution=detached 使用共享 remote_task spool 和 ReceiptInbox；其余配置复用平台已有 dispatch_detached 脱离执行。SSH 仅提交/查询固定任务 ID，不承载测评生命周期。远端以持久化请求、互斥启动标记和自己的截止时间执行；内容冲突拒绝，同 ID 重试不重复测评。结果和清理证明先落远端 outbox，再通过鉴权回调传给平台；当前适配器使用仅绑定远端 loopback 的 SSH 反向转发，掉线时短查询补偿。平台持久化后 ACK，按原 Target/Benchmark 契约校验正式结果；超大或额外诊断工件仍分开获取。结果身份绑定完整请求摘要、任务 nonce 和报告摘要，回传不是晋升授权。

同运行内的共享公开套件完整分数由源码与评分身份定位；Train 可复用 Validation 的完整成绩，自动 profiling 缺失时只补诊断。通用 FullOrRandomSampler 对底座提供的同父本且成员完全一致的缓存直接请求复用。跨运行、跨条件或不完整成绩不复用。新平台交付把可选说明归档为事实附件，no_change 回执引用父本已有正式成绩而不创造候选版本。
