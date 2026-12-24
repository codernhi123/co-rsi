---
title: Scope 权限设计
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: D
id: D-20261105-scope
modules:
- scope
files:
- corsi/substrate/storage/scope_guard.py
- corsi/substrate/storage/policy_guard.py
- corsi/adapters/worker/agentic/workspace.py
sources:
- id: S_03_surface-permissions
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: c4e78db62f470caf42eac1aa4f26e26626b245ec
- id: B_20261126_1210_duplicate-scope-inputs
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: fe22e4135b8b8c96d1a6cb229d97bc779c224a6d
- id: B_20261117_2317_worker-readonly-precedence
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 17b32abe40d2cd15800e0c9ade9a4742668c3c19
---

# Scope 权限设计

Scope 权限模块在演进尝试开始时固定路径能力边界与运行期策略约束，确保候选工作区可见性、Worker 工具/命令执行前门禁以及提交阶段的真实差异复核共享同一套不可变规则。例如 Optimize 准备候选工作区时，`ScopeGuard` 按三档规则决定哪些文件可见或可写；Worker 执行工具前由 `PolicyGuard` 按确定性门禁拦截越权命令与路径；交付时 `workspace.py` 与 `SnapshotStore` 按实际 `FileChange` 再次核对违规，未授权修改绝不会因 Filter 放行而提交。

## 职责与代码组织

本模块承担两项核心职责：静态路径三档解析与子阶段窄化校验（`scope_guard.py`）、工具调用与子代理策略不可降级防线（`policy_guard.py`），并由 Agentic Worker 工作区适配器（`workspace.py`）在暂存、执行与扫描交付阶段落地；工作区租约模型 `WorkspaceLease` 与持久化原子写 `durable_publish` 统一由 `workspace_manager.py`、`storage.py` 与 `_archive_storage.py` 维护。完整快照存储归 [snapshot-storage](../D-20261105-snapshot-storage/design.md)，进程级 OS 隔离由 [sandbox](../D-20261114-sandbox/design.md) 提供。

```text
corsi/
├── substrate/
│   ├── storage/
│   │   ├── scope_guard.py      # 三档路径规则、子阶段包含校验、违规详情
│   │   └── policy_guard.py     # PreToolUse 硬钩子、命令解包、不可降级与环境清洗
│   └── process/
│       └── command.py          # run_operator_in_subprocess 本地钩子禁用与环境交接
├── contracts/
│   └── models.py               # ScopeSpec、ScopeView、FileAccess、FileChange
└── corsi/adapters/worker/agentic/
    └── workspace.py            # 受限暂存、PolicyGuard 注入与 scan/scan_live 交付
```

入口见 [scope_guard.py](../../../../corsi/substrate/storage/scope_guard.py)、[policy_guard.py](../../../../corsi/substrate/storage/policy_guard.py)、[command.py](../../../../corsi/substrate/process/command.py) 与 [workspace.py](../../../../corsi/adapters/worker/agentic/workspace.py)。

| 组成部分 | 负责的行为 | 交接对象与内容 | 代码入口 |
| --- | --- | --- | --- |
| 三档路径守卫 | 编译正则规则、强制 Tier 1 锁死与 Tier 3 降级、子阶段包含校验 `validate_subscope_containment` / `narrow_scope_spec` | 向 `SnapshotStore` 输出可见路径，向 Kernel 输出完整 `ScopeViolationDetail` | [scope_guard.py](../../../../corsi/substrate/storage/scope_guard.py) |
| 运行期策略守卫 | 执行 `PreToolUse -> Deny -> Ask -> Allow` 链、解包包装命令（深度 ≤ 5）、校验 `preserves_managed_requirements`、执行 `ExecEnvPolicy.sanitize_env` | 为 `workspace.py` 和 `command.py` 裁决工具调用与构造脱敏环境 | [policy_guard.py](../../../../corsi/substrate/storage/policy_guard.py) |
| 相邻模块 | `SnapshotStore` 与 `WorkspaceManager` 负责受管租约、低拷贝物化、只读/不可见文件补全与候选快照；`sandbox` 执行 OS 级隔离；`command.py` 隔离算子子进程 | 消费本模块规则，但不允许任何算子或 Filter 覆盖授权边界 | [S-02](../../specs/S-02-snapshot-management.md) · [S-28](../../specs/S-28-profiles-and-payloads.md) |

## 核心模型与事实归属

| 对象 | 身份与作用域 | 写入方 | 读取方 | 权威来源或派生依据 |
| --- | --- | --- | --- | --- |
| `ScopeSpec` | 单次尝试不可变配置（含 `editable_globs`、`readonly_globs`、`no_access_globs`、`allow_executable_agent_config`） | Recipe / 编排器 | `ScopeGuard`、`SnapshotStore` | 尝试启动前冻结；支持旧别名 `observable_globs` / `protected_globs` |
| `ScopeGuard` | 编译后的规则评估器（绑定可选 `guardrail_globs`） | `ScopeGuard(spec, guardrail_globs)` | 视图物化、`PolicyGuard`、Diff 校验 | 纯内存规则求值，不读取文件系统状态 |
| `ScopeViolationDetail` | 违规项记录（`path`、`kind`、`access`、`matched_rules`） | `ScopeGuard.violations` | Kernel、Optimize 反馈投影 | 仅含命中规则元数据，绝不泄漏 `no_access` 文件正文 |
| `PolicySpec` | 工具与运行时约束（`writable_globs`、`denied_globs`、`isolation_level`、`allowed_domains`、`ask_tools`、`deny_tools`） | 受管编排器 / 宿主策略 | `PolicyGuard`、`preserves_managed_requirements` | 父级受管策略为子级不可突破的上限 |
| `ToolInvocation` | 归一化工具调用（`tool_name`、`command`、`target_paths`、`mode`、`domains`） | Worker / 工具桥接器 | `PolicyGuard.evaluate` | 严格忽略调用方自报 `security_risk`（防 OpenHands #4157 绕过） |
| `HookResult` | `PreToolUse` 钩子返回值（`decision`、`exit_code`、`reason`） | 前置安全钩子 | `PolicyGuard.evaluate` | `exit_code == 2` 或 `decision == DENY` 视为不可覆盖硬拒绝 |

## 一次完整运行

### 1. 三档保护优先级与跨模块钩子隔离

```mermaid
flowchart TD
    A[输入文件路径与 ScopeSpec] --> B{命中 Tier 1 锁死表或 guardrail_globs?}
    B -- 是 --> C[强制解析为 NO_ACCESS<br/>不可见、不可修改、不可 opt-in]
    B -- 否 --> D[按固定优先级匹配 ScopeSpec:<br/>no_access > readonly > editable > hidden]
    D --> E{是否命中 Tier 3 可执行 Agent 配置<br/>且初判为 EDITABLE?}
    E -- 否 --> F[保留 Tier 2 判决结果]
    E -- 是 --> G{同时命中非宽通配的<br/>allow_executable_agent_config?}
    G -- 否 --> H[降级为 READONLY<br/>Worker 暂存不可写]
    G -- 是 --> I[允许 EDITABLE<br/>requires_sandbox_only_execution=True<br/>外层 Worker 禁用本地钩子，仅独立沙箱内加载]
```

1. **三档路径保护优先级**：
   - **第一档（Tier 1 永久锁死）**：`TIER1_LOCKED_GLOBS`（`.git`、`.git/hooks/**`、`.git/config`、`.gitmodules`、`.bashrc`、`.bash_profile`、`.zshrc`、`.profile` 及跨层 `**/` 变体）与外部传入的 `guardrail_globs` 永久解析为 `FileAccess.NO_ACCESS`。任何宽通配符（如 `*`、`*/*`、`**`）或与 Tier 1/护栏重叠的模式若写入 `allow_executable_agent_config`，在构造阶段即抛出 `ScopeConfigurationError`。
   - **第二档（Tier 2 实验规则）**：普通代码与资产文件按 `ScopeSpec` 求值，固定遵循 `no_access > readonly > editable > hidden`，与规则排列顺序或模式具体程度无关。多阶段演进时，`validate_subscope_containment` 与 `narrow_scope_spec` 将根 `Scope` 投影为更窄的子阶段 `ScopeSpec`，超出根可写范围或根 Tier 3 点名清单时直接拒绝。
   - **第三档（Tier 3 Agent 可执行配置）**：`TIER3_EXECUTABLE_CONFIG_GLOBS`（`.claude/hooks/**`、`.codex/hooks/**`、`.claude/plugins/**`、`.claude/settings.json`、`.codex/config.toml`、`.mcp.json` 及其嵌套路径）默认写保护；即使命中 `editable_globs` 也会在 `resolve()` 中降级为 `FileAccess.READONLY`，防止候选通过改写宿主机将自动执行的 Hook/MCP 注入宿主机环境。仅当同时命中显式非宽通配规则 `allow_executable_agent_config` 时才允许 `EDITABLE`。
2. **外层 Worker 禁用本地钩子与沙箱独占加载的跨模块交接**：当且仅当路径允许演化 Tier 3 可执行配置时，`ScopeGuard.requires_sandbox_only_execution()` 返回 `True`。外层宿主机进程、Operator 子进程及外层 Worker 启动路径必须通过 `ExecEnvPolicy.sanitize_env(..., disable_local_hooks=True)` 注入 `CORSI_DISABLE_LOCAL_HOOKS=1`、`CLAUDE_DISABLE_PROJECT_HOOKS=1` 与 `CODEX_DISABLE_PROJECT_CONFIG=1`（见 [command.py](../../../../corsi/substrate/process/command.py) 与 [policy_guard.py](../../../../corsi/substrate/storage/policy_guard.py)），确保外层宿主绝不加载被演化的项目钩子/MCP；只有进入独立隔离沙箱后，目标 Agent 才独占加载并运行演化后的配置。

### 2. 运行期 `PolicyGuard` 门禁、命令解包与环境清洗

1. **确定性门禁评估链**：`PolicyGuard.evaluate(invocation, hooks=..., auto_approve=...)` 严格按四级顺序裁决：
   - **PreToolUse 硬钩子**：逐一执行传入的钩子；任一钩子返回 `exit_code == 2` 或 `decision == PolicyDecision.DENY`（`is_hard_deny`）直接返回 `DENY`；返回 `ASK` 则记录挂起确认。
   - **Deny**：检查 `tool_name` 是否在 `deny_tools`、所有 `domains` 是否满足 `allowed_domains`（精确或 `*.domain` 子域覆盖）；若包含 `command` 则调用 `inspect_command` 解包并按可写权限逐一校验提取出的写入路径；再对 `target_paths` 按只读/可写意图校验 `denied_globs`、`ScopeGuard` 权限与 `writable_globs`。`invocation.security_risk` 字段仅保留签名兼容并被严格忽略。
   - **Ask**：`tool_name in ask_tools` 或前置钩子请求确认时，除非显式 `auto_approve=True`，否则返回 `ASK`。
   - **Allow**：上述均未拦截时返回 `ALLOW`。
2. **深层包装命令解析（深度 ≤ 5）**：`inspect_command(command, max_depth=5, scope_guard=...)` 对字符串或 argv 命令进行多段分割（`;`、`&&`、`||`、`|`、`&`、`\n`），强制拒绝未引号包裹的 `$(...)` / 反引号动态命令替换以及 `eval`，并递归解包最多 5 层的 `sh`/`bash`/`zsh`/`dash`/`ash -c`、`env`（含 `-S`/`--split-string`）、`sudo`、`xargs`、`timeout`、`nohup`/`command`/`exec` 与 `trap` 包装器；同时提取重定向目标（`>`、`>>`、`>|`）与叶命令写入目标（`tee`、`rm`/`rmdir`/`unlink`、`shred`、`truncate`、`cp`/`install`/`ln`、`mv`、`chmod`/`chown`/`chgrp`、`touch`/`mkdir`/`mkfifo`、`dd of=`、`sed -i`、`git config`/`submodule`/`init`、`curl -o`/`wget -O`），路径归一化后交 `ScopeGuard.resolve` 判定。超出工作区或嵌套深度超过 5 层一律直接拒绝，命中 Tier 1 时置 `high_risk=True`。
3. **`preserves_managed_requirements` 不可降级不变量**：子代理或嵌套执行策略生成前必须通过 `preserves_managed_requirements(parent, child)` 校验：隔离级别按 `ISOLATION_RANK`（`os_light(1) < runc(2) < runsc(3) < microvm(4)`）不得降级；`child.writable_globs`、`child.allow_executable_agent_config` 与 `child.allowed_domains` 必须被 `parent` 对应集合严格覆盖；`parent.denied_globs` 中的每一项必须仍被 `child.denied_globs` 覆盖。任何削弱即刻抛出 `PolicyDegradationError`。
4. **`ExecEnvPolicy` 环境清洗**：`ExecEnvPolicy.sanitize_env` 仅放行基础安全环境变量白名单（`PATH`、`LANG`、`LC_ALL`、`TERM`、`HOME`、`TMPDIR`、`USER`、`LOGNAME` 及显式 `extra_allowlist`），强制剔除匹配 `*_KEY`/`*_TOKEN`/`*_SECRET`/`*_PASSWORD`/`*_CREDENTIAL*`/`AWS_*`/`OPENAI_*`/`ANTHROPIC_*`/`AZURE_*`/`GCP_*`/`GITHUB_*`/`GITCODE_*`/`HF_*`/`CORSI_*_SECRET*` 的密钥以及 `LD_PRELOAD`/`LD_LIBRARY_PATH`/`DYLD_INSERT_LIBRARIES`/`DYLD_LIBRARY_PATH`/`BASH_ENV`/`ENV`/`ZDOTDIR`/`PYTHONSTARTUP` 等注入变量，并可叠加 `cpu_quota_env` 与本地钩子禁用环境变量；工作区租约与锁生命周期由 `WorkspaceManager` 统一管理。

## 失败、资源与恢复

- **配置与子代理越权在执行前阻断**：非法相对路径、不支持的正则字符（如 `?`、`[]`、`!`）、Tier 1 越权声明引发 `ScopeConfigurationError`；子代理削弱隔离等级或扩大可写路径引发 `PolicyDegradationError`。
- **交付阶段只读缓存与链接防护**：`workspace.py` 的 `staging` 仅对显式声明的 `shared_readonly` 资源建立受限属主只读硬链接/符号链接映射；交付前 `scan` 与 `scan_live`（基于 `O_RDONLY | O_DIRECTORY | O_NOFOLLOW`）拒绝任何非受管符号链接、目录链接、特殊文件、硬链接（`st_nlink != 1`）或超出 `max_product_bytes` 的产物。
- **单次尝试内不可变与违规反馈安全**：单次演进尝试全程冻结同一份 `ScopeSpec`，发现任一非 `EDITABLE` 变更即拒绝整个候选并保持父本不变；`ScopeViolationDetail` 只返回命中规则元数据，不泄露 `no_access` 文件内容。

## 关键选择与适用边界

- **当前已接入主链**：`ScopeGuard` 三档路径保护与 `narrow_scope_spec` 已在存储边界与子阶段权限校验中运行；`workspace.py` 的 `execute(..., policy_guard=...)` 已接入 `PolicyGuard` 工具/命令调用门禁；`ExecEnvPolicy.sanitize_env(..., disable_local_hooks=True)` 已在 [command.py](../../../../corsi/substrate/process/command.py) 的 `run_operator_in_subprocess` 启用。
- **待目标环境验收**：各具体 Agent CLI 后端（Claude/Codex/JiuwenSwarm）在真实独立容器/轻量沙箱内独占加载演化后 Tier 3 配置、同时外层严格禁用本地钩子的全链路实机测试仍待对应后端与沙箱集成环境验收。

| 选择 | 依据 | 代价 | 重新考虑条件 |
| --- | --- | --- | --- |
| Tier 3 默认降级为只读 + 显式非宽通配点名 + 沙箱独占加载 | 防止候选借常规 `src/**` 或 `**` 可写规则悄悄改写宿主会自动执行的 Hook/MCP | 确需自演化 Agent 配置的实验必须在 Recipe 显式声明具体路径并运行在沙箱内 | 全部 Worker 均无宿主机直跑路径且所有配置均经声明式白名单签名校验 |
| `inspect_command` 静态递归解包（最大深度 5）并禁用动态替换 | 无需启动子进程即可拦截 `bash -c` / `env` / `sudo` / `xargs` 嵌套写越界与重定向 | 复杂动态 shell 脚本（含 `$()` 或 >5 层包装）会被保守拒绝 | 仅在完全依赖内核/沙箱运行时挂载拦截且放弃应用层前置拦截时放宽 |
| `preserves_managed_requirements` 使用离散四级排序 `os_light < runc < runsc < microvm` | 显式禁止 `container`（`runc`）伪装或静默代替 `runsc` | 跨层配置必须精确声明有效 `isolation_level` | 若新增独立虚拟机或硬件飞地等级，按同一全序插入并同步更新后端协议 |

验证入口见 [Scope 守卫测试](../../../../tests/unit_tests/substrate/test_scope_guard.py)、[策略守卫与三档保护测试](../../../../tests/unit_tests/substrate/storage/test_policy_guard.py) 与 [快照存储测试](../../../../tests/unit_tests/substrate/test_snapshot_store.py)。

## 契约划分与关联

| 规约 | 独立约束的行为 | 使用方 |
| --- | --- | --- |
| [S-03 Scope 路径与表面权限规约](../../specs/S-03-surface-permissions.md) | 三档路径优先级、Tier 3 点名与沙箱独占、`PolicyGuard` 门禁、命令解包与 `preserves_managed_requirements` 不可降级不变量 | `ScopeGuard`、`PolicyGuard`、`SnapshotStore`、`workspace.py` |
| [S-02 受管文件快照规约](../../specs/S-02-snapshot-management.md) | 完整文件快照身份、受限视图物化与基于真实字节 Diff 的候选提交 | `SnapshotStore`、Kernel |
| [S-28 沙箱执行档位与载荷规约](../../specs/S-28-profiles-and-payloads.md) | `os_light` / `runc` / `runsc` 进程与文件系统 OS 级隔离执行 | 沙箱后端、Worker 执行器 |
| [S-10 受管执行规约](../../specs/S-10-managed-execution.md) | 进程监督、截止时间与清理证明 | `ProcessExecutor`、`workspace.py` |

> **2026-12-24 补充**：`enforce_host_harness_trust` 拒绝未知 `isolation_level`；`LocalTarget` / `AgentClient` 与 `validate_experiment` 已通过 `normalize_native` 共享 ACP/计量/D3 门禁字段。外部成熟 Harness 不在 ACP 协议层裁剪原生工具，由物理沙箱边界与 `ScopeGuard` Diff 校验负责安全与公平。

## 来源与署名

原署名与原文 Git blob 保存在 frontmatter 的 `sources`；可用 `git show <git_blob>` 读取。历史验证不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `S_03_surface-permissions` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `B_20261126_1210_duplicate-scope-inputs` | guoyork | yongkang_guo@pku.edu.cn |
| `B_20261117_2317_worker-readonly-precedence` | zhangzhongteng | zhangzhongteng1@huawei.com |
