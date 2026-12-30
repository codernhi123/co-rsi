# Workspace 演进快速上手（纯 Python 工程）

> 目标：拉取纯 Python 独立案例 `workspace_quickstart`，预览 Scope 与配置，并完成一次本地端到端工作区演进。
> 预计耗时：10 分钟（零容器依赖）。
> 交付物：`./ws-demo` 工作区及 `./runs/ws-demo` 演进报告。

除优化 Agent Harness 外，Co-RSI 通过通用 `WorkspaceTarget` + `LocalCommandBenchmark` 原生支持任意工程工作区的自演进。独立工程案例 **`workspace_quickstart`**（`GA + Fetch + Core`）仅依赖标准 Python，无需额外领域环境或专有硬件。

## 前置条件

- 已完成 [安装 Co-RSI](../how-to/setup/install.md) 并可执行 `corsi --help`。
- 在运行工作区配置可用的 OpenAI 兼容模型连接凭据。

## 1. 查看案例详情并拉取独立工程

```sh
corsi example show workspace_quickstart
corsi example fetch workspace_quickstart --dest ./ws-demo
```

`corsi example fetch` 会对齐当前 Co-RSI 版本（开发版默认取 `develop` 分支，正式版取 `v<version>` Tag）通过 Git 稀疏检出拉取 `workspace_quickstart`；可用 `--ref` 指定分支/Tag/Commit，或用 `--source` 切换镜像仓（如 `github`）与本地离线目录。若目标目录非空默认拒绝覆盖，需显式传入 `--force`。

拉取后的目录结构如下：

```text
ws-demo/
├── README.md
├── recipe.yaml         # 绑定 workspace target 与 local_command benchmark，仅允许改 seed/solution.py
├── task/objective.md   # 任务目标说明
├── seed/solution.py    # 初始待演进 Python 实现
└── src/benchmark.py    # 训练/验证/测试三划分本地确定性评测脚本
```

## 2. 预览极简配置与只写边界

```sh
corsi plan --config ws-demo/recipe.yaml
```

预期输出：退出码 `0`，确认演进对象为 `workspace`，可编辑文件被严格锁定为 `seed/solution.py`（`task/objective.md` 只读，`src/benchmark.py` 受写保护），且执行与评分均通过 `local_command` 在隔离工作区完成。

## 3. 配置模型凭据并启动演进

在 `ws-demo/.env` 填写 `OPENAI_API_KEY`、`OPENAI_BASE_URL`、`MODEL_NAME` 与 `WORKER_MODEL_NAME` 后运行：

```sh
corsi run --config ws-demo/recipe.yaml --output ./runs/ws-demo
corsi report --output ./runs/ws-demo
```

演进完成后，在 `./runs/ws-demo/README.md` 与 `changes.md` 核对基线版本与最优候选在 `Test` 集上的得分提升及 `seed/solution.py` 的实际代码差异。

## 下一步

- [极简 Recipe 与目标对象](../explanation/recipe-and-targets.md)
- [独立评测与冻结产物复评](../how-to/operations/evaluate-candidates.md)
- [三维支持矩阵与 FAQ](../reference/support-matrix.md)
