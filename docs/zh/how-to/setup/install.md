# 安装 Co-RSI

安装完成后，你可以启动 `corsi`，检查 LiteAgent 的本地资源，并展开内置的 SearchQA 配置。

## 选择安装方式

| 你要做什么 | 安装方式 |
| --- | --- |
| 首次运行沙箱案例、修改代码或复现研究 | [从源码安装](#从源码安装) |
| 在独立的 Python 环境中使用已有版本的 CLI | [使用 pip 安装](#使用-pip-安装) |

## 环境要求

Linux、macOS 和 Windows WSL2（Ubuntu，不支持纯原生 Windows）使用 Python 3.11–3.13。Windows 用户须在 WSL2 终端中执行下列命令，并将仓库放在 WSL2 原生 Linux 文件系统（如 `~/`，避免 `/mnt/<盘符>`）。默认 SearchQA 需要可用的模型服务，可在本机运行。

若要在没有系统 Node.js 24 的环境中本机运行四款游戏，可按需安装可选依赖 `corsi[games]`（`nodejs-wheel-binaries`，Linux 和 macOS 约 60 MB），运行时位于 Python 环境中，不修改系统 PATH。更新已有安装时，请在原环境中执行 `python -m pip install --upgrade corsi` 或在更新源码后执行 `uv sync --locked`。

如果要在 Windows 上使用容器模式，请启动启用了 WSL2 后端的 Docker Desktop。要确认 Docker 已就绪，在 WSL2 终端运行：

```sh
docker info --format '{{.OSType}}'
```

输出 `linux` 表示 Docker 使用案例所需的 Linux 容器模式。如果输出 `windows`，右键单击任务栏通知区域的 Docker 图标，选择 **Switch to Linux containers**，切换完成后再执行一次检查。

## 从源码安装

准备 Git 和 uv，然后克隆 Co-RSI 上游仓库的 `develop` 分支。已有该分支的源码时，进入含 `pyproject.toml` 和 `uv.lock` 的根目录，从 `uv sync --locked` 开始。

```sh
git clone --branch develop https://gitcode.com/openJiuwen/co-rsi.git co-rsi
cd co-rsi
uv sync --locked
uv run corsi --help
```

后续源码命令从仓库根目录执行。其他案例所需的 Harness、工具和环境见 [支持清单](../../reference/supported-components.md)。

## 使用 pip 安装

外部用户无需克隆仓库源码，可直接在独立 Python 环境中通过 `pip install corsi` 安装：

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install corsi
corsi --version
corsi doctor
```

说明：

- `corsi doctor` 遵循**只检不建**原则：检查 Python、Docker/Buildx、CPU 架构（Linux `x86_64` 与 Apple Silicon `arm64`）、本机镜像缓存与 `.env` 凭据指引。
- 默认运行经零镜像统一 ACP 执行，无需构建任何容器镜像。需要容器隔离时，可使用标准 OCI CLI 构建可选精简镜像（`docker build -f containers/liteagent.Dockerfile -t corsi-liteagent:latest .`，亦支持 `podman`、`nerdctl`）；旧版 `framework` 与各 Harness 重型镜像（`corsi-codex`、`corsi-claude`、`corsi-dsh`、`corsi-pi`、`corsi-jiuwenswarm`、`corsi-corsi`）均已退役。国内源或代理环境可传入标准参数：`--build-arg UV_DEFAULT_INDEX=...`、`--build-arg UV_INDEX_URL=...` 与 `--build-arg HTTPS_PROXY=...`。
- 通过 `corsi init --dir demo` 初始化空白可编辑工作区，或用 `corsi example fetch <name> --dest DIR` 经 Git 稀疏检出按需拉取官方案例（离线或镜像可传 `--source`）。

## 配置模型并检查运行环境

通过 `corsi init --dir demo` 初始化目录并从 `demo/.env.example` 创建 `.env`（或通过 `corsi example fetch searchqa --dest ./demo` 获取案例）。设置 `OPENAI_BASE_URL`、`OPENAI_API_KEY` 和 `MODEL_NAME` 供 Target 答题；运行演进时设置 `WORKER_MODEL_NAME`。容器中的运行时需要能够访问该服务。启动 Docker 后检查 SearchQA 的运行条件：

```sh
uv run corsi doctor --config demo/recipe.yaml
```

## 判断安装是否成功

pip 用户在已激活的环境执行下表的命令。源码用户把命令开头的 `corsi` 换成 `uv run corsi`。

| 命令 | 预期输出 | 这项检查说明什么 |
| --- | --- | --- |
| `corsi --help` | 列出 `doctor`、`init`、`plan`、`prepare`、`run`、`evaluate`、`report`、`example`、`harness` 等命令 | 当前环境可以启动 CLI |
| `corsi harness list` | 列出内置 Harness 能力与支持成熟度（`LiteAgent`、`JiuwenSwarm` 为 GA） | 注册表与后端声明可加载 |
| `corsi agent check --backend liteagent --format json` | `ready: true` 和 `model_calls: 0` | LiteAgent 的本地资源可以加载。检查只在本地执行，模型变量可以仍显示为未配置。 |
| `corsi plan --config demo/recipe.yaml --format json` | 显示展开后的计划、字段来源溯源及 `Scope` 边界 | 安装环境可以解析配方并校验算子兼容 |

要从页面开始，请按[网页端指南](run-in-browser.md)启动服务、准备运行镜像并填写模型设置。命令行用户也可按 [CLI 操作](../../tutorial/01-first-evolution.md#准备案例和运行环境) 配置模型。首次运行会获取题库，已有缓存时会复用。

## 安装后从哪里开始

| 你要做什么 | 从哪里开始 |
| --- | --- |
| 在浏览器运行第一个实验 | 从仓库根目录执行 `uv run corsi-lab`，打开 <http://127.0.0.1:8080>，按[网页端指南](run-in-browser.md)选择案例。 |
| 在命令行运行第一个实验 | 按 [CLI 用户指南](../../tutorial/01-first-evolution.md) 准备 SearchQA 配置、启动运行和查阅结果。 |
| 将 RSI Lab 安装到 WorkSwarm | 按 [RSI Lab 指南](../../../../plugins/rsi-lab/README.md) 设置安装位置、命名实例和连接，并从页面选择案例。 |

需要在报告中估算费用时，可查阅[模型报价规范](../../reference/model-pricing.md)。

## 安装官方 Codex 运行时

使用 `pip install "corsi[codex]"` 安装官方 Codex Python SDK 及同版本的预编译运行时，或从源码执行 `uv sync --extra codex`。执行 `corsi agent check --backend codex --format json` 检查可选依赖。安装过程无需 Rust。Worker 和固定内核 Target 的 Broker、镜像及模型设置见 [Hello World 自检](../../../../examples/hello_world/README.md)。

## 安装 DeepSeek Harness RC

使用 `pip install "corsi[dsh]"` 或 `uv sync --extra dsh` 安装 PyPI 官方 `0.2.2rc2` SDK 与同版预编译运行时。Worker 和固定内核 Target 使用 Broker 的 DSH Task 镜像。源码 Target 的依赖和构建只在显式准备时启用。[DSH 容器与源码入口](#dsh-内核源码实验)

## 安装 Pi Coding Agent

从宿主 CLI 运行 Pi 案例时，按配方使用 Pi Worker 和固定内核 Target 所需镜像。镜像通过固定发行版的官方安装清单取得 npm 包。宿主的 Python 安装无需 Pi 或 Node。需要构建 Pi 内核候选时，通过 `corsi agent setup --backend pi-source` 显式准备仓外源码环境。[Pi 容器与源码入口](#pi-内核源码实验)

## 安装 Claude Code

Claude Code Task 镜像通过 `corsi[claude]` 安装官方 Agent SDK `0.2.189` 及随 wheel 提供的 CLI `2.1.332`。可以在 Task 镜像中运行 `corsi agent check --backend claude` 核对安装。Worker 与固定内核 Target 共用该镜像。[Hello World 自检](../../../../examples/hello_world/README.md)

## 内核源码实验

以下步骤用于构建和评测修改过的 Harness 内核。请从 Co-RSI 仓库根目录执行构建命令，并连接配置了对应产物目录的外部 Broker。

### Codex 内核源码实验

源码实验显式选择 `codex-source`。准备命令先检查宿主机 `cargo`、`rustc`（`1.99.1`）、`clang`、`cmake` 及 `os_light` 沙箱（Linux `bwrap` 或 macOS `/usr/bin/sandbox-exec`），随后在仓外目录检出锁定的官方源码、核对 V8 依赖并编译基线；候选构建在断网 `os_light` 沙箱内隔离执行。

```bash
corsi agent setup --backend codex-source --directory /absolute/external/codex-source
```

以 [Hello World 基础配方](../../../../examples/hello_world/recipe.yaml)（详见 [Hello World 案例说明](../../../../examples/hello_world/README.md)）为起点，将 `target.backend` 改为 `codex-source`，在 `target.runtime.source_environment` 填写已准备目录。Task 镜像用同一 Linux 架构构建，并加入 Broker 的镜像清单。Broker 的 `CORSI_CODEX_SOURCE_ARTIFACTS` 指向该外部目录下的 `artifacts`，Broker 进程和 Docker daemon 通过同一绝对路径读取它。运行控制端需要 Docker 来构建新候选。演进配置显式选择独立的 Worker 后端。

当前源码范围是 `codex-rs/core/src/session/world_state.rs`。同一源码内容与构建身份复用一个已发布产物。候选构建在独立目录中离线执行，基线、任务配置和真实模型凭据保留在可信侧。已登记产物缺失或摘要不符时，评测会失败。

`baseline-build.json` 与 `artifacts/*.metrics.json` 记录时间、构建并行度及宿主可用磁盘空间变化。宿主上并行运行的任务也会影响磁盘空间采样。构建器在每个源码环境内串行编译，并在外部工作区可用空间低于 30 GiB 时停止。联网准备可显式设置 `CORSI_CODEX_BUILD_PROXY` 为构建容器可访问、无认证的 HTTP(S) 代理。

### DSH 内核源码实验

确认宿主机已安装 `node`（v24）、`pnpm`（v11）及 `os_light` 沙箱（Linux `bwrap` 或 macOS `/usr/bin/sandbox-exec`），并在仓外私有目录显式准备。

```sh
corsi agent setup --backend dsh-source --directory /absolute/private/dsh-source --format json
```

基于 [Hello World 基础配方](../../../../examples/hello_world/recipe.yaml)（参考 [Hello World 案例说明](../../../../examples/hello_world/README.md)）创建配置副本，将 `target.backend` 设置为 `dsh-source`，并添加 `target.runtime.source_environment: /absolute/private/dsh-source`。构建阶段耗时计入任务时限。Broker 进程将 `CORSI_DSH_SOURCE_ARTIFACTS` 指向该环境的 `artifacts`，并能从 Docker daemon 访问同一物理路径。固定 Task 镜像不变，源码 Target 由官方 SDK 的绝对 `dsh_bin` 路径启动已核验的候选 Node 载体。候选 Scope 包含 `packages/core/agent/src/dispatch.ts`，构建产物按源码和构建身份归档。恢复使用原运行及原产物。

### Pi 内核源码实验

确认宿主机已安装 `node`（v24）、`npm`（v11）及 `os_light` 沙箱（Linux `bwrap` 或 macOS `/usr/bin/sandbox-exec`），并在仓外私有目录显式准备。

```sh
corsi agent setup --backend pi-source --directory /absolute/private/pi-source --format json
```

基于 [Hello World 基础配方](../../../../examples/hello_world/recipe.yaml)（参考 [Hello World 案例说明](../../../../examples/hello_world/README.md)）创建配置副本，将 `target.backend` 改为 `pi-source`，设置 `target.runtime.source_environment` 为上面的绝对路径。Scope 包含 `packages/agent/src/agent-loop.ts`。令 Broker 进程的 `CORSI_PI_SOURCE_ARTIFACTS` 指向该环境的 `artifacts`，并让 Broker 与 Docker daemon 访问同一物理路径。源码构建时间计入任务限时。每次 Task 从核验过的产物以绝对路径启动候选 CLI，少量外部 Node 模块仍从镜像的同版锁定依赖读取。

Claude Code 的公开发行物包含 SDK 和 CLI。闭源内核的 `claude-source` 在准备入口报错。

### JiuwenSwarm 源码与 Worker

离线或复用本地 Git 缓存准备 JiuwenSwarm 源码环境时，直接在宿主机执行 `corsi agent setup --backend jiuwenswarm-source --source-cache <DIR>`（各仓库须包含后端锁定的提交），并在需要时通过 `CORSI_JIUWENSWARM_SOURCE_ARTIFACTS` 指向构建产物目录。

固定内核 Target 沿用已有 JiuwenSwarm 环境和原生资源。JiuwenSwarm Worker 统一通过 ACP（`execution: acp`）或托管环境进程（`execution: process`）执行，旧版 `execution: broker` 与 `corsi-jiuwenswarm:latest` 镜像已退役。可在顶层 `worker` 下覆盖预算配置。

```yaml
worker:
  backend: jiuwenswarm
  execution: acp
  max_turns: 7
  max_calls: 10
  timeout: 220
```

独立进程 Worker 使用 `execution: process` 和托管 `environment`。旧 Recipe 引用在加载时统一转换为 `corsi.adapters.worker.client:AgentClient`，执行方式由 Worker 配置决定。冻结实现身份已变化的归档使用原发行版恢复。连续会话沿用原协议。

源码 Target 在 Linux x86_64/Python 3.12 环境显式准备，首次准备会取得锁定来源并安装独立依赖：

```sh
corsi agent setup --backend jiuwenswarm-source --directory /absolute/private/jiuwenswarm-source
corsi agent check --backend jiuwenswarm-source --environment /absolute/private/jiuwenswarm-source
```

以 [Hello World 基础配方](../../../../examples/hello_world/recipe.yaml)（参考 [Hello World 案例说明](../../../../examples/hello_world/README.md)）为起点，将 `target.backend` 改为 `jiuwenswarm-source`，移除 `target.environment`，将 `target.system_prompt` 设为空字符串，在 `target.runtime.source_environment` 填写上面的外部目录。运行时仍使用同版本的 JiuwenSwarm Task 镜像。Broker 的 `CORSI_JIUWENSWARM_SOURCE_ARTIFACTS` 指向外部目录的 `artifacts`，并让 Broker 与 Docker daemon 通过同一绝对路径只读访问。

默认源码 Target 使用完整项目布局。可通过 `target.runtime.source_layout` 选定 `process-cli` 或 `harness-subtrees` 等受限布局，再用 `scope.modules` 收窄编辑范围。子树配方固定布局外文件与启动所需的 Process CLI 文件，在声明范围内允许增加、修改和删除 Python 文件。源码产物准备计入任务时限，相同内容与环境复用产物，已登记产物损坏或缺失时停止。编辑者通过顶层 `worker` 独立选择。[SearchQA 案例](../../../../examples/searchqa/README.md)

已在 Docker 的 Linux amd64/Python 3.12 环境验证 POSIX 产物锁与恢复、真实 Worker 和源码 A/B/A；模型使用本地 HTTP 替身，不代表真实模型成绩或演进收益。测试入口为 `tests/unit_tests/harness/jiuwenswarm/test_source_target.py` 和 `tests/system_tests/harness/jiuwenswarm/test_jiuwenswarm_unified_harness.py`，后者使用本地模型替身。

已准备固定 JiuwenSwarm 环境时，可在源码 setup 命令追加 --source-cache /opt/corsi-backends/jiuwenswarm --offline。准备入口先完整核验该环境，再复制锁定的跟踪源码，避免重复安装依赖。

## 离线与受限网络环境

无法访问公网下载数据集或源码时，将本地缓存目录与 `--offline` 配合使用：

```sh
corsi doctor --config my-experiment.yaml --offline --dataset-cache /path/to/dataset-cache
corsi prepare --config my-experiment.yaml --output ./runs/offline-run --offline --dataset-cache /path/to/dataset-cache
corsi run --resume --output ./runs/offline-run --offline --dataset-cache /path/to/dataset-cache
corsi agent setup --backend jiuwenswarm-source --directory /path/to/env --source-cache /path/to/source-cache --offline
```

`--offline` 仅限制数据集加载（以及 `agent setup` 源码与依赖）使用本地缓存，不会禁用配置中的模型调用或 `doctor --probe-model`。Docker 场景下先用 `docker load -i <image.tar>` 预导入镜像，避免触发远程拉取。
