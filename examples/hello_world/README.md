# Hello World 内置连通性自检

`hello_world` 使用单道内置评测题（「请仅输出 `Hello World`」）验证安装状态、本机 Docker 运行时与模型凭据连通性。去除首尾空白后严格等于 `Hello World` 得 1 分，其余回答得 0 分。

## 默认配置（LiteAgent）

内置配方 [recipe.yaml](recipe.yaml) 默认采用框架核心内置的 **LiteAgent**（`target.backend: liteagent`），不要求单独准备第三方闭源 Harness：

```sh
corsi example fetch hello_world --dest ./hello_world
corsi doctor --config ./hello_world/recipe.yaml
corsi plan --config ./hello_world/recipe.yaml
corsi evaluate --config ./hello_world/recipe.yaml --output runs/hello-world
```

在当前目录 `.env` 配置 `OPENAI_BASE_URL`、`OPENAI_API_KEY` 与 `MODEL_NAME`。恢复中断评估可执行 `corsi evaluate --resume --output runs/hello-world`。

## 切换 Agent Harness（GA / Experimental）

无需复制多份模板；复制 `recipe.yaml` 后仅修改 `target.backend`（以及受管后端按需的 `target.environment`）即可切换 Harness：

- **GA（JiuwenSwarm）**：设 `target.backend: jiuwenswarm`，按 `corsi agent setup --backend jiuwenswarm` 准备环境；
- **Experimental（Codex / DSH / Pi / Claude Code）**：设 `target.backend` 为 `codex`、`dsh`、`pi` 或 `claude`，按需安装对应可选依赖与镜像。
