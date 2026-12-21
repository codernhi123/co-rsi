# 命令行

所有用户入口统一通过 `corsi`（源码目录使用 `uv run corsi`）调用。参数、子命令和示例以 `corsi COMMAND --help` 为准。

## 顶级命令总览

| 命令 | 用途 | 关键参数 |
| --- | --- | --- |
| `corsi prepare` | 仅准备输入、校验数据与配置并保存解析后的 Recipe，不执行演进或评测 | `--output`、`--config` / `--recipe`、`--resume`、`--dataset-cache`、`--offline`、`--from-run`、`--resources` |
| `corsi run` | 启动或恢复演进运行 | `--output`、`--config` / `--recipe` / `--resume`、`--dataset-cache`、`--offline`、`--audit-final` |
| `corsi evaluate` | 评测基线、冻结迁移候选或运行内已记录快照 | `--output`、`--config` / `--recipe` / `--resume`、`--from-run`、`--resources`、`--snapshot`、`--split {train,val,test}`、`--evaluation-id` |
| `corsi report` | 读取、刷新、汇总索引或比较正式运行结果 | `--output`、`--refresh` / `--index` / `--compare BASELINE` |
| `corsi doctor` | 静态检查或按需探测宿主监督、组件、Docker 与模型服务 | `--config` / `--recipe` / `--experiment`、`--active`、`--components`、`--deep`、`--probe-model`、`--strict`、`--offline`、`--image`、`--model-ref`、`--run-dir`、`--dataset-cache` |
| `corsi agent` | 检查后端、预览展开后的实验计划或准备受管后端环境 | 子动作：`check`、`plan`、`setup` |
| `corsi hotfix` | 查询或提交下一轮生效的配置修订 | `--output`、`--patch`、`--reason`、`--expected-revision` |
| `corsi checkpoint` | 查询历史候选与轮末检查点，或预览并创建独立分支运行 | 子动作：`list`、`preview`、`create` |
| `corsi meta-agent` | 在原实验外周期巡检、诊断停滞并提交受限热修复提案 | 子动作：`monitor`、`tick`、`status`；参数 `--output`、`--workspace`、`--config` |

## 子命令详情

### `corsi agent`

- `corsi agent check [--backend NAME] [--environment DIR] [--format {text,json}]`：检查本地后端资源与环境，`ready: true` 表示本地检查通过，不调用模型。支持的后端包括 `alfworld`、`appworld`、`liteagent`、`codex`、`dsh`、`claude`、`dsh-source`、`pi`、`pi-source`、`jiuwenswarm`、`jiuwenswarm-source`、`codex-source`（默认 `liteagent`）。
- `corsi agent plan --config PATH [--format {text,json}]`：展开配置并输出源码摘要，不下载数据也不调用模型。`--config` 接受 YAML 路径或 `builtin:<case>/<config>.yaml`。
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
- 恢复与运行比较的完整流程见[查看、恢复和比较已有运行](../how-to/operations/manage-runs.md)。
