---
title: 快照存储设计
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: D
id: D-20261105-snapshot-storage
modules:
- snapshot-storage
files:
- corsi/contracts/storage.py
- corsi/substrate/storage/hashing.py
- corsi/substrate/storage/pin_store.py
- corsi/substrate/storage/cas.py
- corsi/substrate/storage/snapshot_manifest.py
- corsi/substrate/storage/workspace_manager.py
- corsi/substrate/storage/snapshot_store.py
- corsi/substrate/storage/blob_store.py
sources:
- id: S_02_snapshot-management
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 93b4ac4dfed3808905ee0138520d65f39e26ce9f
- id: D-20261105-1420-snapshot-management
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: ef26aef465e7d4fb8d5dd14dbd3a22ae734de375
---


# 快照存储设计

> 一句话核心结论：快照存储模块采用自建双线内容寻址 V1 内核（可编辑 CAS 清单与只读共享叶子池）并收敛至 `.corsi-store/`，直接切换格式且不兼容 V0.x Base64 快照。

在一次 Harness 与模型联合演进运行中，`Kernel` 将初始源码目录交给 `SnapshotStore` 捕获为不可变根快照，并在优化阶段通过隔离工作区承载算子、CLI Worker 或受管训练器的改写产出；`SnapshotStore` 校验真实差异并封存子快照后交还 `Kernel` 推进筛选、评测与晋升，而 GB 级模型权重由训练器写入 `BlobStore` 并以不足 16 KiB 的 `model/checkpoint_ref.json` 关联 `Target` 挂载。

- **核心边界**：可编辑代码与大对象权重分线存储，保存候选快照仅封存身份，版本晋升由 `Kernel` 与 `Archive` 协调。
- **隔离底线**：`EDITABLE` 路径禁止硬链接，`NO_ACCESS` 路径物理零落盘，裸权重禁止入快照，跨运行活跃 Pin 禁止被删除。
- **当前范围**：正文仅描述已落地的单机 V1 实现；尚未实施的跨线后台 GC、跨机同步与构建分层单列于第 5 节未实现边界。

## 目录

- [1 架构分层与代码组织](#1-架构分层与代码组织)
- [2 磁盘布局与事实归属](#2-磁盘布局与事实归属)
- [3 一次完整运行](#3-一次完整运行)
- [4 失败恢复与安全边界](#4-失败恢复与安全边界)
- [5 关键取舍与适用边界](#5-关键取舍与适用边界)
- [6 契约划分与来源署名](#6-契约划分与来源署名)

## 1 架构分层与代码组织

模块按资产读写特征拆为可编辑快照与只读大对象两条内容寻址线，不接入 Git worktree 或 DVC。四层职责自上而下单向依赖：基础原语层与数据契约层不依赖业务状态，双线引擎互不导入，模块内全部代码严禁反向导入 `kernel`、`orchestration` 或 `adapters`。

```text
[调用方] Kernel / Orchestration / Sandbox & Worker / Trainer & Target / Checkpoint & Views
   │
   ▼
+-----------------------------------------------------------------------------+
| 门面与生命周期层  SnapshotStore · WorkspaceManager · PinRegistry · Catalog   |
+--------------------------------------+--------------------------------------+
                                       │
              +------------------------+------------------------+
              ▼                                                 ▼
+-----------------------------------+     +-----------------------------------+
| 可编辑快照引擎（互不导入）          |     | 只读大对象引擎（互不导入）          |
| cas.py · snapshot_manifest.py     |     | blob_store.py 叶子池与纯净 views  |
+-----------------+-----------------+     +-----------------+-----------------+
                  +--------------------+--------------------+
                                       ▼
+-----------------------------------------------------------------------------+
| 基础原语层        hashing.py (4 MiB 哈希) · scope_guard.py · 原子落盘原语    |
+-----------------------------------------------------------------------------+
                                       │
                                       ▼
+-----------------------------------------------------------------------------+
| 数据契约层        contracts/storage.py (WorkspaceLease · PinRecord)         |
+-----------------------------------------------------------------------------+
```

模块自身核心源码分布如下（[storage.py](../../../../corsi/contracts/storage.py) · [hashing.py](../../../../corsi/substrate/storage/hashing.py) · [pin_store.py](../../../../corsi/substrate/storage/pin_store.py) · [cas.py](../../../../corsi/substrate/storage/cas.py) · [snapshot_manifest.py](../../../../corsi/substrate/storage/snapshot_manifest.py) · [workspace_manager.py](../../../../corsi/substrate/storage/workspace_manager.py) · [snapshot_store.py](../../../../corsi/substrate/storage/snapshot_store.py) · [blob_store.py](../../../../corsi/substrate/storage/blob_store.py)）：

```text
corsi/
├── contracts/storage.py                    # 数据契约层：WorkspaceLease、PinRecord
└── substrate/storage/
    ├── hashing.py                          # 基础原语层：4 MiB 流式哈希、try_reflink、host_boot_id
    ├── cas.py                              # 可编辑快照引擎：0o444 CAS 对象池
    ├── snapshot_manifest.py                # 可编辑快照引擎：V1 TreeManifest 与规范 ID
    ├── blob_store.py                       # 只读大对象引擎与目录：叶子池、views 与 ModelCatalog
    ├── pin_store.py                        # 门面与生命周期层：.corsi-store/pins.json 账本
    ├── workspace_manager.py                # 门面与生命周期层：租约、StatIndex 与分级低拷贝
    └── snapshot_store.py                   # 门面与生命周期层：捕获、增量提交与孤儿对账
```

| 架构分层 | 模块简称 | 核心职责 |
| --- | --- | --- |
| 数据契约层 | 跨模块模型 | 定义租约与 Pin |
| 基础原语层 | 流式哈希原语 | 4 MiB 算摘要 |
| 基础原语层 | Scope 守卫 | 校验路径可见性 |
| 双线引擎层 | CAS 对象池 | 去重存只读文件 |
| 双线引擎层 | TreeManifest | 算快照唯一身份 |
| 双线引擎层 | BlobStore | 管理权重叶子池 |
| 门面治理层 | 工作区管理器 | 控租约与增量扫 |
| 门面治理层 | SnapshotStore | 捕获提交与对账 |
| 门面治理层 | PinRegistry | 保护活跃引用根 |

<details>
<summary>展开：上下游跨模块交接对象与代码入口清单</summary>

- **内核调度与恢复**：`create_run` / `resume_run` 启动孤儿对账、一步分配优化工作区以及种子/评测/晋升加 Pin，代码见 [assembly.py](../../../../corsi/kernel/assembly.py)、[runtime.py](../../../../corsi/kernel/runtime.py) 与 [versions.py](../../../../corsi/kernel/state/versions.py)。
- **沙箱与 Worker 只读守卫**：严格阻止可写与未受限路径硬链接，仅放行已确认不可写（`mode & 0o222 == 0`）的 `READONLY` 硬链接，代码见 [workspace_paths.py](../../../../corsi/substrate/sandbox/workspace_paths.py)、[staging.py](../../../../corsi/adapters/worker/workspace/staging.py)、[workspace.py](../../../../corsi/adapters/worker/agentic/workspace.py) 与 [files.py](../../../../corsi/harness/liteagent/resources/tools/files.py)。
- **训练器、分支与运行视图消费**：剔除旧 `.blob-manifest.json` 过滤逻辑并同步 `.corsi-store/objects/`，代码见 [jev_trainer.py](../../../../corsi/adapters/trainer/jev_trainer.py)、[branch.py](../../../../corsi/kernel/checkpoint/branch.py)、[reading_view.py](../../../../corsi/report/reading_view.py)、[evolution_summary.py](../../../../corsi/adapters/benchmark/swebench/reports/evolution_summary.py) 与 [rsi_lab_core.py](../../../../corsi/lab/tools/rsi_lab_core.py)。

</details>

## 2 磁盘布局与事实归属

```tree
<run_dir>/                                  <shared_blobs>/
├── .corsi-store/                           ├── .corsi-store/
│   ├── objects/sha256/<ab>/<sha256>        │   ├── leaves/sha256/<ab>/<sha256>
│   ├── staging/                            │   ├── manifests/sha256/<ab>/<sha>.json
│   ├── leases.json                         │   ├── view-markers/<blob_sha256>.ready
│   ├── indexes/<lease_id>.stat.json        │   ├── staging/
│   └── pins.json                           │   └── pins.json
├── snapshots/<snapshot_id>.json            └── views/sha256/<ab>/<blob_sha256>/
└── workspaces/<lease_id>/
```

- **`TreeManifest`**：存放于 `snapshots/<snapshot_id>.json`、仅认 `schema_version=1` 的轻量不可变文件清单（严格拒绝 V0.x Base64 JSON）。
  - 写入与读取：`SnapshotStore` 发布，Kernel、Checkpoint 与视图读取；`snapshot_id` 由规范路径、摘要、大小、可执行位与父子血缘确定。
  - 权威性与约束：权威版本结构事实（不可从当前工作区反推）；仅证明候选已封存，不证明评测或晋升资格。
- **CAS 单文件对象**：存放于 `.corsi-store/objects/sha256/<ab>/<sha>` 的 `0o444` 不可变实体文件。
  - 写入与读取：`ContentAddressableStore` 流式原子写入，工作区展开、分支同步与运行视图读取。
  - 权威性与约束：内容字节权威来源，路径摘要与文件字节强绑定；`EDITABLE` 路径严禁硬链接到此池。
- **`WorkspaceLease`**：在展开工作区之前预写于 `.corsi-store/leases.json` 的隔离目录租约记录。
  - 写入与读取：`WorkspaceManager` 持文件锁更新，`Kernel` 与启动 `reconcile_orphans` 读取。
  - 权威性与约束：目录占用事实来源，按 `provisioning → active → releasing → released / abandoned` 流转，未完成日志归档不转终态。
- **`StatIndex`**：独立置于工作区之外的 `.corsi-store/indexes/<lease_id>.stat.json` 派生加速索引。
  - 写入与读取：`WorkspaceManager` 在物化结束时写入，`scan_incremental` 在候选提交时读取。
  - 权威性与约束：仅作增量扫描加速缓存、可随时失效；遇六元组变动或落入 `racy-clean` 时间窗即强制重算 SHA-256。
- **`PinRecord` 与 `PinRegistry`**：基于 `(run_id, target_kind, target_id, reason, owner)` 写入 `pins.json` 的保留根账本。
  - 写入与读取：`assembly`、`runtime`、`versions` 与 `ModelCatalog` 写入，`prune_unreferenced` 读取合并。
  - 权威性与约束：资产保留意图权威来源；共享仓按全部 `run_id` 并集计算，单次运行无权删除他仓活跃 Pin。
- **`BlobManifest`、共享叶子与推理视图**：权重分片存入 `leaves/`，V1 清单与 `.ready` 标记收敛在 `.corsi-store/`，`views/` 暴露纯净目录。
  - 写入与读取：`BoundTrainer` 经 `BlobStore.put_directory` 入库，`Target` 经 `resolve(..., verify=True)` 挂载视图。
  - 权威性与约束：`leaves/` 与 `BlobManifest` 为权威权重来源；`views/` 为可重建派生目录，不再写入 `.blob-manifest.json`。
- **`ModelCatalog`**：记录于 `run_dir/model_catalog.json` 的模型血缘、切片分数与淘汰融合保留池状态。
  - 写入与读取：`BoundTrainer` 预登记、`versions.promote` 标晋升、`ReadOnlyModelCatalog` 供诊断读取。
  - 权威性与约束：目录与 `Archive` 晋升事实保持一致，并与 `PinRegistry` 联动保留晋升模型及最近 `keep_latest_rejected=3` 个落选模型。

## 3 一次完整运行

运行入口 `assembly.py` 先调用 `ProcessExecutor.reconcile()` 再清理孤儿工作区，随后捕获种子快照并加 Pin。进入优化阶段时，`Kernel._stage_steps` 放弃旧版“临时目录物化再 `copytree`”的双重复制，直接在 `workspaces/<lease_id>/` 实施分级低拷贝展开并提交增量差异：

```mermaid
sequenceDiagram
    participant K as Kernel._stage_steps
    participant W as SnapshotStore 与 WorkspaceManager
    participant P as ProcessExecutor 与 Worker
    participant C as CAS 与 TreeManifest
    K->>W: provision_workspace(parent, scope, lease_id, execution_id)
    W->>C: 读取未改只读对象并执行分级低拷贝
    W-->>K: 返回 ManagedWorkspace (已落盘 active 租约与 StatIndex)
    K->>K: 持久化 Journal :start:ordinal
    K->>P: 派发 ExecutionRequest (原目录 / CLI / BoundTrainer)
    P-->>K: 返回执行结果 (已确认子进程组退出)
    K->>W: create_candidate(parent, CandidateDirectory)
    W->>W: scan_incremental + 双层 ScopeGuard + 轻量权重校验
    W->>C: 仅入库新增与修改字节并合回父本 NO_ACCESS 条目
    C-->>W: 原子发布子 TreeManifest
    W-->>K: 返回 CandidateResult (snapshot, diff)
    K->>K: 提交 Journal 阶段记录并绑定 ModelCatalog
    K->>W: release_workspace(lease_id, archive_callback)
    W-->>K: 确认产物归档落盘后删目录及 StatIndex 并置 released
```

- **按需选择性物化**：`TargetAdapter` 调用 `SnapshotStore.materialize_selected(snapshot_id, select)` 整单核验 `TreeManifest` 全部条目与全局身份后，仅流式读取并校验命中 `select` 谓词的 CAS 对象展开运行目录。
- **训练权重大对象入库**：`BoundTrainer` 在去污染训练完成后调用 `BlobStore.put_directory(out_dir)` 对各文件执行 4 MiB 分块哈希（`leaves/` 中已有字节零复制跳过），并向工作区写回小于 1 KiB 的 `ModelRef`（`model/checkpoint_ref.json`）防止裸权重进入快照。
- **推理热挂载与流式校验**：`Target` 加载模型默认调用 `BlobStore.resolve(blob_sha256, verify=True)` 逐分块核验全部共享叶子与 `BlobManifest`，校验通过后从 `.staging/` 原子装配 `views/sha256/<ab>/<digest>/` 只读目录。
- **门禁晋升与跨运行清理**：`versions.promote` 与 `ModelCatalog.mark_promoted` 在验证通过后写入 `"promoted"` Pin；`prune_rejected_blobs(keep_latest_rejected=3)` 调用 `prune_unreferenced` 时先合并 `.corsi-store/pins.json` 内全部运行的活跃 Pin 再回收无主对象。

## 4 失败恢复与安全边界

启动恢复严格按三步顺序执行：`assembly.py` 先运行 `executor.reconcile()` 证明历史执行进程已退出；再调用 `_resumable_workspace_execution_ids` 筛选出“已有 `:start:<ordinal>` 记录且阶段尚未提交或进入重试”的 `execution_id`；最后执行 `reconcile_orphans()` 依据该活跃集合与 `(owner_pid, host_boot_id)` 清理失联租约。

| 故障窗口 | 接手方 | 处置结果 |
| --- | --- | --- |
| 启动恢复前 | `executor` | 确认历史进程退出 |
| 未提交优化区 | `assembly` | 豁免清理保现场 |
| 失联孤儿租约 | 工作区对账 | 补捞日志后删目录 |
| 释放归档失败 | 工作区释放 | 保留目录阻止删档 |
| 并发写入 CAS | CAS 入库 | 摘要一致则复用 |
| 视图组装中断 | `BlobStore` | 缺标记则删除重建 |

<details>
<summary>展开：6 类高频安全边界与文件系统防御机制明细</summary>

1. **盲建 `NO_ACCESS` 同名文件**：工作区不物理生成 `NO_ACCESS` 路径；若 Worker 新建同名文件，`create_candidate` 经 `ScopeGuard.violations` 以最高优先级拒批且报错不回显隐藏路径内容。
2. **符号链接、管道与大小写碰撞**：遍历全程采用 `lstat()`（`follow_symlinks=False`）并用 `validate_relative_path` 拒绝 `..` 与绝对路径；物化阶段以排他创建阻止 APFS/NTFS 大小写覆盖。
3. **`racy-clean` 同秒篡改与权限变更**：`StatIndex` 记录 `(size, mtime_ns, ctime_ns, ino, dev, executable)` 六元组及物化完成时间戳，落入 `SUBSECOND_RACY_NS`（5 ms）或 `COARSE_RACY_NS`（1 s）安全窗一律重算 SHA-256。
4. **跨分区 `EXDEV` 与无 `reflink` 回退**：捕获 `EXDEV`、`EOPNOTSUPP`、`ENOTSUP`、`ENOSYS`、`EMLINK` 后自动回退至 4 MiB 流式拷贝；可执行 `READONLY` 设为 `0o555` 不走硬链接。
5. **裸权重入库与空 Diff 短路**：`validate_lightweight_model_workspace` 在提交前拦截 `.safetensors/.bin/.pt/.pth/.ckpt/.gguf/.onnx/.h5` 与超过 1 MiB 文件（`checkpoint_ref.json <= 16 KiB`）；无实质改动返回空 Diff。
6. **多运行并发回收共享权重**：`shared_blobs/.corsi-store/pins.json` 按 `(run_id, pin_id)` 隔离登记，`prune_unreferenced` 始终先并入全仓所有运行的活跃 Pin 再删文件。

</details>

## 5 关键取舍与适用边界

- **双线自建 CAS 取代 Git worktree 与 DVC**：Git 同仓对象库允许跨分支读取且无法物理屏蔽 `NO_ACCESS`，DVC 强绑 Git 且默认 MD5；代价是自维护清单、租约与状态索引，仅在未来可放弃 `NO_ACCESS` 物理隔离且强依赖仓库 Git 历史时重评。
- **直接切换真 V1 格式、放弃 V0.x 运行期兼容**：`TreeManifest` 与 `BlobManifest` 统一校验 `schema_version=1`，消除内联 Base64 JSON 膨胀与双格式分支；代价是 V0.x 运行目录与旧快照不再兼容加载，若需恢复上线前历史运行须另配离线迁移脚本。
- **内部结构收敛至 `.corsi-store/` 且移除 `views/` 隐藏清单**：内部对象、租约、索引、叶子与 Pin 集中存放，推理视图仅暴露纯净模型文件以适配外部加载器；代价是分支同步、阅读视图与导出工具须显式纳入 `.corsi-store/objects/`。
- **分级低拷贝叠加不可写 `READONLY` 硬链接放行**：`EDITABLE` 仅走 `reflink` 或拷贝，同 UID 可编辑工作区对非可执行 `READONLY` 默认走 `reflink` 或独立 `0o444` 拷贝（`allow_readonly_hardlink=False`）防止非 CoW 文件系统被 `chmod +w` 污染 CAS，显式开启 `allow_readonly_hardlink=True` 时复用只读 CAS 硬链接并仅对 `mode & 0o222 == 0` 放行 `st_nlink` 校验；代价是无 CoW 时只读目录默认存在一次拷贝。
- **按 `(run_id, pin_id)` 跨运行合并共享模型 Pin**：`shared_blobs` 允许多个演进运行并发写入与清理，删除前统一并入所有 `run_id` 的活跃 Pin；代价是临时 Pin 未释放前会延后物理清理，待独立后台 GC 守护进程落地后进一步细化。
- **公共契约层仅暴露跨模块租约与 Pin 模型**：仅 `WorkspaceLease` 与 `PinRecord` 置于 `contracts/storage.py`，内部 `TreeManifest` 等结构保留在存储模块内；代价是外部调用方消费快照清单须经 `SnapshotStore` 接口，后续第三方直读再提升契约层级。

> 性能约束与已知代价：`BlobStore` 通过 4 MiB 流式分块读写与校验将 4 GiB 分片写入/校验的 `delta_rss_mib` 约束在 `16 MiB` 以内（`macOS-27.2.1-arm64` · Python `3.13.18` · `standard` 套件实测 `+8.14 / +8.09 MiB`），十万行仓连续演进免除全量重复落盘（10 代膨胀 `1.16x`）；已知结构代价是首代千文件 `capture` 需逐个暂存、设只读并同步目录入 CAS（实测耗时随文件总数增长至 `~579 ms`）。

以下三项属于尚未实现的 P2 能力边界，当前不作为已交付行为提供：

- [ ] **双线后台垃圾回收器**：新增 `gc.py` 统一标记-清除流程并带 300 秒宽限期清扫无主 `TreeManifest` 与 CAS 对象，防止千轮长跑磁盘无界增长。
- [ ] **跨机权重同步与巡检协议**：新增 `RemoteBlobBackend` 实现「先上传叶子、再发布清单」与断点巡检自愈，支持训测分离节点零半成品挂载。
- [ ] **编译依赖层隔离挂载**：分离大型编译型仓库的只读构建缓存与可写源码层并强化本地同 UID 硬链接控制，减少多候选重复构建开销。

## 6 契约划分与来源署名

- **受管文件快照契约**：`TreeManifest` 身份、`.corsi-store/` 原子写入、`StatIndex` 与选择性物化规则见 [S-02-snapshot-management.md](../../specs/S-02-snapshot-management.md)。
- **Surface 权限与 Scope 契约**：`ScopeGuard` 规则优先级、隐藏 `NoAccess` 边界与阶段权限收缩见 [S-03-surface-permissions.md](../../specs/S-03-surface-permissions.md)。
- **模型参数演进契约**：`BlobStore` V1 共享叶子池、4 MiB 校验异常、`ModelRef` 轻量校验与 `ModelCatalog` 留存见 [S-37-model-rsi.md](../../specs/S-37-model-rsi.md)。
- **相邻运行内核与权限设计**：详见 [运行内核设计](../D-20261105-kernel-runtime/design.md)、[Scope 权限设计](../D-20261105-scope/design.md)、[运行记录设计](../D-20261105-run-records/design.md) 与 [沙箱设计](../D-20261114-sandbox/design.md)。

<details>
<summary>展开：历史迁移来源与原署名归档</summary>

本页描述当前已落地的 V1 存储机制，历史验收不作为本次验证结果；迁移前原始文档标识可在 Git 基线 `4eff5b388bec85faad22ac7a0c592ba98893db25` 或对应 `git show <git_blob>` 追溯：

- 来源标识 `S_02_snapshot-management`（原作者 `zhangzhongteng`，邮箱 `zhangzhongteng1@huawei.com`）
- 来源标识 `D-20261105-1420-snapshot-management`（原作者 `zhangzhongteng`，邮箱 `zhangzhongteng1@huawei.com`）

</details>
