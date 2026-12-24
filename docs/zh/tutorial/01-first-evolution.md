# 第一次评测并演进一个 Agent

> 目标：使用内置 SearchQA 配置完成基线评测、执行一次 Harness 演进，并对比两次同条件 Test 结果。
> 预计耗时：20 分钟（含首次环境检查与容器准备）。
> 交付物：基线与演进两份运行目录及可对比报告。

首次使用推荐[独立网页端](../how-to/setup/run-in-browser.md)。本页保留网页入口速览与完整 CLI 主路径。

## 从网页开始

完成源码安装后，在仓库根目录启动：

```sh
uv run corsi-lab
```

打开 <http://127.0.0.1:8080>，在「新建实验」保存模型设置并选择 SearchQA、Harness、LiteAgent（也可在 `#/agent` 通过统一 ACP 助手交互）。首次执行前按[网页指南](../how-to/setup/run-in-browser.md#启动网页端并确认连接)准备 Docker 镜像。先用最大尝试 `0` 运行基线，再用相同模型与划分、最大尝试 `1` 运行演进，最后在「对比实验」比较两条记录。手动表单可直接访问 `#/lab`，不强制启动助手会话。

## CLI 操作与报告

以下命令从源码目录运行（Windows 请在 WSL2 终端执行）；使用 `pip install corsi` 时将 `uv run corsi` 替换为 `corsi`。支持 `--format json` 的命令将 JSON 写至 `stdout`，诊断进度写至 `stderr`。

### 初始化脚手架并预览要执行的配置

首先在当前目录通过 `corsi init --dir demo` 生成包含离线 `SearchQA smoke` 样本的极简配方 `demo/recipe.yaml`；两条命令共用该配置：`evaluate` 评测初始快照，`run --audit-final` 在演进结束后用同一组 Test 评估选中版本。预检可在 Docker 停止时执行：

```sh
uv run corsi init --dir demo
uv run corsi plan --config demo/recipe.yaml --format json
```

预期输出：退出码 `0`，stdout 返回展开后的 JSON 计划（含目标角色、镜像、Scope 与字段来源溯源），不下载数据也不调用模型。

## 准备案例和运行环境

首次从源码运行 SearchQA 时，执行 `uv sync --locked`，并从 `demo/.env.example` 复制创建 `.env`（或直接运行 `corsi example fetch searchqa --dest ./demo` 获取完整案例目录）：

```dotenv
OPENAI_BASE_URL=<容器可访问的模型服务地址>
OPENAI_API_KEY=<模型服务密钥>
MODEL_NAME=<答题模型名>
WORKER_MODEL_NAME=<演进模型名>
```

已有模型环境文件时可用 `CORSI_MODEL_ENV_FILE` 指定绝对路径。检查环境：

```sh
uv run corsi doctor --config demo/recipe.yaml
```

预期输出：退出码 `0` 且无阻断性环境错误。

## 运行基线

启动 Docker，运行基线评测（仅需答题模型凭据）：

```sh
uv run corsi evaluate --config demo/recipe.yaml --output ./runs/searchqa-baseline
```

预期输出：命令正常结束（退出码 `0`），生成 `./runs/searchqa-baseline/README.md` 与 `reports/report.json`。

### 读取基线报告

打开 `runs/searchqa-baseline/README.md`（或运行 `uv run corsi report --output ./runs/searchqa-baseline`），依次确认三项：报告标为基线并使用初始 LiteAgent Harness、「最终成绩」中的 Hard 与完成题数、「用量」中的实际答题模型与 Token。

## 运行演进并读懂一次候选裁决

```sh
uv run corsi run --config demo/recipe.yaml --output ./runs/searchqa/evolution --audit-final
```

预期输出：退出码 `0`，生成 `runs/searchqa/evolution/README.md`、`changes.md` 与 `reports/report.json`；当 `final_complete: true` 时最终 Test 已完成。

打开 `README.md` 的「尝试」表查看首轮结果和原因，再进入 `changes.md` 查看实际资源修改；在 `reports/report.json` 中对照 `attempts` 的父版本、候选、裁决与顶层 `selected_version`。

## 比较最终版本

```sh
uv run corsi report --output ./runs/searchqa/evolution --compare ./runs/searchqa-baseline
```

预期输出：退出码 `0`，返回条件核对结果及基线与选中版本的最终 Hard、完成题数与用量。若没有候选被晋升，`selected_version` 仍指向初始版本；演进总用量包含搜索阶段，比较单次答题成本时请查看单列的最终 Test 用量。

## 使用自己的问答数据

替换配置中的 `evaluation.benchmark` 即可接入本地 `musique`、`hotpotqa`、`nq`、`triviaqa` 或 `searchqa` JSONL 数据。完整字段表、示例与验证方法见[使用自备问答数据（JSONL）](../how-to/setup/prepare-dataset.md)。

## 下一步

- [第一次扩展 Co-RSI：实现自定义 Filter 算子](02-first-extension.md)
- [Workspace 演进快速上手（纯 Python 工程）](03-workspace-quickstart.md)
- [从检查点分叉与覆盖配置](../how-to/operations/branch-from-checkpoint.md)
- [查看、恢复和比较已有运行](../how-to/operations/manage-runs.md)
- [评估、版本比较与结果解释](../explanation/evaluation-and-comparison.md)
