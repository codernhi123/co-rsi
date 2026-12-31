# Co-RSI v0.1.0 三维支持矩阵与 FAQ

Co-RSI `v0.1.0` 通过 **成熟度（GA / Experimental）× 分发方式（Built-in / Fetch）× 依赖范围（Core / Optional）** 三维正交分级清晰定义版本承诺边界。

## 1. 核心能力三维支持矩阵

| 能力域 / 组件 | 成熟度 | 获取与分发 | 依赖范围 | 平台与验收说明 |
| :--- | :--- | :--- | :--- | :--- |
| **CLI 主工作流**（`doctor`/`init`/`plan`/`prepare`/`evaluate`/`run`/`report`） | **GA** | Built-in | Core | 统一 `--config` 与 JSON/文本约定；空白目录可执行 |
| **可选 LiteAgent OCI 镜像**（`containers/liteagent.Dockerfile`） | **GA** | Built-in 模板 | Optional + OCI CLI | 按需用 `docker`/`podman`/`nerdctl` 构建；默认零镜像 ACP 无需镜像 |
| **独立工作台**（`corsi-lab`） | **GA** | Built-in | Core | 任意目录（含空目录）启动，完整包含静态前端资源与 `/api/experiment-assistant` ACP 规划器 |
| **内置 `init` 脚手架**（`SearchQA smoke` + `LiteAgent` + `GEPA`） | **GA** | Built-in | Core | `corsi init --dir <dir>` 生成含离线微样本的工作区，无需下载案例包 |
| **GA 案例包**（`hello_world`、`searchqa`、`aime`、`workspace_quickstart`） | **GA** | Fetch (Git) | Core | 全量 31 个官方案例通过 `corsi example fetch` 经 Git 稀疏检出按需拉取 |
| **通用 QA 适配器**（`hotpotqa`、`nq`、`triviaqa`、`musique`） | **GA** | Built-in | Core | 统一 QA JSONL 契约与 EM/F1 评分 |
| **GA 算法家族**（`gepa`、`ace`、`ahe`、`opro`、`rrsi`、`skillopt`） | **GA** | Built-in | Core | 支持 15 行极简 `orchestrator.preset` 装配与兼容性前置检查 |
| **Agent Harness（GA）**：`liteagent` | **GA** | Built-in | Core | Linux x86_64 与 Apple Silicon 全量支持 |
| **Agent Harness（GA）**：`jiuwenswarm` | **GA** | Built-in + Setup | Core | 原生 `linux/amd64` + Python 3.12（Apple Silicon 带跨架构边界提示） |
| **Experimental 算法**（`adas`/`arbor`/`autosaddler`/`darwinx`/`dgm`/`dynamic_cheatsheet`/`evo_harness`/`evoprompt`/`harness2`/`hgm`/`hyperagents`/`memevolve`/`meta_harness`/`miprov2`/`model_harness_rsi`/`modular_rsi`/`skilladam`/`textgrad`/`wallace`） | Experimental | Built-in | Core / Optional | 随包保留用于研究探索 |
| **Experimental Harness**（`codex`/`dsh`/`pi`/`claude`/`appworld` 及源码模式） | Experimental | Built-in + Host setup | Optional | 按需安装 extra；`*-source` 源码构建走宿主机工具链 + `os_light`（`bwrap` / `sandbox-exec`） |
| **Experimental 工具**（`hotfix`、`meta-agent`、`artifact_group`/`tree_exploration`/`composite`） | Experimental | Built-in | Core | `--help` 显式标记 `[Experimental]` |
| **领域与通用裁判 Benchmark**（`configured`/`hybrid`/`humanevalplus`/`ppteval` 等） | Experimental | Built-in / Recipe | Core / Optional | 支持配置化规则检查、混合验证、代码执行与 PPT 视觉评测 |
| **领域独立案例**（`alfworld`/`appworld`/`cannbench`/`harbor`/`jev_model_rsi`/`paper_refinement`/`polyglot`/`spreadsheetbench`/`swebench`/`tau_bench`/`terminal_bench`/游戏） | Experimental | Fetch (Git) | Optional | 安装包包含四款本机游戏模板（Node.js 24 通过可选 `corsi[games]` extra 或宿主机 `node` 提供）；SWE-Bench 官方评分需要 Docker。 |

## 2. 操作系统、硬件架构与 Python 支持

| 平台维度 | GA 支持范围 | 跨架构与边界说明 |
| :--- | :--- | :--- |
| **Linux x86_64** | 原生全功能 GA | `LiteAgent`、`JiuwenSwarm`、`Workspace` 全部原生运行 |
| **macOS Apple Silicon (`arm64`)** | 原生 `LiteAgent`、`Workspace`、`corsi-lab` | `JiuwenSwarm`（`linux/amd64`）运行容器需启用 Docker Rosetta/QEMU 模拟，速度与超时需显式留意 |
| **Windows WSL2 (Ubuntu)** | Ubuntu WSL2 + Docker Desktop (Linux containers) | 工作区须位于 WSL2 原生 Linux 文件系统；不支持纯原生 Windows |
| **Python 版本** | `3.11`、`3.12`、`3.13` | 推荐 Python `3.12` |

## 3. 国内镜像源、代理与跨架构 FAQ

- **Q1：构建可选 `liteagent` 隔离镜像时拉取 PyPI 包很慢 / 超时怎么办？**
  使用标准 OCI 构建参数透传镜像源或代理（默认零镜像 ACP 运行无需构建任何镜像）：
  `docker build --build-arg UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple --build-arg HTTPS_PROXY=http://127.0.0.1:7890 -f containers/liteagent.Dockerfile -t corsi-liteagent:latest .`（也可替换为 `podman` / `nerdctl`）。
- **Q2：Apple Silicon (`arm64`) 上为何构建 `jiuwenswarm` 会提示 `linux/amd64`？**
  `JiuwenSwarm` 锁定 `linux/amd64` + Python 3.12 二进制依赖；在 `arm64` 宿主机需跨架构模拟运行（速度较慢）。纯 Python / Prompt 演进建议首选原生 `liteagent` 或 `workspace_quickstart`。
- **Q3：改动了外围文件或重复执行 `corsi run` 会重新构建镜像吗？**
  不会。默认零镜像 ACP 运行不触发任何镜像构建；显式构建 `containers/liteagent.Dockerfile` 时，先复制 `pyproject.toml` 与 `uv.lock` 再复制源码，利用标准 OCI 层缓存复用依赖层。
- **Q4：离线环境或镜像源如何使用 `corsi example fetch`？**
  可通过 `--source <本地 Git 仓或本地目录>` 离线复制并保留必填文件与防覆盖检查；联网切换镜像仓可传 `--source github` 或任意 Git URL。
