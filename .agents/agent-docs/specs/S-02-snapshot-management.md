---
title: 受管文件快照规约
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: S
id: S-02-snapshot-management
modules:
- snapshot-storage
files:
- corsi/contracts/models.py
- corsi/contracts/storage.py
- corsi/substrate/storage/hashing.py
- corsi/substrate/storage/pin_store.py
- corsi/substrate/storage/cas.py
- corsi/substrate/storage/snapshot_manifest.py
- corsi/substrate/storage/workspace_manager.py
- corsi/substrate/storage/snapshot_store.py
---


# 受管文件快照规约

本规约定义受管文件状态及父子关系的不可变快照、目录物化和候选提交。快照保存范围与 Scope 访问权限分别确定，候选只有通过实际变更校验后才保存。

## 1. 范围与职责

受管文件声明决定快照保存范围，Scope 决定算子对这些文件的访问和修改范围。快照覆盖被演进对象的受管源码、配置及必要依赖；评估器、任务集、日志和版本记录由各自模块管理。

快照模块负责捕获文件状态、还原文件目录、计算实际 Diff，以及组装和保存候选。Scope 模块判断变更是否合法，内核协调版本晋升。父本快照在整个过程中保持不变。

## 2. 核心对象与不变量

SnapshotStore 持有完整快照；CandidateDirectory 绑定父本和固定 Scope。FileRules 确定受管范围及排除规则，FileState 保存文件字节和可执行位，CandidateResult 返回实际变更及可选的新快照。

### 2.1 文件状态与路径

每个受管文件保存路径、原始字节和可执行位。路径以快照根目录为基准，使用 `/` 分隔的规范相对路径。文本和二进制文件均保留原始字节，包括原有编码、换行和空白。

| 对象或属性 | 规则 |
| --- | --- |
| 普通文件 | 保存原始字节和布尔型可执行位 |
| 绝对路径、包含 `..` 等越界路径 | 拒绝 |
| 受管文件及其父目录中的符号链接 | 拒绝，不跟随链接读取 |
| 设备文件、管道、Socket 等特殊文件 | 拒绝 |
| 目录 | 按文件路径创建，不单独保存空目录 |
| 创建时间、修改时间、所有者、用户组及其他权限位 | 不保存；还原权限由底座设置 |

初始捕获时，文件类型检查覆盖受管文件及其父目录。Scope 施加的只读权限用于控制访问，不参与快照身份计算；可执行位作为文件状态参与计算。

### 2.2 快照身份

快照身份包含受管文件状态和父子关系。相同父本、根版本及文件状态产生相同 ID；不同父本即使产生相同文件状态，也产生不同 ID。多次调用产生相同快照时，由演进尝试记录区分调用过程。

哈希输入由两部分组成：各受管文件的规范路径、文件内容字节摘要 `sha256`、字节大小 `size` 和布尔型 `executable`，以及清单的 `schema_version`（固定为 `1`）、`parent_id` 和后继快照的 `root_id`。底座将这些信息按固定键序规范编码为 JSON UTF-8 字节后计算 SHA-256，得到 `snapshot_id`。

| 快照类型 | `parent_id` | `root_id` |
| --- | --- | --- |
| 根快照 | `None`，在哈希输入中编码为 `null` | 计算哈希时省略；计算后设为自身 `snapshot_id` |
| 后继快照 | 直接父本的 `snapshot_id` | 继承父本的 `root_id`，参与哈希 |

规范编码要求文件路径和 JSON 字段按固定顺序排序，`sha256` 为 lowercase hex、`size` 为非负整数、`executable` 为布尔值，`schema_version` 为整数 `1`。加载时先校验 `schema_version == 1` 与索引格式，再按同一规则重算身份并拒绝 V0.x 内联 Base64 格式；文件扫描顺序、字典插入顺序和存储 JSON 的缩进不影响身份。

当前哈希范围仅包含上述字段，与运行期租约、Stat 索引和 Pin 记录隔离。时间戳、诊断、成绩、成本、晋升决策及尝试标识归属演进尝试记录。

### 2.3 不变量

- **I-1** 已保存快照不可修改，编辑只作用于独立物化目录。
- **I-2** 快照身份由受管文件路径、字节、可执行位、父本及根版本确定；尝试与评估事实不进入哈希。
- **I-3** 新增、修改和删除均以实际 Diff 校验；隐藏父本文件由底座保留，合法删除不会被补回。
- **I-4** 物化读回检查通过后才能交付目录；空 Diff 不生成候选快照。

## 3. 接口与行为

`SnapshotStore.capture(source, paths)` 捕获根版本，`save(snapshot)` 与 `load(snapshot_id)` 保存和校验完整快照，`load_manifest(snapshot_id)` 加载轻量 `TreeManifest`；`view(snapshot, scope)` 提供文件视图，`materialize(snapshot)` 提供运行目录，`edit(parent, scope)` 与 `provision_workspace(parent, scope, ...)` 提供绑定父本与租约的编辑工作区。`create_candidate(parent, workspace)` 返回 CandidateResult，`release_workspace(lease_id)` 释放租约并清理工作区与 Stat 索引，`reconcile_orphans(...)` 在启动恢复后清理失联租约；`actual_diff` 生成权限校验使用的结构化变更。

定义入口：[snapshot_store.py](../../../corsi/substrate/storage/snapshot_store.py)、[snapshot_manifest.py](../../../corsi/substrate/storage/snapshot_manifest.py)、[workspace_manager.py](../../../corsi/substrate/storage/workspace_manager.py)、[storage.py](../../../corsi/contracts/storage.py)、[models.py](../../../corsi/contracts/models.py)。

### 3.1 完整存储与加载

V1 存储布局将对象池与元数据收敛在 `<run_dir>/.corsi-store/`（`objects/sha256/<ab>/<sha>` 只读 CAS 对象、`staging/` 原子暂存、`leases.json` 工作区租约注册表、`indexes/<lease_id>.stat.json` 外部 Stat 索引、`pins.json` 引用保护），`snapshots/<snapshot_id>.json` 保存轻量 `TreeManifest`（`schema_version: 1` 及各路径 `{sha256, size, executable}`），`workspaces/<lease_id>/` 保存受管编辑工作区。还原某个快照无需沿父本逐代应用补丁，严格拒绝无 `schema_version: 1` 的 V0.x Base64 JSON。

保存成功返回后，所有文件内容对象先流式写入只读 CAS（`0o444`），再将 `TreeManifest` 原子发布到正式名称。写入中断不得向加载器暴露半成品，保存不得覆盖已有正式快照；临时资源停留在 `.corsi-store/staging/` 且不作为可加载快照。

- 目标清单已存在时，加载并校验 `TreeManifest` 与对应 CAS 对象；与待保存快照一致则复用，损坏或不一致则报错。并发保存同一快照时，先完成发布的文件按此规则接受校验与复用。
- 加载 `load(snapshot_id)` 时检查格式、`schema_version == 1`、路径、CAS 对象字节摘要及身份关系，并按“快照身份”节规则重算 ID。校验通过后才能使用。
- 候选生成绑定外部 `StatIndex`（记录 `path -> {size, mtime_ns, ctime_ns, inode, mode, sha256}`）执行增量扫描，并在文件时间戳落入 racy-clean 安全窗口（`mtime_ns`/`ctime_ns` 距索引落盘时间不足容差）时强制重算内容哈希，保证增删改与可执行位变化零漏检。
- 快照缺失、CAS 对象损坏或格式非 V1 时明确报错，不替换成其他版本或覆盖损坏文件。内核根据调用阶段处理失败。

上述完成语义须在所支持的文件系统上验证。

### 3.2 实际 Diff 与候选生成

底座先按“文件排除与初始捕获”节过滤新增运行产物，再以路径为键，比较父本的 Scope 可见文件与编辑目录中的文件状态，生成结构化变更清单。该清单供 Scope 校验和归档使用，无需 Optimize 自报。

| 比较结果 | 变更类型 |
| --- | --- |
| 仅编辑结果存在路径 | 新增 |
| 仅父本可见视图存在路径 | 删除 |
| 同一路径的字节或可执行位不同 | 修改 |
| 路径、字节和可执行位相同 | 无变化 |

重命名按删除旧路径和新增新路径处理，两条路径分别校验。供人阅读的文本差异采用行级展示；二进制差异展示变化和大小等摘要。权限判断使用结构化变更清单，不依赖展示文本。

候选生成按以下顺序执行：

1. 扫描编辑目录，过滤新增运行产物，校验路径和文件类型，并计算实际 Diff。
2. 新增文件须属于受管范围；全部新增、修改和删除须通过 Scope 校验。违规时拒绝整个候选并记录路径。
3. Diff 为空时记录无修改，不生成候选快照。
4. 校验通过后，用编辑目录中的合法文件状态与父本未向算子提供的文件组装完整候选。合法删除的 Editable 文件在候选中保持缺失。
5. 将候选的 `parent_id` 设为父本的 `snapshot_id`，`root_id` 设为父本的 `root_id`，计算候选 ID 并保存快照。

## 4. 生命周期与跨模块交接

以下条款定义操作顺序、持久化完成点和失败后的责任归属。

### 4.1 文件排除与初始捕获

排除规则用于过滤运行产物，由底座持有，并在一次运行期间固定。首版默认排除 `__pycache__` 目录及其内容、以 `.pyc` 结尾的文件，允许场景配置补充。规则执行采用扫描过滤，不直接删除源文件。

初始捕获按以下顺序执行：

1. 从源目录按受管规则选择文件，并过滤排除规则匹配的文件。
2. 校验路径和文件类型，读取原始字节及可执行位。
3. 按“快照身份”节计算根快照 ID，令 `root_id = snapshot_id`，再保存快照。

排除规则可以与宽泛的受管规则重叠，例如从 `src/**` 中过滤缓存目录。没有捕获到任何受管文件时，初始化报错并指出源目录和匹配规则。

候选扫描时，排除规则只过滤新增运行产物，不能隐藏已有快照文件的变化。若当前排除规则匹配已有快照中的文件路径，应报告配置冲突。Optimize 不能更改排除规则，也不能通过修改候选中的 `.gitignore` 改变底座过滤行为。框架自身的日志和报告写在候选编辑目录之外，不默认笼统排除所有 `.log` 或 `logs/`。

### 4.2 物化与完整性检查

物化是将快照还原为可操作的文件目录。每次物化使用独立租约目录（`workspaces/<lease_id>/`）或独立目标目录，不覆盖种子目录、父本目录或其他调用的目录。

| 用途 | 还原范围 |
| --- | --- |
| 编辑视图 | Scope 中 Editable 和 Readonly 文件，并施加当前阶段访问权限与分级低拷贝策略 |
| 运行目录 | 被演进对象的完整受管文件，供 TargetAdapter 执行 |

物化按 Scope 与可执行属性执行分级低拷贝策略：`EDITABLE` 文件依次尝试 `reflink` 或流式拷贝（禁止硬链接，避免经共享对象绕过隔离）；同 UID 可编辑工作区对非可执行 `READONLY` 文件默认采用 `reflink` 或独立 `0o444` 流式拷贝（`allow_readonly_hardlink=False`），防止非 CoW 文件系统上 `chmod +w` 污染共享 CAS，仅在显式隔离只读挂载传入 `allow_readonly_hardlink=True` 时才尝试 `os.link` 硬链接到 `0o444` CAS 对象；可执行 `READONLY` 文件采用 `reflink` 或流式拷贝并设为 `0o555`。与之配套，沙箱和工作区路径校验仅对已确认不可写（`mode & 0o222 == 0`）的 `READONLY` 普通文件放开 `st_nlink == 1` 限制，可写路径继续禁止多硬链接。物化后核对预期路径集合、字节（或同源 CAS 摘要）和可执行位，一致后交付并登记租约。

工作区释放前，内核先归档产物，再调用 `release_workspace` 更新租约状态并清理工作区及对应 `StatIndex`。启动恢复时，内核在 `executor.reconcile()` 完成在途执行对账后调用 `reconcile_orphans`，依据执行器活跃集合与 `(owner_pid, host_boot_id)` 清理失联工作区。Pin 注册表（`.corsi-store/pins.json`）登记已晋升/关键快照以保护活跃引用对象。

路径在目标文件系统上冲突，或还原内容与预期不一致时，物化失败，不交付半成品目录。工作区管理负责失败目录的清理。评估器和参考答案按“职责与文件范围”节的职责划分独立管理，不进入物化目录。

## 5. 适用限制与兼容性

当前由调用方提供初始受管路径，尚无 Recipe 声明解析器。捕获与提交期间调用方须停止对相应目录的并发写入。文件发布与物化已在 macOS 验证，其他平台仍需对应文件系统验证。目录清理由工作区上下文或运行执行器负责，版本晋升由 S-07 协调。

## 6. 关联与验收

[对应设计（当前设计）](../designs/D-20261105-snapshot-storage/design.md)说明方案与工程依据；[模块地图](../README.md)提供相邻模块契约。下列场景是验收要求，测试执行结果单独记录。

| 场景 | 预期结果 |
| --- | --- |
| 同样输入以不同扫描顺序捕获 | 快照 ID 一致 |
| 相同文件状态来自不同父本 | 快照 ID 不同；各候选引用自己的直接父本，并继承该父本的根 ID |
| 文本、二进制和可执行文件往返保存及物化 | 字节与可执行位保持一致 |
| 修改物化目录 | 已保存快照和父本保持不变 |
| 保存中断或重复保存 | 半成品不成为正式快照；相同有效快照复用，损坏文件报错 |
| 加载缺失、损坏或 ID 不匹配的快照 | 明确失败，不交付快照 |
| 受管路径经过符号链接或包含特殊文件 | 捕获或候选生成失败 |
| 物化遇到路径冲突或读回不一致 | 不交付目录 |
| Editable 范围内新增合法受管文件 | 进入 Diff 并纳入候选 |
| 新增文件匹配排除规则 | 不进入 Diff 或快照，扫描不删除文件 |
| 排除规则匹配已有快照文件 | 报告配置冲突，不隐藏文件变化 |
| 发生越权新增、修改或删除 | 整个候选被拒绝，父本不变 |
| 编辑目录缺少父本隐藏文件 | 候选从父本保留这些文件 |
| Editable 文件合法删除或重命名 | 删除不被补回；重命名两条路径分别校验 |
| 实际 Diff 为空 | 记录无修改，不生成候选快照 |

验证入口：[test_snapshot_store.py](../../../tests/unit_tests/substrate/test_snapshot_store.py)。


## 选择性运行目录

`SnapshotStore.materialize_selected(snapshot_id, select)` 用于只消费快照部分文件的可信执行器。它加载并校验 `snapshots/<snapshot_id>.json` 中的 V1 `TreeManifest`（检查 `schema_version == 1`、全部规范路径、文件摘要/大小/可执行位元信息、祖先字段及重算的完整 `snapshot_id`），仅对 `select` 选中的文件从 `.corsi-store/objects/` 流式读取并校验 CAS 对象字节摘要，再按请求路径物化。未选中文件不展开对象字节，发现非 V1 格式、身份不匹配或选中 CAS 对象缺失/损坏时拒绝交付工作区。CANN Target 仅选择 `project/`，不会为评测展开知识库。
