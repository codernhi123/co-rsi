---
title: Scope 路径权限规约
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: S
id: S-03-surface-permissions
modules:
- scope
files:
- corsi/substrate/storage/scope_guard.py
- corsi/substrate/storage/policy_guard.py
- corsi/adapters/worker/agentic/workspace.py
- corsi/contracts/models.py
---

# Scope 路径权限规约

模块机制与相邻边界见[Scope 权限设计](../designs/D-20261105-scope/design.md)。

本规约定义三档路径权限解析、视图筛选、候选变更校验、运行期 `PolicyGuard` 工具门禁、子代理策略不可降级不变量以及工作区互斥租约。一次尝试内使用同一份不可变 Scope，使读取范围、运行期工具拦截与提交范围保持一致。

## 1. 范围与职责

受管文件声明决定快照管理哪些文件，Scope 决定算子如何访问这些文件。权限检查由底座执行，Filter 只决定候选是否进入正式评估。Worker staging 也遵守相同优先级；`readonly` 与 `editable` 重叠时只读。

| 类别 | 文件内容可见性 | 候选修改权限 |
| --- | --- | --- |
| Editable | 可读 | Optimize 可新增、修改和删除 |
| Readonly | 可读 | 只读 |
| NoAccess | 不提供内容 | 不可修改 |
| 未匹配（Hidden） | 不提供内容 | 不可修改 |

Editable 定义可修改的路径范围；当前六步契约中，只有 Optimize 获得该范围内的候选文件写入能力。Target 执行时使用的运行目录由底座还原完整受管文件，算子编辑视图则按 Scope 筛选。

## 2. 核心对象与不变量

`ScopeSpec` 保存 `editable_globs`、`readonly_globs`、`no_access_globs` 与可选 `allow_executable_agent_config` 显式点名白名单。`ScopeGuard` 负责三档规则解析、子阶段包含校验（`validate_subscope_containment` / `narrow_scope_spec`）与违规报告；`PolicyGuard` 负责工具/命令调用前的 `PreToolUse` 硬钩子评估、深层包装命令解析（深度 ≤ 5）、`preserves_managed_requirements` 子代理不可降级校验与 `ExecEnvPolicy` 环境清洗（工作区租约与原子写由 `workspace_manager.py` 的 `WorkspaceManager`/`WorkspaceLease` 及 `durable_publish` 统一负责）。

- **三档默认优先级**：
  1. **第一档（Tier 1 永久锁死）**：`TIER1_LOCKED_GLOBS`（`.git`、`.git/hooks/**`、`.git/config`、`.gitmodules`、`.bashrc`、`.bash_profile`、`.zshrc`、`.profile` 及跨层 `**/` 变体）与 `guardrail_globs` 永久解析为 `no_access`；禁止通过 `allow_executable_agent_config` 或任何宽通配符（`*`、`*/*`、`**`）解锁。
  2. **第二档（Tier 2 实验规则）**：标准文件按实验 `ScopeSpec` 解析，遵循 `no_access > readonly > editable > hidden`。
  3. **第三档（Tier 3 可执行 Agent 配置）**：`TIER3_EXECUTABLE_CONFIG_GLOBS`（`.claude/hooks/**`、`.codex/hooks/**`、`.claude/plugins/**`、`.claude/settings.json`、`.codex/config.toml`、`.mcp.json` 等）默认不得写入，匹配常规 `editable_globs` 时降级为 `readonly`；仅在同时命中 `editable_globs` 与显式非宽通配规则 `allow_executable_agent_config` 时可写（`requires_sandbox_only_execution()` 返回 `True`）。
- **外层钩子禁止与沙箱独占加载**：外层宿主、Operator 子进程与外层 Worker 必须通过 `ExecEnvPolicy.sanitize_env(..., disable_local_hooks=True)` 设置 `CORSI_DISABLE_LOCAL_HOOKS=1`、`CLAUDE_DISABLE_PROJECT_HOOKS=1` 与 `CODEX_DISABLE_PROJECT_CONFIG=1`，严禁在宿主机加载演化仓库中的本地钩子或 MCP 配置；演化后的 Tier 3 配置只能在独立隔离沙箱内加载生效。

### 2.1 不变量

- **I-1** 同一路径在 Tier 2 内始终按 `NoAccess > Readonly > Editable` 解析，与规则顺序及路径具体程度无关；Tier 1 与 `guardrail_globs` 永远高于用户规则解析为 `NoAccess`。
- **I-2** 未匹配路径不可见且不可修改；只有最终权限为 `Editable` 的变更可以提交。
- **I-3** 一次尝试的视图、运行期 `PolicyGuard`、与 Diff 校验使用同一份冻结规则；算子或子阶段不能扩大授权。
- **I-4** 一次校验返回全部违规项；报告提供定位信息但不附带 `NoAccess` 内容。
- **I-5** `no_access` 可声明任意合法相对路径规则，无须属于 `Editable`、`Readonly` 或 `target.include`；未匹配资源同样拒绝访问。
- **I-6** `PolicyGuard.evaluate` 严格按 `PreToolUse (exit_code == 2 | DENY) -> Deny -> Ask -> Allow` 求值，忽略调用方传入的 `security_risk` 字段（anti-OpenHands #4157）；包装命令递归解包深度上限为 5（`max_depth=5`），禁止动态命令替换（`$()` / 反引号）与 `eval`。
- **I-7** `preserves_managed_requirements(parent, child)` 强制隔离等级全序 `os_light < runc < runsc < microvm` 不可降级，且 `child` 不得扩大 `writable_globs`、`allow_executable_agent_config`、`allowed_domains` 或削弱 `parent.denied_globs`，违者抛出 `PolicyDegradationError`。

## 3. 接口与行为

`ScopeGuard(ScopeSpec(...), guardrail_globs=...)` 校验规则并准备权限解析：`resolve(path)` 返回最终权限，`tier_of(path)` 返回所属档位（`1 | 2 | 3`），`requires_sandbox_only_execution(paths)` 判断是否涉及已放开的 Tier 3 可写路径，`matching_rules(path)` 返回命中规则，`visible_paths(paths)` 生成可见路径，`violations(diff)` 返回全部违规项。非法配置抛出 `ScopeConfigurationError`；空配置或空视图通过 `ScopeWarning` 提示。

`PolicyGuard(policy, scope_guard=...)` 提供 `evaluate(invocation, hooks=..., auto_approve=...)`；`inspect_command(command, max_depth=5, scope_guard=...)` 返回 `CommandInspection`；`preserves_managed_requirements(parent, child)` 校验子代理约束；`ExecEnvPolicy.sanitize_env(...)` 剥离宿主机密钥（`*_KEY`/`*_TOKEN`/`*_SECRET`/`AWS_*`/`OPENAI_*` 等）与注入变量（`LD_PRELOAD`/`DYLD_INSERT_LIBRARIES`/`BASH_ENV`/`PYTHONSTARTUP` 等）并可注入 `cpu_quota_env` 与本地钩子禁用标记。

定义入口：[scope_guard.py](../../../corsi/substrate/storage/scope_guard.py)、[policy_guard.py](../../../corsi/substrate/storage/policy_guard.py)、[workspace.py](../../../corsi/adapters/worker/agentic/workspace.py)、[models.py](../../../corsi/contracts/models.py)。

### 3.1 路径匹配

规则以快照根目录为基准，使用 `/` 分隔，并按大小写精确匹配。支持精确路径、单层通配符 `*` 和独立路径段 `**`。

| 规则 | 匹配含义 |
| --- | --- |
| `src/operator.py` | 精确匹配该文件路径 |
| `src/*.py` | 匹配 `src/a.py`，不跨目录匹配 `src/sub/a.py` |
| `src/**` | 匹配该目录下任意层级的文件 |
| `src/**/*.py` | 同时匹配 `src/a.py` 和 `src/sub/a.py` |

`**` 可匹配零层或多层目录。不支持正则、`!` 否定模式或逐层规则文件。若两个不同路径在目标文件系统上发生冲突，例如大小写不同的文件名被视为相同名称，由物化完整性检查报错。

### 3.2 变更校验与违规报告

快照模块先过滤排除规则匹配的新增运行产物，再提供实际 Diff。Scope 根据每项新增、修改和删除的文件路径解析最终权限；仅最终权限为 `Editable` 的变更通过校验。新增文件还须满足快照模块的受管范围要求。

Scope 检查完整 Diff，一次返回全部违规项。每项至少包含文件路径、变更类型、最终权限及命中的规则；未匹配路径明确标记为未授权。重命名按删除旧路径和新增新路径分别校验。

发现任意违规时，内核拒绝整个候选并记录原因，父本保持不变。违规报告用于错误展示和演进尝试记录。向算子提供的报告包含违规路径、变更类型、最终权限和命中规则，不附带 `NoAccess` 文件内容。

### 3.3 配置检查与提示

内核在使用 Scope 前检查配置，发现非法规则时停止执行并报告错误。规则尚未匹配现有文件时仍可有效，例如授权在当前不存在的目录中新增文件。

| 情况 | 处理 |
| --- | --- |
| 绝对路径、包含 `..` 路径段或不支持的语法 | `ScopeConfigurationError`，指出具体规则 |
| `allow_executable_agent_config` 包含宽通配符或与 Tier 1 / 护栏重叠 | `ScopeConfigurationError`，拒绝构造 |
| 子阶段规则超出父/根 Scope 或 Tier 3 点名范围 | `ScopeConfigurationError`（`validate_subscope_containment`） |
| 同类规则重复或规则未匹配现有文件 | 允许，不提示 |
| 同一路径匹配多类规则 | 按固定优先级处理，不提示 |
| `Editable` 为空，其他规则非空 | 允许，Scope 配置检查不提示 |
| 三类规则都为空 | `ScopeWarning`，说明所有路径均不可见、不可修改 |
| 准备算子视图时已有受管文件，但可见文件数为零 | `ScopeWarning`，说明本次视图为空 |

如果三类规则为空同时导致空视图，只输出一条合并提示。Warning 不改变权限，也不阻止执行。若算子必须获得写权限才能完成任务，由算子或配方检查报告该要求。

## 4. 生命周期与跨模块交接

Scope 在一次尝试内保持固定。快照模块据此生成视图与检查变更，执行器管理使用这些视图的进程生命周期。

### 4.1 权限优先级与规则生命周期

三类规则的范围相互独立。对同一路径，先判定 Tier 1（及 `guardrail_globs`）永久锁死为 `NoAccess`；再按 `NoAccess > Readonly > Editable` 选择最高优先级的命中类别；未命中则默认不可见、不可修改；命中 Tier 3 且初判为 `Editable` 时，未命中显式 `allow_executable_agent_config` 则降级为 `Readonly`。优先级不依赖规则排列顺序、路径深度或模式具体程度。

内核在一次演进尝试开始时确定 Scope。父本和候选视图、Optimize 的修改范围、`PolicyGuard` 工具拦截以及实际 Diff 校验均使用这份固定规则。算子可以读取本次规则，但不能修改规则。多阶段演进需要按阶段收窄权限时，通过 `validate_subscope_containment` 与 `narrow_scope_spec` 生成子阶段规则，不改变已有快照的内容和 ID。

### 4.2 与执行环境的交接

Scope 输出文件可见性与修改权限，快照模块与 `workspace.py` 据此构建编辑视图并检查提交；`workspace.py` 在执行前接入 `policy_guard` 实施工具调用前置拦截，并以 `scan`/`scan_live` 拒收非托管链接。OS 级进程、文件与网络隔离由 [S-28 沙箱执行档位与载荷规约](S-28-profiles-and-payloads.md) 中的 `restricted`（`os_light`：Linux `bwrap + seccomp` / macOS Seatbelt）与 `container`（`runc` / `runsc`）及 [S-10 受管执行规约](S-10-managed-execution.md) 提供。

## 5. 适用限制与兼容性

路径语法只支持本规约列出的模式，并非完整 gitignore 语法。命令解包针对 shell 包装（`sh`/`bash`/`zsh`/`dash`/`ash -c`、`env`、`sudo`、`xargs`、`timeout`、`nohup`/`command`/`exec`、`trap`）与常用写入命令做静态解析，超过 5 层嵌套或含动态命令替换一律拒绝；真实 OS 强隔离仍依赖沙箱后端。

## 6. 关联与验收

[Scope 权限设计](../designs/D-20261105-scope/design.md)与[快照存储设计](../designs/D-20261105-snapshot-storage/design.md)说明方案与工程依据；[模块地图](../README.md)提供相邻模块契约。下列场景是验收要求，测试执行结果单独记录。

| 场景 | 预期结果 |
| --- | --- |
| `src/*.py` 与嵌套路径 | 单层文件匹配，子目录文件不匹配 |
| `src/**/*.py` 与零层、多层子目录 | 各层级 Python 文件均可匹配 |
| 同一路径命中多类权限，或调整规则顺序 | 最终权限始终符合固定优先级 |
| Tier 1（`.git/hooks/**`、`.bashrc`）与 `guardrail_globs` | 即使匹配 `editable_globs` 或 `allow_executable_agent_config` 仍永久锁死 `no_access` 或构造报错 |
| Tier 3（`.claude/hooks/**`、`.mcp.json` 等） | 默认降级为 `readonly`；仅在显式非宽通配点名 `allow_executable_agent_config` 后可写，且 `requires_sandbox_only_execution` 为 True |
| `PreToolUse` 钩子返回 `exit_code == 2` 或 `DENY` | 立即 `DENY`，即使调用方声明 `security_risk` 低或 `auto_approve=True` 也不可绕过 |
| 5 层内 `env`/`sudo`/`sh -c` 包装写入受限路径或含 `$()`/`eval` | 静态解包准确提取写入目标或直接拦截拒绝 |
| 子代理 `PolicySpec` 降级隔离级别（如 `runsc -> runc`）或扩大可写范围 | `preserves_managed_requirements` 抛出 `PolicyDegradationError` |
| `ExecEnvPolicy.sanitize_env(..., disable_local_hooks=True)` | 剥离密钥与 `LD_PRELOAD`/`PYTHONSTARTUP` 等注入变量，并注入外层本地钩子禁用标记 |
| 多项违规出现在同一 Diff 或 `NoAccess` 路径违规 | 报告列出全部违规路径及规则但不含 `NoAccess` 内容，整个候选被拒绝，父本不变 |

> **2026-12-24 补充（D3 宿主认证门禁）**：`PolicyGuard.enforce_host_harness_trust` 对未知 `isolation_level` 一律拒绝（防止降级绕过）；`PolicyGuard._path_denied_by_policy` 对绝对路径先做 `posixpath.normpath` 归一化再匹配策略。外部成熟 Harness 在评测期与编辑期不裁剪原生工具权限，安全由物理隔离边界（挂载、网络、预算）与出门后 `ScopeGuard` 真实 Diff 校验保障。

验证入口：[test_scope_guard.py](../../../tests/unit_tests/substrate/test_scope_guard.py)、[test_policy_guard.py](../../../tests/unit_tests/substrate/storage/test_policy_guard.py)、[test_snapshot_store.py](../../../tests/unit_tests/substrate/test_snapshot_store.py)。
