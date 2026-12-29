# 发版核对基线与已知坑点

本文沉淀历次发版准备过程中**实际核实过的基线状态与踩坑防护**，供后续发版或跨机器交接时对照排查。

> **重要说明**：下文记录的日期、分支与提交 SHA 仅作为**历史诊断依据**，不是未来发版任务的默认目标版本或分支；每次发版均须以当次冻结的真实源码与 `HEAD` SHA 为准。

## 历史核对基线

| 核对日期 | 分支 / 基线提交 | 已验证范围 | 明确未验 / 延后项 |
| --- | --- | --- | --- |
| 2026-12-28 | `chore/v0.1.0-release-prep`（基于 `07f4db719`） | 离线 L1–L4、`uv pip` 多版本（3.11 / 3.13）安装、`twine --strict`（缓存）、24/24 案例归档摘要、`workspace_quickstart` 基线与 Lab 非空态、阶段 2 `real_smoke_helper.py` 离线单测 | 在线无缓存 `python -m pip install` + `pip check`、真实模型并发 `run`、Python 3.12、Linux `x86_64` `jiuwenswarm`、GitCode Release 匿名直链、TestPyPI/PyPI 上传演练 |

## 已确认的发版坑点与当前防护

| 坑点 | 现象 / 风险 | 当前防护机制 |
| --- | --- | --- |
| `uv pip` 不等价标准 `pip` | 仅跑 `uv pip install` 可能掩盖标准 `pip` 解析器或元数据兼容性问题 | `release_preflight.py --online` 新增独立 venv 的 `python -m pip install --no-cache-dir` + `pip check`；离线模式如实记 `SKIPPED_OFFLINE`，并保留 `uv pip check` |
| `uv.lock` 意外漂移或降级 | 不同版本 `uv` 或无意升级操作可能静默改写锁文件结构或第三方包版本 | `release_preflight.py` 在构建前后校验 `HEAD` SHA、`pyproject.toml` 与 `uv.lock` 哈希一致；流程要求语义检查 `git diff uv.lock` |
| 版本前缀或模式失配 | 误传 `v0.1.0`、`.dev` 流入 `release/vX.Y.x` 或正式版号误合入 `develop` | `set_version.py` 严格校验 PEP 440（拒绝 `v` 前缀）并联动 `dependency_mode.py --check` 双向硬拦 |
| `searchqa/smoke` 强模型满分短路 | 强模型在简单样本上可能触发 `perfect_minibatch` 跳过变异，导致“没验证真实代码 diff” | 核心 6 场景中纳入 `workspace-quickstart` 与 `workspace-custom-sdk`（种子代码故意含缺陷），确保真实产出补丁并校验不退化 |
| Workspace 占位凭据与 `.env` 泄漏 | `recipe.yaml` 默认含 `api.example.invalid` 占位；Agent `.env` 若误落输出目录会触发密钥扫描误报 | `real_smoke_helper.py` 仅在临时副本注入 `api_base`/`model` 与 `api_key_env`（绝不写明文 Key），Agent `.env` 独立放 `<scratch>/workspaces/` |
| `tank_arena/baseline.yaml` 相对路径 | 案例拉取到仓外后 `target.context: ../../corsi/...` 失效 | `real_smoke_helper.py` 自动改写为候选 venv 已安装 `corsi` 包内的 `adapters/benchmark/games/tank/context` |
| 前端源码误打入 Wheel | `corsi/lab/frontend/` 若未显式排除会膨胀 Wheel 并混入未编译源码 | `pyproject.toml` 显式排除 `corsi/lab/frontend/**`，`release_preflight.py` 的 `audit_wheel` 硬拦截回归 |
| 混合代理 `ALL_PROXY=socks5://` 缺 `socksio` | `AsyncOpenAI` 默认 `httpx` 客户端读取 `ALL_PROXY=socks5://` 时抛 `ImportError`，导致 Workspace 演进阶段直接失败 | 在 `pyproject.toml` 核心依赖声明 `socksio>=1,<2` 并同步 `uv.lock`，确保 SOCKS5/混合代理用户开箱可用 |
| 受管 `jiuwenswarm` 环境未传递 `bin_dir` | `target.environment` / `python_executable` 就绪后，`AgentTarget` / `ACPWorker` 调 `JiuwenSwarmRuntimeProvider.start()` 未传 `bin_dir`，仅搜全局 `PATH` 报找不到 `jiuwenswarm-app` | 通过 `resolve_managed_bin_dir()`（不 `resolve()` 保留 venv 软链）向 `JiuwenSwarmRuntimeProvider.start()` 显式传入 `bin_dir` |
| `JiuwenSwarm` 子进程继承宿主 `PYTHONPATH` | `LocalTarget` 将宿主 venv `site-packages` 写入 `PYTHONPATH`，污染独立 `jiuwenswarm` 环境的 `openjiuwen`/`opentelemetry` 导致启动崩溃 | `JiuwenSwarmRuntimeProvider.start()` 组装 `merged_env` 后显式 `pop("PYTHONPATH", None)`，隔离外部运行环境 |
| 外部 `home_dir` 残留 3 份明文 `.env` | `LocalTarget` 将 `home_dir` 放在 `<run_dir>/acp-homes/` 下，`stop()` 因 `owns_home_dir=False` 未删除 `isolated.env`、`config/.env` 与 `infra/config/.env` | `JiuwenSwarmRuntimeProvider` 记录 `dotenv_paths`，无论 `owns_home_dir` 是否为真，都在异常回滚与 `stop()` 中统一清理 |
