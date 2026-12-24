# 命令行

所有用户入口统一通过 `corsi`（源码目录使用 `uv run corsi`）调用。参数、子命令和示例以 `corsi COMMAND --help` 为准。

## 顶级命令总览

| 命令 | 用途 | 关键参数 |
| --- | --- | --- |
| `corsi init` | 在空白目录生成最小可编辑工作区（`recipe.yaml`、`.env.example`、`README.md`） | `[directory]`、`--dir`、`--backend`、`--preset`、`--force`、`--format` |
| `corsi plan` | 解析 Agent / Workspace Recipe 默认值并无副作用校验组合合法性 | `--config`、`--format` |
| `corsi prepare` | 仅准备输入、校验数据与配置并保存解析后的 Recipe，不执行演进或评测 | `--output`、`--config` / `--recipe`、`--resume`、`--dataset-cache`、`--offline`、`--from-run`、`--resources` |
| `corsi run` | 启动或恢复演进运行 | `--output`、`--config` / `--recipe` / `--resume`、`--dataset-cache`、`--offline`、`--audit-final` |
| `corsi evaluate` | 评测基线、冻结迁移候选或运行内已记录快照 | `--output`、`--config` / `--recipe` / `--resume`、`--from-run`、`--resources`、`--snapshot`、`--split {train,val,test}`、`--evaluation-id` |
| `corsi report` | 读取、刷新、汇总索引或比较正式运行结果 | `--output`、`--refresh` / `--index` / `--compare BASELINE` |
| `corsi doctor` | 静态检查或按需探测宿主监督、组件、Docker 与模型服务 | `--config` / `--recipe` / `--experiment`、`--active`、`--components`、`--deep`、`--probe-model`、`--strict`、`--offline`、`--image`、`--model-ref`、`--run-dir`、`--dataset-cache` |
| `corsi example` | 浏览官方案例目录、查看元信息并带 `SHA-256` 校验按需拉取案例归档 | 子动作：`list`、`show`、`fetch` |
| `corsi harness` | 查询已注册 Harness 能力与成熟度并准备受管后端环境 | 子动作：`list`、`setup` |
| `corsi image` | 本地自主流式构建、列举或清理 Co-RSI 运行时 Docker 镜像 | 子动作：`list`、`build`、`prune` |
| `corsi agent` | 检查后端、预览展开后的实验计划或准备受管后端环境 | 子动作：`check`、`plan`、`setup` |
| `corsi hotfix` | 查询或提交下一轮生效的配置修订 | `--output`、`--patch`、`--reason`、`--expected-revision` |
| `corsi checkpoint` | 查询历史候选与轮末检查点，或预览并创建独立分支运行 | 子动作：`list`、`preview`、`create` |
| `corsi meta-agent` | 在原实验外周期巡检、诊断停滞并提交受限热修复提案 | 子动作：`monitor`、`tick`、`status`；参数 `--output`、`--workspace`、`--config` |
| `corsi mcp` | 启动面向内置或外部 ACP Agent 的 CO-RSI MCP stdio 服务 | 子动作：`serve`；参数 `--workspace-root`、`--smoke-max-attempts` |
| `corsi liteagent-acp` | 以 ACP stdio 服务形式运行内置轻量 `LiteAgent` | `--model`、`--base-url`、`--api-key`、`--system-prompt`、`--max-turns`、`--ask-permission-for-writes` |
| `corsi chat` | 启动基于 `LiteAgent` 或外部 ACP CLI 的交互式助手会话 | `--recipe`、`--cwd`、`--acp-command`、`--once`、`--no-mcp` |

## 子命令详情

### `corsi init` / `corsi plan` / `corsi example` / `corsi harness` / `corsi image`

- `corsi init [DIR] [--dir DIR] [--backend BACKEND] [--preset PRESET] [--force] [--format {text,json}]`：在空白目录生成最小可编辑工作区（`recipe.yaml`、`.env.example`、`README.md`）。
- `corsi plan --config PATH [--format {text,json}]`：解析 Agent 或 Workspace Recipe 默认值并校验 `scope_limit` 与算子组合，无副作用且不调用模型。
- `corsi example {list,show,fetch}`：列出官方发布目录、查看案例说明或拉取案例压缩包并校验 `SHA-256`。
- `corsi harness {list,setup}`：列出各 Harness 的能力边界、成熟度等级（`GA` / `Experimental`）与受管准备入口。
- `corsi image {list,build,prune}`：管理本机自主流式构建并缓存的 Co-RSI 运行时 Docker 镜像。

### `corsi agent`

- `corsi agent check [--backend NAME] [--environment DIR] [--format {text,json}]`：检查本地后端资源与环境，`ready: true` 表示本地检查通过，不调用模型。支持的后端包括 `alfworld`、`appworld`、`liteagent`、`codex`、`dsh`、`claude`、`dsh-source`、`pi`、`pi-source`、`jiuwenswarm`、`jiuwenswarm-source`、`codex-source`（默认 `liteagent`）。
- `corsi agent plan --config PATH [--format {text,json}]`：展开配置并输出源码摘要，不下载数据也不调用模型。`--config` 接受本地 YAML 路径。
- `corsi agent setup --directory DIR [--backend NAME] [--source-cache DIR] [--offline] [--format {text,json}]`：准备或核验受管后端环境（如 `dsh-source`、`pi-source`、`jiuwenswarm`、`jiuwenswarm-source`、`codex-source`、`claude-source`）。

### `corsi checkpoint`

- `corsi checkpoint list --source RUN [--format {text,json}]`：列出正式归档中的候选节点与已提交轮末检查点。
- `corsi checkpoint preview --source RUN --source-run-id RUN_ID (--node-id ID | --checkpoint-id ID) [--snapshot-id ID] [--override FILE] [--output DIR] [--format {text,json}]`：预览分支起始轮、继承评测、待重评快照与依赖估算，不创建目录。
- `corsi checkpoint create --source RUN --source-run-id RUN_ID (--node-id ID | --checkpoint-id ID) --output DIR [--snapshot-id ID] [--override FILE] [--format {text,json}]`：核验源清单和摘要后创建独立分支运行。

详见[检查点与分支操作指南](../how-to/operations/branch-from-checkpoint.md)。

### `corsi hotfix`

`corsi hotfix --output RUN --patch PATCH.yaml [--reason TEXT] [--expected-revision N] [--format {text,json}]` 提交下一轮生效的配置修订；省略 `--patch` 查询排队修订与各轮绑定修订号。详见[轮间配置热修复](../how-to/operations/hotfix-config.md)。

### `corsi meta-agent`

`corsi meta-agent {monitor,tick,status} --output RUN --workspace DIR --config META.yaml [--format {text,json}]`：`tick` 巡检一次，`monitor` 持续巡检，`status` 查询当前状态。详见[使用 Meta Agent 监视实验](../how-to/operations/monitor-with-meta-agent.md)。

## 输出格式与退出码约定

- 所有支持 `--format {text,json}` 的命令将 JSON 结果写到 `stdout`，诊断信息写到 `stderr`，便于脚本解析。
- 退出码 `0` 表示请求的 CLI 操作本身成功完成；对于 `corsi report`，可读运行仍可能处于未完成或失败状态，需结合报告中的终态字段判断。
- 恢复与运行比较的完整流程见[运行实验与评估基线](../how-to/operations/run-experiment.md)、[评估候选版本](../how-to/operations/evaluate-candidates.md)与[查看、恢复和比较已有运行](../how-to/operations/manage-runs.md) · [三维支持矩阵](support-matrix.md)。
