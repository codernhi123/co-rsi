# 运行并监控标准演进实验

本指南说明如何使用统一 CLI 从空白工作区或官方案例出发，预览展开计划、管理本机自举镜像、启动演进运行并读取结果报告。

## 适用场景与非目标

- 适用：通过 `corsi init` 或 `corsi example fetch` 准备配置文件并执行标准基线/演进闭环。
- 不适用：不需多轮搜索的独立或迁移评测见[独立评测与冻结候选复评](evaluate-candidates.md)；断点续跑与配对审计细节见[查看、恢复和比较已有运行](manage-runs.md)。

## 前置条件

- 已完成[安装 Co-RSI](../setup/install.md)，并准备好 Target/Worker 模型连接凭据；Agent 容器演进场景需运行 Docker。

## 操作步骤

### 1. 初始化项目脚手架或拉取案例

```sh
# 离线 SearchQA smoke + LiteAgent + GEPA 脚手架（不依赖网络下载案例）
corsi init --dir demo

# 或按需拉取独立案例（含 SHA-256 校验）
corsi example fetch workspace_quickstart --dest ./ws-demo
```

在运行目录下配置 `.env`（可复制 `demo/.env.example`）：

```dotenv
OPENAI_BASE_URL=https://www.example.com/v1
OPENAI_API_KEY=<模型服务密钥>
MODEL_NAME=<答题模型名>
WORKER_MODEL_NAME=<演进模型名>
```

### 2. 预览计划（可选构建 LiteAgent 隔离镜像）

```sh
corsi plan --config demo/recipe.yaml
# 仅在显式启用容器化 LiteAgent 隔离时需要：
docker build -f containers/liteagent.Dockerfile -t corsi-liteagent:latest .
```

默认演进经零镜像统一 ACP 执行，无需构建任何容器镜像；仅在启用容器隔离时按需通过 `--build-arg UV_DEFAULT_INDEX=...` / `HTTPS_PROXY=...` 透传代理或镜像源（亦可使用 `podman` / `nerdctl`）。

### 3. 启动演进运行并查看报告

```sh
corsi run --config demo/recipe.yaml --output ./runs/searchqa-gepa --audit-final
corsi report --output ./runs/searchqa-gepa
```

## 验证成功

运行结束后，核对 `./runs/searchqa-gepa/README.md`、`changes.md` 与 `reports/report.json`：

- 命令行退出码为 `0`，`reports/report.json` 中的 `final_complete` 为 `true`；
- 报告展示基线/选中版本的最终 `Test` 得分、每次尝试的准入裁决，以及独立拆分的 Target 与 Worker Token 统计。

## 常见问题排查

| 现象 | 原因 | 处理方式 |
| --- | --- | --- |
| `corsi plan` 报组件或 Scope 不兼容 | 例如选择了 `skillopt` 但目标未配置 Skill | 检查 `corsi plan --format json` 报错提示并补齐 `scope` 或切换 `orchestrator.preset` |
| 构建镜像超时 | 上游镜像仓库或 PyPI 访问受限 | 向 `docker build -f containers/liteagent.Dockerfile -t corsi-liteagent:latest .` 传入 `--build-arg UV_DEFAULT_INDEX=...` 与 `--build-arg HTTPS_PROXY=...` 后重跑（亦支持 `podman` / `nerdctl`） |

## 相关参考

- [命令行参考](../../reference/cli.md) · [实验配置规范](../../reference/experiment-config.md)
- [查看、恢复和比较已有运行](manage-runs.md) · [极简 Recipe 与目标对象](../../explanation/recipe-and-targets.md)
