# 发版产物真实验证清单（L1–L6）

本文分为两部分：**发包前真实产物验证（上传 PyPI 前必须全部通过）**与**发包后轻量在线复核**。为控制耗时而不省略真实内容，验证遵循三项原则：只验同一份待上传产物、用最小代表集覆盖全部 GA 承诺、彼此独立的环境检查并行执行。

## 一、发包前真实产物验证（上传 PyPI 前必过）

推荐一键运行并行预检引擎覆盖 L1–L5 及纯 Python L6 链路，再补齐真实 Agent/跨平台人工抽检项：

```sh
uv run --no-sync python scripts/release_preflight.py \
  --mode release \
  --online \
  --python-versions 3.11,3.12,3.13 \
  --dist-dir dist
```

### L1：产物静态边界、合规元数据与 SHA-256 指纹

- **目标**：确认待上传 Wheel/sdist 不含开发残留或越界条目，元数据与许可证合规，且 sdist 可独立重建 Wheel。
- **验证项**：
  - `scripts/dependency_mode.py --check --mode release` 通过（版本号无 `.dev`、`declared_mode == release`、无直连 URL 依赖）。
  - `twine check --strict dist/*.whl dist/*.tar.gz` 零告警、零错误（`--mode release` 下强制检查）。
  - `scripts/release_preflight.py` 自动核验 Wheel 顶层仅有 `corsi/` 与 `*.dist-info/`，不含 `examples/`、`tests/`、`.agents/`、`.env`、`corsi/harness/AGENTS.md`、`corsi/harness/CLAUDE.md`、任何 `Dockerfile`（`CONTAINER_NO_FRAMEWORK_BASE`）、模型权重、镜像 tar 包或超过 5MB 单文件，同时保留运行时必需的 `corsi/harness/{claude,codex,dsh,pi}/seed/AGENTS.md`。
  - `scripts/release_preflight.py` 自动核验 sdist 顶层包含 `pyproject.toml`、`uv.lock`、`README.md`、`README.zh.md`、`CHANGELOG.md`、`LICENSE`、`Third_Party_Open_Source_Software_Notice.txt` 以及可选镜像模板 `containers/liteagent.Dockerfile`。
  - 确认 Wheel 包含 `.dist-info/licenses/LICENSE` 与 `.dist-info/licenses/Third_Party_Open_Source_Software_Notice.txt`，且 `METADATA` 声明 `Requires-Python: >=3.11,<3.14`。
  - 解压 `dist/*.tar.gz` 到临时目录离线重建 Wheel 并通过同等边界审计。
  - `scripts/release_preflight.py` 自动记录构建前 `HEAD` SHA、`pyproject.toml` 与 `uv.lock` 哈希（脱敏远端 URL），并在构建后与全轨验收结束时复核零漂移；传 `--evidence-dir <EVIDENCE_ROOT>` 可输出外部证据清单 `preflight-manifest.json`（含字节大小、`SHA-256`、工具版本与检查状态）。
  - `scripts/release_preflight.py --check-catalog` 自动核验 `catalog.yaml` 中全部 `fetch` 案例目录与 `required_files` 均存在；记录 `dist/*.whl` 与 `dist/*.tar.gz` 的字节大小与 `SHA-256` 指纹。
  - **跨平台标签边界**：`py3-none-any` 纯 Python 标签不代表全部操作系统上的依赖解析与运行时行为均已验证，回执中必须如实写明实际执行过的 OS / 架构与镜像源。
- **通过判据**：零越界条目、`twine --strict` 零错误、许可证齐全、源码/锁哈希零漂移、sdist 重建成功、catalog 完整性校验通过。

### L2：干净无缓存环境安装、标准 `pip` 与 `uv` 分轨、sdist 直装与升级/卸载

- **目标**：验证零克隆外部用户在仓库外空目录从头安装时依赖解析完整、无源码路径泄漏，且同时兼容标准 `pip` 与 `uv` 安装路径。
- **验证项**：
  - **多版本并行 `uv` 安装**：在仓库外新建临时目录，以 Python `3.11`、`3.12`、`3.13` 并行创建全新 venv，带 `--no-cache` 真实解析依赖安装 `dist/*.whl` 并执行 `uv pip check`。
  - **标准 `pip` 独立分轨**（`--online` 启用）：全新 `python -m venv` 内执行 `python -m pip install --no-cache-dir <wheel>` -> `python -m pip check` -> 仓外导入路径隔离检查与 `corsi --version`；离线模式不伪造通过，如实记为 `SKIPPED_OFFLINE`（`uv pip` 与 `--no-deps` 均不能代替标准 `pip` 验证）。
  - **sdist 直装与生命周期**：独立 venv 直接安装 `dist/*.tar.gz` -> 验证 `corsi --version` -> `--reinstall` 安装 Wheel -> `uninstall corsi` 后确认 `corsi` 命令移除且 `import corsi` 失败。
  - **路径隔离与 GA 基准注册**：确认 12 个核心子包（含 `mcp`）全部解析自 venv 的 `site-packages`；确认 built-in GA 基准（`hello_world`、`searchqa`、`aime`、`hotpotqa`、`nq`、`triviaqa`、`musique`、`local_command`）全部已注册。
  - **可选依赖抽样**：在对应支持平台抽检 `corsi[openjiuwen]`、`corsi[cannbench]`、`corsi[spreadsheetbench]` 至少完成依赖解析检查。
- **通过判据**：`uv` 与标准 `pip` 分轨均无缺失依赖或冲突（离线运行如实标注 `SKIPPED_OFFLINE`），12 个子包与 8 个基准全部可用，卸载无残留入口。

### L3：全部 CLI 入口、6 个 GA 算法预设与 RSI Lab（空态/非空态）

- **目标**：验证全部公开入口、核心算法预设装配与独立 Web 工作台均可用。
- **验证项**：
  - 验证全部 16 个公开命令 `--help`（`agent`、`chat`、`checkpoint`、`doctor`、`evaluate`、`example`、`harness`、`hotfix`、`init`、`liteagent-acp`、`mcp`、`meta-agent`、`plan`、`prepare`、`report`、`run`；`corsi image` 已退役）均退出 0。
  - 验证 `corsi --version`、`doctor`、`example list`、`example show hello_world`、`harness list` 的 `--format json` 输出合法 JSON。
  - 在已安装 Wheel 的 venv 内验证全部 6 个 GA 预设（`gepa`、`ace`、`ahe`、`opro`、`rrsi`、`skillopt`）`build_plan` 通过，并验证负向拦截（`skillopt` 设 `scope.editable: ["prompt"]` 在运行前被拒绝）。
  - 启动 `corsi-lab`（单进程统一提供工作台与 ACP 助手，无独立 `corsi-lab-agent`）分别验证**空工作区**（`/`、`/host-bridge.js`、`/api/meta` 且 `capabilities.assistant == true`、`/api/bootstrap`、`/api/runs`、`/api/overview`）和**非空真实运行工作区**（`corsi-lab --root <ws>` 从 `<ws>/local_runs/` 发现 L6 生成的运行目录，校验 `/api/runs` 非空）。
  - 运行打包资源专项测试：`CORSI_INSTALLED_PYTHON=<venv-python> pytest tests/system_tests/packaging/test_swebench_wheel.py`。
- **通过判据**：全部命令、预设、负向拦截、Lab 空/非空态及 `test_swebench_wheel.py` 全部通过。

### L4：已注册 GA 案例 Git 稀疏检出、离线源与非法 ref 负向校验

- **目标**：验证零内置案例模式下，Git 稀疏检出、防覆盖、离线本地目录源和非法 ref 拦截均按契约工作。
- **验证项**：
  - 基于临时本地 Git 仓库（`CORSI_EXAMPLE_SOURCE=file://...`，模拟 `develop` 与 `v<version>` Tag）拉取从 `catalog.yaml` 动态发现的全部 `GA` 案例（当前含 `agent` 与 `workspace` 类别代表，如 `hello_world`、`searchqa`、`aime`、`workspace_quickstart`）：首次拉取成功且返回合法 `commit`、无 `.git` 残留 -> 非空目录无 `--force` 二次拉取被拒绝 -> 带 `--force` 覆盖成功 -> `corsi plan --format json` 展开成功。
  - 验证 `--source <local-dir>` 离线目录模式可拉取并展开 `workspace` 类别代表案例。
  - **负向非法 ref 拦截**：传入不存在的 `--ref nonexistent-ref-xyz`，验证 `corsi example fetch` 必须失败、退出非零且不残留目标目录。
- **通过判据**：全部动态发现的 GA 案例 Git 稀疏检出与离线拉取正常、防覆盖生效、非法 ref 必拒收。

### L5：容器解耦边界、可选 `liteagent` 隔离镜像与跨平台边界

- **目标**：验证 Wheel 与 `corsi/` 内零 `Dockerfile`、零运行时容器根资产，并确认独立模板 `containers/liteagent.Dockerfile` 与宿主机 `os_light` 沙箱边界清晰。
- **验证项**：
  - `scripts/agent_lint/check.py` 与 `scripts/dependency_mode.py` 确认 `corsi/` 下无任何 `*Dockerfile*`，`containers/` 仅含 `*.Dockerfile` 与 `README.md`，Wheel 无容器模板。
  - （可选，仅在需要容器隔离时）在仓库根目录执行 `docker build -f containers/liteagent.Dockerfile -t corsi-liteagent:latest .`（支持 `podman` / `nerdctl` 及 `--build-arg UV_DEFAULT_INDEX=...`、`--build-arg HTTPS_PROXY=...` 透传；验证冷构建成功且二次构建复用依赖层缓存）。
  - 平台矩阵核验：
    - Linux `x86_64`：默认零镜像 ACP 与 `*-source` 宿主机 `os_light`（`bwrap`）原生可用；可选 `liteagent` 容器隔离与 `jiuwenswarm` 原生运行
    - macOS Apple Silicon (`arm64`)：原生零镜像 ACP / `liteagent` / `workspace` 与 `os_light`（`sandbox-exec`）；确认 `jiuwenswarm` 跨架构（`linux/amd64`）提示清晰
    - Windows WSL2 (Ubuntu)：Docker Desktop Linux containers 模式下 `liteagent` 与 `corsi init` 可用
- **通过判据**：`corsi/` 与 Wheel 零 `Dockerfile` 门禁通过；按需构建 `containers/liteagent.Dockerfile` 可用且缓存命中；受限平台提示准确。

### L6：真实最小闭环、恢复、迁移评估与安全底线

- **目标**：证明核心用户主流程在干净安装环境中可真实跑通、多轮演进、可恢复、可查历史且零明文密钥泄露。
- **验证方式**：阶段 1 `release_preflight.py` 自动完成无模型 `workspace_quickstart` 基线闭环与哨兵密钥检查；阶段 2 通过 `.agents/skills/corsi-release/scripts/real_smoke_helper.py`（`probe` 预探 -> 用户交互选配 -> `run` 并发执行）消费同一份候选 Wheel 与案例源目录，矩阵明细与陷阱见 [real-smoke-scenarios.md](real-smoke-scenarios.md)。
- **验证项**：
  - **Workspace 纯 Python 基线**（阶段 1 自动）：基于 L4 拉取的 `workspace_quickstart` 在 `<ws>/local_runs/<run>` 跑通 `prepare` -> `evaluate` -> `report` -> `checkpoint list`，并验证 `corsi-lab` 非空态。
  - **按类别选配的真实闭环**（阶段 2 默认 `--scenarios by-category`，亦支持 `category:<name>`、`all` 与显式场景 ID）：按能力类别（`agent` / `workspace` / `coevolution` / `game` / `runtime` + `custom`）由脚本依据宿主条件自适应各选首个可用代表，不可用类别显式标 `SKIPPED`，高风险或受改动影响类别按需多挑（详见 [real-smoke-scenarios.md](real-smoke-scenarios.md)），并发运行并输出 `summary.json` 与 `receipt.md`。
  - **重点加选与自定义配方**（按宿主条件与变更范围勾选，未勾选或宿主不可用均标 `SKIPPED`）：可从 `agent`、`workspace`、`game`、`runtime` 等类别加选场景（如 `agent-skillopt`、`workspace-custom-sdk`、`agent-aime`、`agent-qa-local`、`game-group-evolve`、`agent-jiuwenswarm`）或挂载 `--custom-recipe`。
  - **全局底线**：对本批 `<output-dir>/local_runs/` 与 `<output-dir>/logs/` 扫描真实 API Key 及哨兵密钥确保零明文泄露，并抽检 `corsi-lab --root <output-dir>` 的 `/api/runs` 非空发现。
- **通过判据**：全部选中场景符合 [real-smoke-scenarios.md](real-smoke-scenarios.md) 判据、`--resume` 与条件 `evaluate --from-run` 正常、`checkpoint list` 可读、零明文密钥泄露、`corsi-lab` 非空态通过；未勾选场景明确标为 `SKIPPED`。

## 二、发包后轻量在线复核（确认线上源与直链无误）

由于上传的是同一份已通过 L1–L6 的产物，发后无需重复全量重跑，仅做在线链路确认：

- **PyPI / TestPyPI 直装**：在临时空 venv 执行 `pip install --no-cache-dir corsi==<ver>`（RC 从 TestPyPI 安装），核对 `corsi --version` 与 `site-packages` 路径。
- **默认远端 Tag 稀疏检出**：不设置 `CORSI_EXAMPLE_SOURCE` / `--source`，执行 `corsi example fetch hello_world --version <ver> --dest ./online-check` 与 `corsi plan --config ./online-check/recipe.yaml`（并可附加 `--source github` 复核 GitHub 镜像），确认检出成功且无 `.git` 残留。

## 验收回执记录模板

```text
版本 / Tag: vX.Y.Z
来源远端 URL / 完整 HEAD SHA: <redacted-url> / <full-sha>
构建前后哈希一致 (pyproject / uv.lock): [PASS | FAIL] - <pyproject-sha> / <uv-lock-sha>
执行日期 / 执行人: YYYY-MM-DD / <name>
宿主与工具链: OS / arch / Python / uv / Node / OCI CLI
索引 / 镜像源说明: <pypi.org 直连 或 具体镜像域名>
外部证据目录 (EVIDENCE_ROOT): <path-to-preflight-manifest.json & logs>
待传 Wheel (大小 / SHA-256): <bytes>B / <sha256>
待传 sdist (大小 / SHA-256): <bytes>B / <sha256>

[发包前四维真实验证]
维度 1 静态与合规（L1 边界/twine/许可证/锁 diff）: [PASS | FAIL | UNVERIFIED] - 备注
维度 2 包内容与容器解耦（L5 / catalog 全量案例完整性）: [PASS | FAIL | UNVERIFIED] - 备注 (平台 / 镜像源)
维度 3 干净安装与兼容性（L2 多版本/sdist/卸载）:   [PASS | FAIL | UNVERIFIED] - uv pip check: <> | 标准 pip install+check: [PASS | SKIPPED_OFFLINE | FAIL]
维度 4 运行与并发冒烟（L3/L4/L6）:
  L3 全 CLI/6 GA 预设/Lab/资源: [PASS | FAIL | UNVERIFIED] - 备注 (空态 + 非空态)
  L4 GA 案例/离线源/非法 ref:   [PASS | FAIL | UNVERIFIED] - 备注
  L6 真实闭环/恢复/迁移/脱敏:   [PASS | FAIL | UNVERIFIED] - 附 summary.json / receipt.md 路径
    按类抽样 (by-category):     [PASS | FAIL | SKIPPED] - 写明 5 个内置类别代表及宿主不可用跳过项
    加选与自定义 (category/ID/custom): [PASS | FAIL | SKIPPED] - 写明加选场景与自定义配方
    全局脱敏与 Lab 非空态:      [PASS | FAIL | SKIPPED] - 备注

[未验证项与边界说明]
- <显式列出本次未跑的平台/Python 版本/在线项/容器构建；禁止将未跑项记为 PASS>

[发包后轻量在线复核]
TestPyPI / PyPI 无缓存直装:    [PASS | FAIL | UNVERIFIED] - 备注
默认 GitCode Release fetch:    [PASS | FAIL | UNVERIFIED] - 备注
```
