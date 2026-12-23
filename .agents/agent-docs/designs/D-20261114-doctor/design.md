---
title: 环境预检设计
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: D
id: D-20261114-doctor
modules:
- doctor
files:
- corsi/application/doctor.py
- corsi/application/doctor_probes.py
- corsi/kernel/dispatch/preflight.py
- corsi/substrate/input_resources.py
sources:
- id: S_20_doctor
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: d4af3aaaccf34556fe6ad288260ece969d1650a3
- id: D-20261114-1123-corsi-doctor
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: ca4f13e482c047f955ba27b9ad44880339754d0f
- id: D-20261114-1126-corsi-usage-skills
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 430e9c762aaec52131c969bf9abe06cd35515ea4
- id: F_20261114_1509_doctor-preflight-and-skills
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 03f09b553d267d92af914bc2ed81363d2791d81d
- id: B_20261114_1736_declared-input-resources
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 97f0f404cd6f43bec5020174af1a145b8e288a90
- id: B_20261125_1504_doctor-fixed-gate
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: e714e79d2d5e7db436eb3880ed961d1a2feabb51
---

# 环境预检设计

Doctor 在创建业务资源或正式运行前，统一核对宿主平台（含原生 Windows 拒绝、WSL2 DrvFs 降速拦截与工作区 LF 行尾校验）、所选组件、显式声明的输入资源和凭据/报价前提；任何主动进程、容器或模型探测均须由明确 CLI 选项授权。例如用户执行 `corsi doctor` 或触发启动 `preflight` 时，诊断器先运行无副作用的静态与主机检查，再按配置交接至 `normalize_recipe` 或 `plan_experiment` 验证组件契约，最终输出脱敏后的结构化检查清单，不写业务归档，也不替运行期保证远程服务永久可用。

## 职责与代码组织

本模块维护宿主预检与诊断编排（`doctor.py`）、显式授权的容器/模型主动探测（`doctor_probes.py`）、受管进程范围自检（`preflight.py`）和组件 `input_resources` 声明校验（`input_resources.py`）。CLI 参数解析与退出码映射归 [S-12](../../specs/S-12-unified-cli.md)，Recipe/Experiment 校验核心归 [S-11](../../specs/S-11-recipe-assembly.md)，进程结束证明归 [S-10](../../specs/S-10-managed-execution.md)，费用与报价口径归 [S-06](../../specs/S-06-call-metering.md)。

```text
corsi/
├── doctor.py                       # host_checks、wsl2/EOL 检查、环境检查与 diagnose 编排
├── doctor_probes.py                # --deep 容器创建删除探测与 --probe-model 最小模型探测
├── kernel/dispatch/
│   └── preflight.py                # --active 最小短命进程范围自检 (scope_self_check)
└── substrate/
    └── input_resources.py          # 校验组件 input_resources(config) 绝对路径与类型声明
```

入口见 [doctor.py](../../../../corsi/application/doctor.py)、[doctor_probes.py](../../../../corsi/application/doctor_probes.py)、[preflight.py](../../../../corsi/kernel/dispatch/preflight.py) 与 [input_resources.py](../../../../corsi/substrate/input_resources.py)。

| 组成部分 | 负责的行为 | 交接对象与内容 | 代码入口 |
| --- | --- | --- | --- |
| 静态诊断与编排 | 执行 `host_checks`（`host.python`、`process.scope`、`wsl.filesystem`）、`workspace_eol_check`、`config.data`、`environment_checks` 与 `broker.readiness` | 向 CLI（`S-12`）与启动 preflight 输出脱敏 `checks` 列表 | [doctor.py](../../../../corsi/application/doctor.py) |
| 显式主动探测 | 仅在 `--deep` / `--probe-model` 授权下创建并清理本地测试容器或发送单次 16-token 模型探针 | 将探测结果与失败残留证据交回 `diagnose()` | [doctor_probes.py](../../../../corsi/application/doctor_probes.py) |
| 范围自检 | 启动 5 秒短命 `ScopeCheck.wait` 子进程，证明观测、终止与回收完整 | 为 `process.scope (mode=active)` 与 `--components` 前置门禁提供实证 | [preflight.py](../../../../corsi/kernel/dispatch/preflight.py) |
| 输入资源声明校验 | 校验组件 `input_resources(config)` 返回的 `field`/`path`/`kind` 绝对路径规范，不按字段名猜测 | 将合法清单交由 `input_resource_checks` 按静态文件或延迟计划核对 | [input_resources.py](../../../../corsi/substrate/input_resources.py) |
| 相邻模块 | `S-11` 负责配方规范化与组件契约校验；`S-12` 负责 `exit_code` 计算与 JSON/text 输出；`broker_environment` 负责本机/外部 Broker 就绪查询 | 消费冻结配置 `frozen=True` 与各组件检查证据 | [S-11](../../specs/S-11-recipe-assembly.md) · [S-12](../../specs/S-12-unified-cli.md) |

## 核心模型与事实归属

| 对象 | 身份与作用域 | 写入方 | 读取方 | 权威来源或派生依据 |
| --- | --- | --- | --- | --- |
| 检查项 `check` | `id` + `mode`（`static`/`active`） | `doctor.py` / `doctor_probes.py` | `diagnose()`、CLI、启动 preflight | 状态仅取 `pass`/`warn`/`fail`/`skip`/`blocked`，`evidence` 脱敏 |
| 诊断报告 | `schema_version=1, operation="doctor"` | `diagnose()` | CLI 输出编码器、调用方 | 本次只读观测快照，不写入运行归档 |
| `input_resources` 清单 | `(component, field, path, kind)` | 组件 `input_resources(config)` 钩子 | `input_resource_checks` | 组件显式声明为唯一依据，严禁按 `train`/`manifest` 等字段名猜测 |
| `generated_resources` 延迟项 | `(field, resolved_path, kind)` 精确三元组 | `plan_experiment` 内存准备计划 | `input_resource_checks` | 仅当字段、解析绝对路径与类型精确一致时才允许准备前 `skip` |
| 主动探测残留证据 | 临时容器名或 `scope` 证据目录 | `ContainerProbeError` / `ExecutionUncertain` | 运维排错、诊断输出 | 终止未确认或删除失败时保留路径与名称，严禁盲目重试 |

## 一次完整运行

```mermaid
flowchart TD
    A[开始 diagnose / preflight] --> B[host_checks:<br/>host.python / process.scope / wsl.filesystem]
    B --> C{当前目录存在 .gitattributes?}
    C -- 是 --> D[workspace_eol_check<br/>校验 eol=lf 与 CRLF 文件]
    C -- 否 --> E[解析 Recipe / Experiment -> config.data]
    D --> E
    E --> F{请求 --active 或 --components?}
    F -- 是 --> G{前置主机与 config.data 通过?}
    G -- 否 --> H[process.scope & config.components 标为 blocked]
    G -- 是 --> I[scope_self_check / normalize_recipe frozen=True]
    F -- 否 --> J[environment_checks:<br/>credentials / backend / runtime / input / cache / prices / run.dir]
    H --> J
    I --> J
    J --> K[broker.readiness 与 dsh_reference 就绪检查]
    K --> L[active_probes: 仅授权时执行 --deep / --probe-model]
    L --> M[返回脱敏 checks 列表]
```

1. **宿主平台与 WSL2/行尾前置防线**：
   - **纯原生 Windows (`win32`) 拒绝支持**：`host_checks()` 检测到 `sys.platform == "win32"` 时，`host.python` 直接返回 `fail`（`Pure native Windows is unsupported; run CO-RSI inside WSL2 + Docker.`），并在 `remediation` 中引导用户安装 WSL2 (Ubuntu) + Docker Desktop WSL2 后端且将工作区迁入 Linux 原生文件系统（`~/`）。仅在 `linux` 或 `darwin` 上且 Python 版本满足 `>=3.11,<3.14` 时判定 `pass`。
   - **WSL2 `/mnt/<drive>` DrvFs 降速路径拦截 (`wsl.filesystem`)**：`is_wsl2()` 通过 `WSL_DISTRO_NAME` / `WSL_INTEROP` 环境变量或读取 `/proc/version` 中是否包含 `microsoft` 识别 WSL2；`wsl2_filesystem_check()` 将目标路径 `resolve()` 后匹配 `^/mnt/[A-Za-z](?:/|$)`，命中即返回 `fail` 并指引迁至 WSL2 原生 ext4 文件系统以恢复 POSIX 权限语义与 I/O 性能；非 WSL2 宿主则标为 `skip`（`required=False`）。
   - **工作区行尾符校验 (`workspace.eol`)**：当当前工作目录存在 `.gitattributes` 时，`diagnose()` 调用 `workspace_eol_check()` 检查 `.gitattributes` 是否存在且包含 `eol=lf` 规则，并抽样扫描根目录下及 `containers`/`src`/`adapters` 子目录（跳过 `.git`/`__pycache__`/`.venv`/`node_modules` 及 `corsi/harness/codex/seed`，每目录上限 500 个）中的 `.sh` 与 `.py` 文件；若任一文件包含 CRLF（`b"\r\n"`），立即返回 `fail`（保留最多 20 个违规文件列表），指引使用 `git add --renormalize .` 或 `dos2unix` 修复。
2. **配置规范化与冻结重检**：Recipe 直接进入 `load_recipe(..., components=False)`；Experiment 先经 `plan_experiment` 生成内存 Recipe、数据缓存计划与 `generated_resources` 延迟清单，再进入 `normalize_recipe(..., components=False)`。当启用 `--components` 时，由于静态阶段已解析并固定方法归属绑定，第二次调用采用 `normalize_recipe(..., frozen=True)`，避免将 AHE 注入的固定 Gate 误判为用户越权覆盖。
3. **非侵入环境与资源检查**：`environment_checks()` 仅针对激活引用的原生组件（`NATIVE_TYPES`）与 Broker 容器会话检查环境变量存在性、后端脚本/解释器可读可执行性（其中 Broker 容器模式的网关密钥和地址仅在调度端忽略，不因调度端无 Docker CLI 而失败）、`data.cache` SHA-256、价格表与 `run.directory` 父目录写权限；未声明 `input_resources` 的第三方组件标为 `skip` 而不是失败或放行。
4. **显式主动探测**：`--active` 运行 5 秒短命 `ScopeCheck.wait`；`--deep` 必须配合 `--image` 对已有本地镜像执行 `docker image inspect` -> `docker create --pull=never --network=none` -> `docker rm -f`（绝不拉取镜像）；`--probe-model` 先向 `stderr` 警示可能产生费用，再向 OpenAI-compatible 服务的 `/chat/completions` 发送单次无重定向、最多 16 输出 token、无重试请求（30 秒超时）。

## 失败、资源与恢复

- **前置阻断与错误隔离**：数据配置失败不得阻断独立 `host_checks()`；`host.python` 或 `config.data` 失败时，`process.scope (mode=active)` 与 `config.components` 必须明确标为 `blocked` 并记录 `blocked_by`，在总体判定 `failed(checks)` 中被视作必需项阻断。
- **凭据与插件异常脱敏**：`model.credentials` 仅记录变量名与布尔存在性，绝不打印密钥或完整客户端参数；第三方组件或探测异常只输出脱敏消息与异常类名。
- **主动探测超时与残留保护**：`scope_self_check`（5s 执行 + 5s 清理）、`container_probe`（30s）与 `model_probe`（30s）在取消或超时后均须经 `ProcessExecutor.reconcile()` 或受管清理确认结束；一旦触发 `ExecutionUncertain` 或 `ContainerProbeError`，必须保留证据目录或容器名称并返回失败，严禁自动重试未知清理状态。
- **零业务归档副作用**：所有预检与诊断均不创建或修改正式运行归档；恢复已有运行时 `input_resource_checks(..., resume=True)` 直接 `skip`，尊重已冻结运行快照。

## 关键选择与适用边界

- **当前已接入主链**：`doctor.py` 的 `host_checks()` 已默认接入纯原生 Windows (`win32`) 拒绝与 `wsl.filesystem`（`/mnt/<drive>` DrvFs 拦截）检查，`diagnose()` 已按工作区 `.gitattributes` 存在性接入 `workspace.eol` 检查，`--active`/`--components`/`--deep`/`--probe-model` 与启动 `preflight` 共用同一检查核心。
- **待目标环境验收**：WSL2 真实 DrvFs 环境切换与 Windows 宿主机拒绝提示、`--deep` 真实 Linux 容器探测以及 JiuwenSwarm Linux x86_64 实机路径，仍需在对应目标平台上现场验收（当前 macOS 宿主单测通过替身平台标识、环境变量与临时文件树覆盖了 `win32`/`wsl2`/`workspace.eol` 分支）。

| 选择 | 依据 | 代价 | 重新考虑条件 |
| --- | --- | --- | --- |
| 默认只读诊断、主动探测严格需命令行显式授权 | 防止用户在排查配置时意外拉取镜像、产生模型账单或执行不可信插件代码 | 未传 `--active`/`--deep`/`--probe-model` 时只能做静态存在性与就绪查询 | 若未来所有探测均运行在零费用本地替身或沙箱内，可放宽本地只读探测限制 |
| 在 `host_checks` 拒绝纯原生 Windows 并拦截 WSL2 `/mnt/` | 容器沙箱、tmux socket 与文件权限位均依赖 POSIX 语义，Windows DrvFs 跨系统 I/O 降速显著且行尾易混入 CRLF | Windows 开发者必须先部署 WSL2 + Docker 并将仓库放在 `~/` 下 | 除非未来全仓提供完整的 Windows 原生隔离后端与卷映射方案 |
| 仅依据显式 `input_resources(config)` 检查外部路径 | 避免按 `train`/`manifest`/`source_dir` 同名字段猜测非路径字符串导致误报 | 第三方插件若未实现 `input_resources` 则该项只能记为 `skip` | 将 `input_resources` 升级为所有新注册组件的强制接口后可消除未知跳过 |

验证入口见 [探测单测](../../../../tests/unit_tests/doctor/test_probes.py)、[WSL2 与 EOL 单测](../../../../tests/unit_tests/doctor/test_wsl2_and_eol.py)、[声明式输入测试](../../../../tests/unit_tests/doctor/test_declared_inputs.py)、[输入资源规则测试](../../../../tests/unit_tests/doctor/test_input_resource_rules.py)、[托管后端元数据测试](../../../../tests/unit_tests/doctor/test_managed_backend_metadata.py) 与 [CLI 集成测试](../../../../tests/system_tests/cli/test_doctor.py)。

## 契约划分与关联

| 规约 | 独立约束的行为 | 使用方 |
| --- | --- | --- |
| [S-20 环境诊断与启动预检规约](../../specs/S-20-doctor.md) | 稳定检查目录、五态语义、输入资源依据、主动探测授权与残留边界 | `doctor.py`、`doctor_probes.py`、启动 `preflight` |
| [S-11 配方装配规约](../../specs/S-11-recipe-assembly.md) | Recipe/Experiment 校验核心、`frozen=True` 重检与组件契约验证 | `diagnose()`、`--components` |
| [S-12 统一 CLI 规约](../../specs/S-12-unified-cli.md) | `exit_code` 汇总、文本/JSON 输出编码及失败证据归档 | CLI 入口 |
| [S-10 受管执行规约](../../specs/S-10-managed-execution.md) | 进程范围观测、终止确认与 `ExecutionUncertain` 判据 | `preflight.py`、`doctor_probes.py` |
| [S-06 调用计量规约](../../specs/S-06-call-metering.md) | 价格目录缺失降级警告与有效预算限额解释 | `model.prices` 检查 |

## 来源与署名

原署名与原文 Git blob 保存在 frontmatter 的 `sources`；可用 `git show <git_blob>` 读取。历史验证不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `S_20_doctor` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `D-20261114-1123-corsi-doctor` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `D-20261114-1126-corsi-usage-skills` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261114_1509_doctor-preflight-and-skills` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `B_20261114_1736_declared-input-resources` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `B_20261125_1504_doctor-fixed-gate` | longyongliu | longyongliu@huawei.com |
