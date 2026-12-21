# 存储、双线快照与受限工作区

Co-RSI 将高频变更的轻量代码/提示词快照与大体积二进制模型权重拆为两条内容寻址存储（CAS）线，并在物化工作区时强制执行三档路径保护与不可逆防污染索引，避免 Git 工作树膨胀、权重误入快照与盲测集泄漏。

---

## 一、为什么自建双线 CAS 而不是 Git Worktree 或 DVC

演进实验每轮可能并发生成多个候选，同时存在“几 KB 的提示词与源码”和“数 GB 的微调模型权重”两类截然不同的资产。如果直接用 Git worktree 或把权重塞进同一份快照目录，会出现三个问题：历史仓库被二进制对象迅速撑爆、并发候选之间共享可变目录造成串写、以及难以在路径级物理隔离 `NoAccess` 文件。

| 方案 | 轻量文本/代码快照 | 大体积模型权重 | `NoAccess` 物理隔离与引用保护 |
| --- | --- | --- | --- |
| Git worktree | 可行，但并发检出与 `.git` 元数据耦合 | 不适合（易膨胀对象库） | 需外部脚本二次清理，`.git` 目录自身有越权风险 |
| DVC 外部缓存 | 仍依赖外置仓库配置 | 支持，但需要额外 CLI 与远程协议 | 不理解演进 `Scope` 与运行内 `Pin` 生命周期 |
| Co-RSI 双线 CAS | `SnapshotStore`（TreeManifest + 内容哈希去重） | `BlobStore`（叶子池去重 + `<16 KiB` `ModelRef` 指针） | `ScopeGuard` 阻止 `NoAccess` 落盘，`PinRegistry` 保护活跃引用 |

---

## 二、双线存储与工作区物化全景

一次候选生成与评测在 `.corsi-store/` 共享不可变对象，每个尝试拥有独立物化目录，并通过轻量指针衔接权重池：

![双线 CAS 存储与受限工作区架构](../images/architecture/storage-dual-line-cas.svg)

### 轻量快照硬限制与防误写守卫

`validate_lightweight_model_workspace` 在快照封存前强制检查三项约束，违者直接抛出 `LightweightSnapshotViolation`：

- **禁止原始权重扩展名**：`.safetensors`、`.bin`、`.pt`、`.pth`、`.ckpt`、`.gguf`、`.onnx`、`.h5` 一律拒绝进入 `SnapshotStore`。
- **单文件体积上限**：普通工作区文件不得超过 `1 MiB`（`MAX_WORKSPACE_BINARY_BYTES`），防止大体积二进制伪装进入文本快照。
- **引用指针上限**：`checkpoint_ref.json` 不得超过 `16 KiB`（`MAX_CHECKPOINT_REF_BYTES`），并须通过 `ModelRef.from_bytes` 合法性校验。

### 只读叶子池与完整性校验

`BlobStore` 将模型权重与适配器拆为内容寻址的叶子文件（`manifest_leaves_v1`），拒绝符号链接、特殊文件与空目录，并在物化视图时维护 `.corsi-store/view-markers/` 就绪标记。清单头、叶子元数据或哈希任一不匹配时抛出 `BlobIntegrityError`。

`ReadOnlyModelCatalog` 与 `ModelCatalog` 在此之上记录运行级模型条目与引用关系；`PinRegistry`（`pins.json`）登记活跃快照与权重引用，防止垃圾回收误删正在评测或恢复中的对象。

主要源码入口：[BlobStore 与 ModelCatalog](../../../src/corsi/substrate/storage/blob_store.py) · [SnapshotStore](../../../src/corsi/substrate/storage/snapshot_store.py) · [CAS 工具](../../../src/corsi/substrate/storage/cas.py) · [PinRegistry](../../../src/corsi/substrate/storage/pin_store.py)

---

## 三、三档路径保护与物理隔离（`ScopeGuard` + `PolicyGuard`）

演进任务中的 Worker 与候选代码均属不可信执行体。Co-RSI 将权限控制拆分为静态规则与运行时拦截两层，确保“即便提示词被绕过或 Filter 被关闭，越权读写仍无法得逞”。

| 保护层 | 承担模块 | 核心机制与不变量 |
| --- | --- | --- |
| 静态范围与三档锁定 | `ScopeGuard` | 将路径分为 `Editable`、`Readonly`、`NoAccess`；`NoAccess` 文件**物理上从不写入候选工作区**，而不是靠提示词嘱咐 Agent 不要打开 |
| 宿主与 Agent 配置锁 | `ScopeGuard` | 内置 **Tier 1 绝对锁定规则**（`.git`、`.git/hooks/**`、`.git/config`、`.gitmodules`、`.bashrc`、`.zshrc` 等）禁止任何覆写；**Tier 3 可执行配置**（`.claude/hooks/**`、`.codex/config.toml`、`.mcp.json` 等）默认受保护，仅可按精确非通配模式显式放行 |
| 运行时工具与环境拦截 | `PolicyGuard` | 校验命令解包（`sh -c`、`sudo`、`xargs`、`timeout`、`tee`、`mv`/`cp`/`rm` 等）与重定向写入，返回 `ALLOW` / `ASK` / `DENY`；强制清洗 `*_KEY`/`*_TOKEN`/`AWS_*` 与 `LD_PRELOAD`/`DYLD_INSERT_LIBRARIES` 等注入环境变量 |

`PolicySpec` 还强制单调不降级约束：子作用域若试图放宽父作用域的隔离等级或权限范围，将直接触发 `PolicyDegradationError`。

> **关键职责分界**：`ScopeGuard` 回答“哪些路径对本轮可见、可改”，在工作区物化前与快照差异提交时硬性生效；`PolicyGuard` 回答“一次工具调用或 shell 命令是否允许执行”。`Filter` 算子只是策略层快筛，关闭 `Filter` 不会削弱上述两条底线。

主要源码入口：[ScopeGuard](../../../src/corsi/substrate/storage/scope_guard.py) · [PolicyGuard](../../../src/corsi/substrate/storage/policy_guard.py) · [工作区管理器](../../../src/corsi/substrate/storage/workspace_manager.py)

---

## 四、不可逆 13-gram 防污染索引（`DecontaminationGuard`）

在模型微调或轨迹回流场景下，如果将与 `Val` 或 `Test` 重叠的样本混入训练数据，会彻底破坏实验可比性；但如果在训练过滤节点直接保存验证集/测试集原文，又可能将盲测题面泄漏给 `Optimize` 子进程。

`DecontaminationGuard` 采用单向哈希索引解决这一两难：

- **预处理与分词**：对文本执行 NFKC 归一化、转小写，并提取英文/代码词元与单个 CJK 字符。
- **双粒度单向摘要**：生成精确匹配哈希（`exact:`，至少 8 个词元）与 13-gram 滑窗哈希（`ng:13:`，24 位十六进制 SHA-256 截断摘要）。
- **零原文落盘**：索引文件仅持久化不可逆摘要，既能拦截与 `train`/`val`/`test` 重叠的污染样本，又不向任何优化进程暴露 `Val`/`Test` 原始文本。

主要源码入口：[DecontaminationGuard](../../../src/corsi/substrate/storage/decontaminate.py)

---

**继续阅读** · [Co-RSI 架构](architecture.md) · [运行身份、调度与恢复](execution-and-recovery.md) · [V2 三边界清洁沙箱架构](sandbox-architecture.md) · [评估、版本比较与结果解释](evaluation-and-comparison.md)
