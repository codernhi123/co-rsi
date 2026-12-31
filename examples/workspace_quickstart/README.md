# Workspace Quickstart（纯 Python 工程演进示例）

面向**无容器、零外部数据下载**的通用代码工程（`target.kind: workspace`）快速入门示例。本案例演进独立脚本 `solution.py`，完成结构化记录的清洗、去重、标签合并与排序。

## 1. 获取独立案例目录

```sh
corsi example fetch workspace_quickstart --dest ./ws-quickstart
cd ./ws-quickstart
```

若使用本地离线归档目录或自定义发布镜像站，可传入 `--source`：

```sh
corsi example fetch workspace_quickstart --dest ./ws-quickstart --source /path/to/dist/examples
```

## 2. 运行前校验与基线评测（离线无需模型）

```sh
corsi plan --config recipe.yaml
corsi prepare --config recipe.yaml --output ./runs/baseline --format json
# 记下输出的 root_id（例如 snap-0）后评测初始版本在 train 分集上的得分：
corsi evaluate --output ./runs/baseline --snapshot <root_id> --split train --evaluation-id baseline-train --format json
```

`prepare` 与 `evaluate` 阶段不调用模型服务：初始 `seed/solution.py` 会通过部分基础用例，并在标签合并、空白归一化与优先级去重用例上暴露扣分点与诊断反馈。

## 3. 启动演进（需配置模型环境变量）

导出 `CORSI_MODEL_API_KEY`、`CORSI_MODEL_BASE_URL` 与 `CORSI_MODEL_NAME`（与 `recipe.yaml` 中的 `api_key_env` / `api_base_env` / `model_env` 对应），然后运行：

```sh
export CORSI_MODEL_API_KEY="your-api-key"
export CORSI_MODEL_BASE_URL="https://your-openai-compatible-endpoint/v1"
export CORSI_MODEL_NAME="your-model-name"
corsi run --config recipe.yaml --output ./runs/evo
corsi report --output ./runs/evo --format json
```
